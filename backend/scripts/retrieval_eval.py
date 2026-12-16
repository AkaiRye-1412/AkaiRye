#!/usr/bin/env python
"""检索评测：拿一批带标准答案的真实问题跑 retrieve()，出命中率/MRR/耗时。

用法（在 backend 目录下）：
    python scripts/retrieval_eval.py                          # 全部样本，真实链路
    python scripts/retrieval_eval.py --offline                # 不走 LLM（术语表 + FTS + 向量 + 目录路）
    python scripts/retrieval_eval.py --id acs-homing -v       # 单题，打印命中的片段
    python scripts/retrieval_eval.py --save base.json         # 存基线
    python scripts/retrieval_eval.py --baseline base.json     # 和基线逐题对比

为什么有这个脚本（2026-12-13）：
rag_service 里有十来处人工标定的阈值和权重（CMD_WEIGHT=1.8、DOC_REL_FLOOR=0.45、
TOPICAL_WEAK_RERANK=0.22…），代码注释里多次写着「样本只有 N 条，后续有评估集再调」。
没有评测集时改任何一个数都是盲调——而且召回有十来路，改一处会悄悄影响另一处。
本脚本提供一个固定标尺：同一批问题、同一个库，改参数前后各跑一次，看 hit@k / MRR 变化。

样本格式见 eval/retrieval_eval.jsonl（一行一题，首行是字段说明）。锚点匹配规则：
一个问题给出若干个 anchor，只要**任意一个** anchor 的全部字段都在某条返回片段上成立，
这题就算命中；名次取该 anchor 在返回顺序里最靠前的那个。

只读数据库，可与后端同时运行。注意：
- 默认走真实链路，会调用 LLM（query_expand 兜底 + catalog 选章节）和 embedding 接口，
  每题 1~5 秒、有少量费用；结果按进程缓存，同一问题重复跑不重复花钱。
- `--offline` 关掉两处 LLM 调用（术语表仍然生效），结果稳定、零费用，适合快速回归。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.db import database  # noqa: E402
from app.services import (  # noqa: E402
    branding, catalog, config_service, query_expand, rag_service, topic_carry,
)

DEFAULT_SAMPLES = BACKEND / "eval" / "retrieval_eval.jsonl"


# ---- 样本读取 ----------------------------------------------------------------

def load_samples(path: Path) -> list[dict]:
    out: list[dict] = []
    for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        try:
            item = json.loads(s)
        except json.JSONDecodeError as e:
            raise SystemExit(f"样本第 {no} 行不是合法 JSON：{e}")
        if not item.get("id") or not item.get("question"):
            raise SystemExit(f"样本第 {no} 行缺 id / question")
        out.append(item)
    return out


# ---- 锚点匹配 ----------------------------------------------------------------

def _anchor_match(chunk: dict, anchor: dict) -> bool:
    """锚点字段全部成立才算命中（字段见 eval/retrieval_eval.jsonl 头部注释）。"""
    if "manual" in anchor:
        if anchor["manual"].lower() not in (chunk.get("manual_name") or "").lower():
            return False
    if "title" in anchor:
        if not anchor["title"].strip():          # 空串不当条件（否则永远成立）
            pass
        elif anchor["title"].lower() not in (chunk.get("title_path") or "").lower():
            return False
    if "note" in anchor:
        if anchor["note"].lower() not in (chunk.get("note_path") or "").lower():
            return False
    if "page" in anchor:
        if chunk.get("page") != anchor["page"]:
            return False
    return True


def _rank_of(chunks: list[dict], anchors: list[dict]) -> int | None:
    """第一个被命中的锚点在返回顺序里的名次（0 开始）；一个都没有返回 None。"""
    best = None
    for idx, c in enumerate(chunks):
        if any(_anchor_match(c, a) for a in anchors):
            best = idx if best is None else min(best, idx)
    return best


def _label(chunk: dict, width: int = 58) -> str:
    if chunk.get("source_type") == "web":
        return f"[web] {(chunk.get('site_name') or '')} {chunk.get('url') or ''}"[:width]
    if chunk.get("manual_id"):
        name = chunk.get("manual_name") or f"manual#{chunk['manual_id']}"
        page = f" p{chunk['page']}" if chunk.get("page") else ""
        return f"{name}{page} · {(chunk.get('title_path') or '（无标题）')}"[:width]
    return f"{chunk.get('note_path') or '?'} · {(chunk.get('title_path') or '')}"[:width]


# ---- 联网样本判定（镜像 _generate_worker 的本地侧判据，不含真实联网） ------------

def _would_fallback(conn, question: str, result: dict) -> tuple[bool, str]:
    """本地结果按现有规则会不会触发联网兜底（复刻 worker 里的判断顺序）。

    只复刻本地侧三段：捞错设备 / 概念缺失 / 证据过弱；客户名命中笔记的豁免保留。
    web 样本用这个衡量「该走网络的问题有没有被本地答案挡住」。
    """
    chunks = result["chunks"]
    focus = topic_carry.subject_tokens(question)
    note_hit = any(c.get("note_title_hit") for c in chunks)
    if note_hit:
        return False, "笔记整篇命中"
    off_topic = bool(focus) and not topic_carry.covers(
        topic_carry.chunk_texts(chunks), focus)
    if not off_topic and focus and rag_service._device_missing(conn, focus):
        off_topic = True
    if off_topic:
        return True, "捞到别的设备"
    groups = query_expand.glossary_groups(query_expand.normalize(question))
    if chunks and not result.get("catalog") and not result.get("toc") \
            and rag_service._concept_missing(chunks, groups):
        return True, "未覆盖问题概念"
    if rag_service._weak_hit(chunks, result, question):
        return True, "证据过弱"
    return False, ""


# ---- 主流程 -------------------------------------------------------------------

def _prepare_offline(monkeypatch_llm: bool) -> None:
    """--offline：关掉两处 LLM 调用（术语表仍生效），让结果稳定、零费用。"""
    if not monkeypatch_llm:
        return
    query_expand.llm_terms = lambda conn, text: []      # type: ignore[assignment]
    catalog._ask_llm = lambda conn, text: []            # type: ignore[assignment]


def run_sample(conn, sample: dict, top_k: int, verbose: bool) -> dict:
    question = sample["question"]
    scope = branding.resolve_scope(
        sample.get("scope") or {"mode": "all"}, question,
        known=branding.recognition_brands(),
    )
    t0 = time.perf_counter()
    result = rag_service.retrieve(conn, question, scope, top_k=top_k)
    elapsed = int((time.perf_counter() - t0) * 1000)
    chunks = result["chunks"]
    anchors = sample.get("expect") or []
    kind = sample.get("kind") or "manual"

    row = {
        "id": sample["id"],
        "kind": kind,
        "question": question,
        "scope": scope,
        "chunks": len(chunks),
        "elapsed_ms": elapsed,
        "expanded": list(result.get("expanded") or []),
        "vector_used": bool(result.get("vector_used")),
        "reranked": bool(result.get("reranked")),
        "topical": bool(result.get("topical")),
    }
    if kind == "web" or not anchors:
        hit, reason = _would_fallback(conn, question, result)
        row.update({"rank": None, "hit": hit, "web_fallback": reason})
    else:
        rank = _rank_of(chunks, anchors)
        row.update({"rank": rank, "hit": rank is not None and rank < top_k})
    if verbose:
        print(f"\n## {sample['id']}  {question}")
        print(f"   范围 {json.dumps(scope, ensure_ascii=False)}｜扩展 {row['expanded'] or '无'}"
              f"｜{row['chunks']} 块｜{elapsed}ms")
        for i, c in enumerate(chunks[:top_k]):
            mark = "✓" if anchors and any(_anchor_match(c, a) for a in anchors) else " "
            print(f"   {i + 1}.{mark} {_label(c)}")
    return row


def summarize(rows: list[dict]) -> dict:
    hits = [r for r in rows if r["kind"] != "web"]
    webs = [r for r in rows if r["kind"] == "web"]
    ranks = [r["rank"] for r in hits if r["rank"] is not None]
    mrr = sum(1 / (rk + 1) for rk in ranks) / len(ranks) if ranks else 0.0
    return {
        "total": len(rows),
        "manual_note_total": len(hits),
        "hit": sum(1 for r in hits if r["hit"]),
        "hit_rate": (sum(1 for r in hits if r["hit"]) / len(hits)) if hits else 0.0,
        "hit_at_1": sum(1 for r in hits if r["rank"] == 0),
        "hit_at_3": sum(1 for r in hits if r["rank"] is not None and r["rank"] < 3),
        "mrr": mrr,
        "web_total": len(webs),
        "web_ok": sum(1 for r in webs if r["hit"]),
        "avg_ms": sum(r["elapsed_ms"] for r in rows) / len(rows) if rows else 0.0,
    }


def print_summary(s: dict) -> None:
    print("\n" + "=" * 64)
    print(f"样本 {s['total']} 题（手册/笔记 {s['manual_note_total']}，联网 {s['web_total']}）")
    print(f"命中 @top_k：{s['hit']}/{s['manual_note_total']}（{s['hit_rate'] * 100:.1f}%）"
          f"｜@1 {s['hit_at_1']}｜@3 {s['hit_at_3']}")
    print(f"MRR {s['mrr']:.3f}｜本地→联网判定正确 {s['web_ok']}/{s['web_total']}"
          f"｜平均检索 {s['avg_ms'] / 1000:.2f}s")
    print("=" * 64)


def print_deltas(rows: list[dict], base: dict) -> None:
    """和基线逐题对比：新命中 / 新丢失 / 名次变化。"""
    old = {r["id"]: r for r in base.get("samples") or []}
    better: list[str] = []
    worse: list[str] = []
    for r in rows:
        o = old.get(r["id"])
        if o is None:
            continue
        before, after = o.get("rank"), r.get("rank")
        if before == after:
            continue
        if before is None and after is not None:
            better.append(f"{r['id']}: 未命中 → #{after + 1}")
        elif before is not None and after is None:
            worse.append(f"{r['id']}: #{before + 1} → 未命中")
        elif before is not None and after is not None and after < before:
            better.append(f"{r['id']}: #{before + 1} → #{after + 1}")
        elif before is not None and after is not None and after > before:
            worse.append(f"{r['id']}: #{before + 1} → #{after + 1}")
    print("\n相对基线的变化：")
    print("  变好：" + ("；".join(better) if better else "无"))
    print("  变差：" + ("；".join(worse) if worse else "无"))


def main() -> None:
    ap = argparse.ArgumentParser(description="RAG 检索评测（只读库）")
    ap.add_argument("--samples", type=Path, default=DEFAULT_SAMPLES, help="样本 JSONL 路径")
    ap.add_argument("--id", action="append", help="只跑指定 id（可重复）")
    ap.add_argument("--k", type=int, default=None, help="命中名次上限（默认取设置页 top_k）")
    ap.add_argument("--offline", action="store_true", help="关掉 LLM 扩展与目录映射，零费用")
    ap.add_argument("--verbose", "-v", action="store_true", help="打印每题命中的片段")
    ap.add_argument("--save", type=Path, help="把本次结果存成基线 JSON")
    ap.add_argument("--baseline", type=Path, help="和这份基线逐题对比")
    ap.add_argument("--db", type=Path, help="指定数据库文件（默认用运行时配置的库）")
    args = ap.parse_args()

    if args.db:
        import os
        os.environ["WORKBENCH_DB_PATH"] = str(args.db)

    samples = load_samples(args.samples)
    if args.id:
        wanted = set(args.id)
        samples = [s for s in samples if s["id"] in wanted]
        if not samples:
            raise SystemExit(f"没有匹配的样本 id：{sorted(wanted)}")

    _prepare_offline(args.offline)
    if args.offline:
        catalog.clear_cache()
        query_expand.clear_cache()

    conn = database.connect()
    try:
        top_k = args.k or config_service.retrieval_params(conn)["top_k"]
        rows = [run_sample(conn, s, top_k, args.verbose) for s in samples]
        s = summarize(rows)
        print_summary(s)

        bad = [r for r in rows if not r["hit"]]
        if bad:
            print("\n未命中：")
            for r in bad:
                extra = f"（{r.get('web_fallback')}）" if r.get("kind") == "web" else ""
                print(f"  - {r['id']}: {r['question']}｜{r['chunks']} 块{extra}")

        if args.baseline:
            print_deltas(rows, json.loads(args.baseline.read_text(encoding="utf-8")))
        if args.save:
            payload = {
                "summary": s,
                "top_k": top_k,
                "offline": bool(args.offline),
                "samples": rows,
            }
            args.save.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"\n基线已写入 {args.save}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
