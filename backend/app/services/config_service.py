"""配置管理服务（M8，FR-CFG）：config 表读写、脱敏、热生效事件。

依据：04 文档 3.1（GET/PUT /api/config、test-llm、test-embedding）、api-rules 第 8 节。
"""

import copy
import json
import logging
from typing import Any

from app.ws.events import broker

logger = logging.getLogger(__name__)

API_KEY_MASK = "******"

# 预置键及默认值（03 文档 3.1；value_json 为 JSON 对象）
DEFAULT_CONFIG: dict[str, dict[str, Any]] = {
    "llm": {"provider": "", "base_url": "", "api_key": "", "model": "", "temperature": 0.7,
            # 思考型模型的思维链：开=更准但首字要等 30~100s，关=1~3s 出答案
            "thinking": False},
    # embedding 顶层字段是「当前生效」的一套（mode 决定 provider/model/dim/api_key 的归属），
    # cloud / ollama 两个子对象各自缓存另一套的 provider/model/dim/api_key，
    # 切换运行方式时前端据此自动恢复，互不覆盖（见 _split_embedding / _merge_embedding）。
    "embedding": {
        "mode": "cloud",
        "provider": "",
        "api_key": "",
        "model": "",
        "dim": 1024,
        "cloud": {"provider": "", "api_key": "", "model": "", "dim": 1024},
        "ollama": {"provider": "", "api_key": "", "model": "", "dim": 0},
    },
    # 索引位置（售后/个人/PDF/数据库/项目开发各最多 3 个，第 1 个为主位置；留空则回落旧单值字段）
    # after_sales_roots 售后笔记 / memo_roots 个人笔记
    # pdf_roots PDF 手册（仅手册界面浏览/预览，不作为知识库索引来源）
    # db_roots 知识库资料目录（其中的 Markdown 会被解析切块进索引）/ code_roots 代码仓库
    # draft_roots 草稿箱（右侧 dock 速记，单目录生效；留空 = 个人笔记第 1 个位置下的 草稿箱/）
    # 注意：程序自身的 SQLite 库文件位置不在这里，见 data/instance.json 的 db_file_dir
    "paths": {
        "vault_root": "",
        "notes_folder": "客户售后问题",
        "pdf_root": "",
        "code_roots": [],
        "after_sales_roots": [],
        "memo_roots": [],
        "pdf_roots": [],
        "db_roots": [],
        "draft_roots": [],
    },
    "index.whitelist": {"folders": ["客户售后问题"], "excluded": []},
    # 检索与切分参数（设置页可调；改切分参数只对之后的索引/重建生效）
    "retrieval": {
        "top_k": 8,            # 进 prompt 的片段数
        "min_similarity": 0.0,  # 余弦相似度下限，0 = 不设阈值
        "chunk_size": 1200,     # 笔记切块上限（字符）
        "pdf_chunk_size": 900,  # 手册 PDF 切块上限（字符）
        "chunk_overlap": 0,     # 相邻块重叠字符数
        "history_turns": 10,    # 追问携带的历史消息条数（0 = 不带）
        "embed_max_chars": 700,  # 送进嵌入模型的正文截断长度
        # 本地 reranker（BGE cross-encoder，FlagEmbedding 推理）：先召回一批，再精排取前 top_k
        "rerank_enabled": False,     # 是否启用精排
        "rerank_model_path": "",     # 权重目录（如 D:/models/bge-reranker-v2-m3）
        "rerank_top_n": 30,          # 召回给 reranker 的候选条数（越大越慢，个人规模 30 够用）
        "rerank_keep": 8,            # 精排后保留进 prompt 的条数（通常 = top_k）
        # 跨语言扩展（2026-12-02）：中文提问 → 英文术语，补英文手册的词汇缺口。
        # 关掉后回到「只按原文 bigram 检索」，问「回零方式」就搜不到 Homing Methods。
        "cross_lingual_expand": True,   # 是否做查询侧跨语言扩展（内置术语表）
        "expand_llm_fallback": True,    # 术语表没命中时，是否让 LLM 兜底翻成英文检索词
        # 目录映射（2026-12-02）：让 LLM 从手册真实章节标题里挑 1~3 个最相关的，
        # 再取该章节的块进候选池。专治「位置触发 / 飞拍」这类手册里叫法完全不同的
        # 行业黑话——术语表永远收不全，而手册目录是现成的功能清单。
        "catalog_expand": True,   # 是否启用目录映射召回（多一路，多 2~4s）
        "catalog_llm": True,      # 是否让 LLM 选章节（关掉只保留术语表，覆盖率会大跌）
        # 按节回填（2026-12-06）：「ACS 回零」这类专题问题、命中的块又被切碎时，
        # 沿 seq 把同一节的后续块一起给模型（否则只剩一张表，答不出参数/示例）。
        "section_expand": True,   # 专题问题是否按节回填（见 rag_service._section_expand）
        "page_backfill": True,    # 是否做页级回填（见 page_index / rag_service._page_backfill）
        "example_backfill": True, # 资料里没有示例时，补捞同手册含 Example 的那页（见 _example_rows）
        # 目录路（2026-12-07）：问题 → 手册章节 → 页码范围 → 整页（L3→L4）。
        # 与 catalog 的分工：catalog 让 LLM 猜章节（治「飞拍」这类术语体系不同的黑话），
        # 这条路按标题字面匹配、不走 LLM，页码是精确的（拿到就直读该页）。
        "toc_route": True,        # 是否启用目录索引召回（见 toc_index / rag_service._toc_rows）
        # 章节向量路（2026-12-08）：章节标题语义定位，治「飞拍/位置触发」这类字面路 0 命中
        # 的黑话。只在目录字面路没强命中时跑一次 embedding（见 section_index / rag_service）。
        "section_vector": True,   # 是否启用章节向量召回
    },
    "dashboard": {"follow_up_days": 7, "default_range": "month"},
    # 外观（设置页「背景图片」）：图片目录 + 当前文件名；文件名为空 = 前端内置的 /bg.jpg。
    # 存后端而不是 localStorage：换成壁纸属于「这台机器的工作台长什么样」，
    # 不该因为清了浏览器缓存、换了端口就回到默认图。
    "ui": {"wallpaper_dir": "", "wallpaper": ""},
    "backup": {"dir": "", "keep": 7},
    # 联网搜索（设置页「联网搜索」）：本地知识库零命中时才调用一次，按次计费（博查）。
    # enabled 关闭 = 完全不联网；api_key 留空 = 未配置（与 llm 同一套掩码语义）。
    # count 返回条数 / max_chars 单条正文截断 / freshness 时间范围 / base_url 留空走官方地址。
    "search": {
        "enabled": False,
        "provider": "bocha",
        "api_key": "",
        "base_url": "",
        "count": 8,
        "max_chars": 1200,
        "timeout": 20,
        "freshness": "noLimit",
        # 屏蔽站点（逗号分隔，按域名后缀匹配）：文档分享站只有试读片段，正文抓不全，
        # 实测一条查询 8 条里 5 条是豆丁/原创力/道客，把真正有用的资料挤掉了。
        "block_sites": "docin.com, book118.com, doc88.com, renrendoc.com, taodocs.com, "
                       "wenku.baidu.com, 11467.com, huangye88.com",
    },
    # 快捷键（前端「快捷键」弹窗可改；组合键存规范字符串，形如 Ctrl+K / Alt+1）
    # cycle_scope 切换检索范围 / open_terminal 打开终端 / toggle_dock 知识助手⇄草稿箱
    # close_dock 收起右侧面板 / save_note 保存笔记
    # new_note、send 为预留键（前端暂未接线，保留以免旧配置被抹掉）
    "shortcuts": {
        "cycle_scope": "Ctrl+K",
        "open_terminal": "Alt+3",
        "toggle_dock": "Alt+1",
        "close_dock": "Alt+2",
        "save_note": "Ctrl+S",
        "new_note": "Ctrl+N",
        "send": "Enter",
    },
}


def load_all(conn) -> dict[str, Any]:
    """读取全部配置；api_key 脱敏（NFR-SEC-03：密钥永不出后端）。

    深拷贝 DEFAULT_CONFIG：`{k: dict(v)}` 只是浅拷贝，`embedding.cloud/ollama` 仍是
    同一个对象，_migrate_embedding/_mask_secrets 会把 api_key 从全局默认里删掉，
    下一次读取就 KeyError（实测串行跑测试必现）。
    """
    rows = {r["key"]: json.loads(r["value_json"]) for r in conn.execute("SELECT key, value_json FROM config")}
    merged = copy.deepcopy(DEFAULT_CONFIG)
    for k, v in rows.items():
        merged.setdefault(k, {})
        if isinstance(v, dict) and isinstance(merged[k], dict):
            merged[k].update(v)
        else:
            merged[k] = v
    _migrate_embedding(merged.get("embedding") or {})
    _mask_secrets(merged)
    return merged


def get_raw(conn, key: str) -> dict[str, Any]:
    """内部读取单个配置的原始值（含 api_key 明文）——仅限后端内部使用（如测试连接）。"""
    row = conn.execute("SELECT value_json FROM config WHERE key = ?", (key,)).fetchone()
    merged = copy.deepcopy(DEFAULT_CONFIG.get(key, {}))
    if row is not None:
        merged.update(json.loads(row["value_json"]))
    if key == "embedding":
        _migrate_embedding(merged)
    return merged


def _migrate_embedding(emb: dict[str, Any]) -> None:
    """把旧的单套 embedding 配置迁移成 cloud/ollama 双套（幂等）。

    旧数据只有顶层 provider/model/api_key/dim，没有 cloud/ollama 子对象；
    此时把顶层这套复制到两边的子对象里作为初始值，保证切换时两边都有记忆。
    """
    for mode in ("cloud", "ollama"):
        sub = emb.get(mode)
        if not isinstance(sub, dict):
            sub = {}
            emb[mode] = sub
        for key in ("provider", "api_key", "model", "dim"):
            # 子对象缺的字段用顶层当前值补齐；顶层缺则用 DEFAULT 兜底
            if key not in sub:
                default = DEFAULT_CONFIG["embedding"][mode][key]
                sub[key] = emb.get(key, default)
        # 本地 Ollama 免 Key：迁移时别把云端密钥带进 ollama 子对象
        if mode == "ollama":
            sub["api_key"] = ""


def _split_embedding(patch_emb: dict[str, Any]) -> dict[str, Any]:
    """保存 embedding 时：把顶层当前值同步进 mode 对应的子对象。

    前端提交的 payload 里 mode 即当前选中的运行方式，顶层 provider/model/dim/api_key
    是这套的值；把它们写回 emb[mode]，另一套的缓存保持不变。
    """
    out = dict(patch_emb)
    mode = out.get("mode") or "cloud"
    sub = dict(out.get(mode) or {})
    for key in ("provider", "model", "dim"):
        if key in out:
            sub[key] = out[key]
    # api_key：空/掩码 = 保留子对象里已存的密钥（与顶层 api_key 保留逻辑一致）
    ak = out.get("api_key")
    if ak and ak != API_KEY_MASK:
        sub["api_key"] = ak
    out[mode] = sub
    return out


def save_many(conn, patch: dict[str, Any]) -> list[str]:
    """局部更新配置并广播热生效事件（04 文档：api_key 传空/掩码 = 不修改）。"""
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    saved: list[str] = []
    current = {r["key"]: json.loads(r["value_json"]) for r in conn.execute("SELECT key, value_json FROM config")}
    emb_model_changed: tuple[str, str] | None = None

    for key, value in patch.items():
        if key in ("llm", "embedding", "search") and isinstance(value, dict):
            old = current.get(key, {})
            if not value.get("api_key") or value.get("api_key") == API_KEY_MASK:
                # 掩码/空值 = 保留原密钥，密钥永不被前端写回
                value["api_key"] = old.get("api_key", "")
        if key == "embedding" and isinstance(value, dict):
            # 记录向量模型是否变化：变了就要清空旧向量、全部笔记/手册标待索引（R4 维度一致性）
            old_model = (current.get("embedding") or {}).get("model") or ""
            new_model = (value.get("model") or "").strip()
            if new_model and new_model != old_model:
                emb_model_changed = (old_model, new_model)
            # 把顶层当前值同步进 mode 对应子对象，保证 cloud/ollama 双套各自记忆
            value = _split_embedding(value)
        merged = {**current.get(key, {}), **value} if isinstance(value, dict) else value
        # 检索/切分参数写库前先钳：前端已钳过一遍，这里兜住直接打 API 的调用方
        if key == "retrieval" and isinstance(merged, dict):
            merged = _clamp_retrieval(merged)
        conn.execute(
            "INSERT INTO config (key, value_json, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
            (key, json.dumps(merged, ensure_ascii=False), now),
        )
        saved.append(key)

    conn.commit()
    event: dict[str, Any] = {"keys": saved}
    if emb_model_changed is not None:
        event["embedding_model_changed"] = {"old": emb_model_changed[0], "new": emb_model_changed[1]}
    broker.publish("config.updated", event)
    return saved


# 检索/切分参数的合法区间（设置页可填任意值，越界在这里钳，避免脏配置把检索搞挂）
_PARAM_BOUNDS: dict[str, tuple[float, float]] = {
    "top_k": (1, 30),
    "min_similarity": (0.0, 1.0),
    "chunk_size": (200, 4000),
    "pdf_chunk_size": (300, 4000),
    "chunk_overlap": (0, 500),
    "history_turns": (0, 50),
    "embed_max_chars": (100, 8000),
    "rerank_top_n": (5, 100),
    "rerank_keep": (1, 30),
}

# 数值型键（其它是字符串/布尔，不进 _num 的钳制）
_INT_KEYS = ("top_k", "chunk_size", "pdf_chunk_size", "chunk_overlap", "history_turns",
             "embed_max_chars", "rerank_top_n", "rerank_keep")


def _num(value: Any, default: float) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    return n if n == n else default  # NaN 兜底


def _flag(value: Any, default: bool) -> bool:
    """布尔参数：缺省用默认值；字符串 "false"/"0"/"off" 也认作关（前端序列化可能写歪）。"""
    if value is None or value == "":
        return default
    return str(value).strip().lower() not in ("false", "0", "off", "no")


def retrieval_params(conn) -> dict[str, Any]:
    """检索与切分参数（含钳制）：检索线程与索引线程都从这里取，不各自读常量。

    重叠还要额外压到「分块大小的一半」以内，否则切块会在原地打转（每块都塞满上一块）。
    """
    return _clamp_retrieval(get_raw(conn, "retrieval"))


def _clamp_retrieval(raw: dict[str, Any]) -> dict[str, Any]:
    """把一组 retrieval 参数钳进合法区间（写库与读库都走这里，库里不会留下脏值）。"""
    out: dict[str, Any] = {}
    for key, (lo, hi) in _PARAM_BOUNDS.items():
        default = float(DEFAULT_CONFIG["retrieval"][key])
        out[key] = max(lo, min(hi, _num(raw.get(key), default)))
    for key in _INT_KEYS:
        out[key] = int(round(out[key]))
    cap = max(0, min(out["chunk_size"], out["pdf_chunk_size"]) // 2)
    out["chunk_overlap"] = min(out["chunk_overlap"], cap)
    # reranker 布尔：显式传入字符串 "false"/"0" 也算关，避免前端序列化把布尔写歪
    out["rerank_enabled"] = _flag(raw.get("rerank_enabled"), False)
    # reranker 模型路径：字符串，不去数字钳制
    out["rerank_model_path"] = str(raw.get("rerank_model_path") or "").strip()
    # 跨语言扩展 / 术语表 LLM 兜底 / 目录映射（2026-12-09）：设置页里这四个开关**已整块删除**
    # （用户要求），改成代码里固定开启。历史配置里可能还留着 false（早期调试留下的），这里直接
    # 忽略——界面上没有开关、行为却悄悄少掉几路召回，比留一个没人看得懂的开关更危险。
    # 评测脚本（`eval_retrieval._prepare_profile`）是在本函数**之后**覆盖的，仍可关掉做对照。
    out["cross_lingual_expand"] = True
    # 术语表 LLM 兜底 **关掉**（2026-12-09 三次独立测量）：同一批 34 条 golden，只改这一项——
    #   超时 8s（扩展常跑）→ 32/34 @5 / MRR 0.843 / p95 15.3s
    #   超时 3.5s（跑一半）→ 33/34 @5 / MRR 0.849 / p95 4.4s
    #   超时 2.5s（基本跑不成）→ 34/34 @5 / MRR 0.855 / p95 3.8s
    # 扩展越少反而越好：它加的是 `fts_expand`(0.9) / `vector_expand`(0.8) 两路，词一旦泛化
    # （「ACSPL+ 程序怎么执行」被翻成 program execution 这类），就会把真正的讲义挤出前 5。
    # 术语表是可控的、零延迟的，漏网的黑话应当**补进 GLOSSARY**（PEG 就是这么修的），
    # 而不是每次提问让模型自由发挥。代码路径保留：把这一项改回 True 即可启用。
    out["expand_llm_fallback"] = False
    # 目录映射（LLM 从章节清单里挑节）**关掉**（2026-12-09 量过）：LLM 可用时在 34 条 golden 上
    # 产出 0 次（27 条被术语表/目录字面/章节向量抢先跳过，余下 7 条跑了 LLM 也返回空），
    # 却要为这 7 条各花 2~4s。它的招牌场景「飞拍 → Position Event Generation」已由术语表接管。
    # 保留 `_catalog_rows` 代码与 trace 字段：将来出现术语表收不进、章节向量又够不着的黑话时，
    # 把这两项改回 True 即可，不用改调用链。
    out["catalog_expand"] = False
    out["catalog_llm"] = False
    # 按节回填（2026-12-06）：默认开，只在专题问题上生效（见 rag_service._is_topical）
    out["section_expand"] = _flag(raw.get("section_expand"), True)
    out["page_backfill"] = _flag(raw.get("page_backfill"), True)
    # 示例补齐（2026-12-07）：默认开。只在「本次资料一个 Example 都没有」时触发一次 SQL。
    out["example_backfill"] = _flag(raw.get("example_backfill"), True)
    # 目录路（2026-12-07）：默认开。不走 LLM、只读目录表，成本接近 0。
    out["toc_route"] = _flag(raw.get("toc_route"), True)
    # 章节向量路（2026-12-08）：默认开。表未建/无向量时自动缺席（section_index.available）。
    out["section_vector"] = _flag(raw.get("section_vector"), True)
    return out


def _mask_secrets(cfg: dict[str, Any]) -> None:
    for key in ("llm", "embedding", "search"):
        section = cfg.get(key, {})
        api_key = section.get("api_key") or ""
        section["api_key_masked"] = API_KEY_MASK if api_key else ""
        section["api_key_set"] = bool(api_key)
        section.pop("api_key", None)  # 明文密钥不返回前端
        # embedding 的 cloud/ollama 子对象里也各存了一份密钥，同样脱敏
        if key == "embedding":
            for mode in ("cloud", "ollama"):
                sub = section.get(mode)
                if not isinstance(sub, dict):
                    continue
                sub_api = sub.get("api_key") or ""
                sub["api_key_masked"] = API_KEY_MASK if sub_api else ""
                sub["api_key_set"] = bool(sub_api)
                sub.pop("api_key", None)
