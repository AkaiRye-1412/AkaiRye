"""本地 reranker（BGE cross-encoder）精排服务。

背景：向量检索召回一批候选后，用 reranker 对 (query, 候选) 逐条打分，把「真正相关」
的排到前面，再取前 N 条进 LLM。这是 RAG 的常见增强：向量/关键词负责召回，reranker 负责精排。

实现要点：
- 惰性加载：FlagEmbedding + torch 很重（CPU 上加载要几秒、占几百 MB 内存），只在
  第一次真正需要时加载；配置里没启用 reranker 时，本模块一个 import 都不触发。
- 单例 + 进程内缓存：模型只加载一次；rerank_model_path 变化时重新加载（换权重）。
- 线程安全：rerank 在后台生成线程里跑，锁住「加载/切换模型」这一小段即可，推理本身
  torch 自带 GIL，无需额外加锁。
- 失败降级：权重不存在 / 加载失败 / 推理报错，一律回退「按原召回顺序」，绝不阻断问答。
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# 打分算力参数（2026-11-29 性能修复）：compute_score 不传 max_length 时默认 512 token，
# 而 chunk 正文 500-600 字几乎跑满，单线程 CPU 上每条约 2.7 秒——15 个候选就要 25s+，
# 用户侧表现是「检索完成」之后长时间空转。
# 实测（9 候选，单线程）512→24.6s、256→17.4s、192→12.8s、128→8.4s；192 与 512 在三组
# 问题上 top3 排序完全一致，故取 192：覆盖标题+正文前段（主题所在），进 prompt 的仍是完整块。
_SCORE_MAX_LENGTH = 192
_SCORE_BATCH_SIZE = 8        # CPU 基准：批再大只会增加 padding 浪费
_SCORE_BATCH_SIZE_GPU = 32   # GPU 上批大能摊薄 kernel 启动开销（16G 显存跑 32 很宽裕）

# 进程内单例：只加载一次
_lock = threading.Lock()
_model = None
_model_path: str | None = None
_load_error: str | None = None
_device: str | None = None  # "cuda" / "cpu"，探测一次后固定


def _device_name() -> str:
    """本机实际可用的推理设备。

    torch 若装成 CPU 构建（`+cpu` 后缀），`cuda.is_available()` 恒为 False，
    这里会稳定返回 cpu——不会因为机器上有显卡就误判。
    """
    global _device
    if _device is None:
        try:
            import torch

            _device = "cuda" if torch.cuda.is_available() else "cpu"
        except Exception:  # noqa: BLE001 —— 探测失败一律按 CPU 处理，不影响功能
            _device = "cpu"
    return _device


def _score_batch_size() -> int:
    return _SCORE_BATCH_SIZE_GPU if _device_name() == "cuda" else _SCORE_BATCH_SIZE


def _load(model_path: str):
    """加载 FlagReranker（import 在这里才发生，避免冷启动拖慢主进程）。

    有 CUDA 就走 GPU + fp16；GPU 侧加载失败（驱动不匹配、显存不足）时自动回落 CPU，
    保证「有显卡的机器更快、没显卡的机器照常能用」——换机器不需要改代码。
    """
    global _model, _model_path, _load_error, _device
    try:
        from FlagEmbedding import FlagReranker  # 重依赖，惰性 import

        dev = _device_name()
        try:
            _model = FlagReranker(
                model_path,
                use_fp16=(dev == "cuda"),
                devices="cuda:0" if dev == "cuda" else "cpu",
            )
        except Exception as e_gpu:  # noqa: BLE001
            if dev != "cuda":
                raise
            logger.warning(
                "reranker 在 GPU 上加载失败，回落到 CPU：%s: %s（%s）",
                type(e_gpu).__name__, e_gpu, dev,
            )
            _device = "cpu"
            _model = FlagReranker(model_path, use_fp16=False, devices="cpu")
        _model_path = model_path
        _load_error = None
        logger.info(
            "reranker 已加载：%s（device=%s, fp16=%s）",
            model_path, _device, _device == "cuda",
        )
    except Exception as e:  # noqa: BLE001 —— 任何加载失败都记为可降级错误
        _model = None
        _model_path = None
        _load_error = f"{type(e).__name__}: {e}"
        logger.warning("reranker 加载失败（%s）：%s", model_path, _load_error)


def _ensure(model_path: str) -> bool:
    """确保模型已加载（路径变化时重载）。返回是否可用。"""
    global _model, _model_path
    if _model is not None and _model_path == model_path:
        return True
    with _lock:
        if _model is not None and _model_path == model_path:
            return True
        _load(model_path)
        return _model is not None


def enabled(model_path: str) -> bool:
    """配置启用了 reranker 且权重目录存在（调用方据此决定走不走精排）。"""
    if not model_path:
        return False
    return Path(model_path).is_dir()


def _pair_scores(query: str, texts: list[str]) -> list[float] | None:
    """批量打分，返回与 texts 同序的分数。

    先按文本长度升序排列再分批：FlagEmbedding 每批会 padding 到批内最长序列，
    长度接近的排在一起能减少无效 token（省算力，不改变打分结果）。
    """
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    pairs = [[query, texts[i]] for i in order]
    scores = _model.compute_score(
        pairs,
        normalize=True,
        max_length=_SCORE_MAX_LENGTH,
        batch_size=_score_batch_size(),
    )
    if scores is None:
        return None
    if isinstance(scores, float):
        scores = [scores]
    out = [0.0] * len(texts)
    for pos, idx in enumerate(order):
        out[idx] = float(scores[pos])
    return out


def rerank_scored(query: str, candidates: list[dict], model_path: str) -> list[dict] | None:
    """对**全部**候选打分并按分数降序返回（分数写入 rerank_score）。

    与 rerank() 的区别：这里不截断。跨产品问答要按文档分配名额，必须拿到所有候选的
    分数才能决定"每本手册派谁出场"，所以截断交给调用方（rag_service 的覆盖选择器）。
    失败返回 None，由调用方降级为原召回顺序。
    """
    if not candidates:
        return []
    if not _ensure(model_path):
        return None

    # 打分输入：标题 + 正文（与向量化的输入口径一致，标题能代表块主题）
    # 候选可自带 `rerank_text`：目录路给的是整页（2000 字），整页里大半是与问题无关的
    # 邻节内容，bge-reranker 会把长文档系统性压到 0.00~0.05（实测 §2.1.17 HOME 整页
    # 0.0045，而同页前 700 字才是参数表）。这时用「标题 + 页首」打分更接近真实相关性，
    # 但喂给模型的仍是整页——打分口径和取文口径本来就可以不同。
    texts = []
    for c in candidates:
        body = c.get("rerank_text")
        if not body:
            body = c.get("content") or ""
        texts.append((c.get("title_path") or "") + "\n" + body)
    t0 = time.perf_counter()
    try:
        scores = _pair_scores(query, texts)
        if scores is None:
            return None
        scored = list(zip(candidates, scores))
        scored.sort(key=lambda x: float(x[1]), reverse=True)
        out = []
        for c, s in scored:
            c["rerank_score"] = round(float(s), 4)
            out.append(c)
        logger.info(
            "rerank 打分：%d 条，%.1fs（max_length=%d, batch=%d, device=%s）",
            len(texts), time.perf_counter() - t0, _SCORE_MAX_LENGTH,
            _score_batch_size(), _device_name(),
        )
        return out
    except Exception as e:  # noqa: BLE001 —— 推理失败降级为原顺序
        logger.warning("rerank 推理失败，回退原顺序：%s", str(e)[:160])
        return None


def rerank(query: str, candidates: list[dict], model_path: str, keep: int) -> list[dict]:
    """对候选按 (query, 正文) 精排，返回按分数降序、最多 keep 条。

    candidates 是 retrieve() 产出的 chunk dict（含 content 字段）。失败时原样返回，
    由调用方再截到 keep 条——绝不因为 reranker 挂了就丢候选。
    """
    if not candidates or keep <= 0:
        return candidates
    scored = rerank_scored(query, candidates, model_path)
    if scored is None:
        return candidates[:keep]
    return scored[:keep]


def load_error() -> str | None:
    """最近一次加载失败的描述（设置页可据此提示，而非静默失败）。"""
    return _load_error
