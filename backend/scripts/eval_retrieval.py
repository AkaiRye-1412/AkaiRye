#!/usr/bin/env python
"""检索评测脚本（只读）：按 golden.jsonl 跑 rag_service.retrieve()，输出召回/耗时。

用法（在 backend 目录下）：
    python scripts/eval_retrieval.py                     # 默认 golden，确定性模式（不调 LLM）
    python scripts/eval_retrieval.py --allow-llm         # 允许查询计划/catalog LLM（接近生产）
    python scripts/eval_retrieval.py --fts-only          # 只测关键词/元数据路
    python scripts/eval_retrieval.py --no-rerank         # 关精排
    python scripts/eval_retrieval.py --out report.md     # 写报告

设计口径：
- 只读数据库（mode=ro + query_only），不写业务表；
- 默认关闭 LLM 扩展/catalog，保证可重复、低成本；`--allow-llm` 才走生产口径；
- 期望来源按 golden 里的 note_paths / manual_ids+pages / section_hints 匹配；
- `require_all=true` 要求列出的来源全部进前 K；`min_distinct_manuals` 要求至少 N 本不同手册；
- `no_answer=true` 用 `_weak_hit` 判定“本地是否应视为无依据”。

指标：
- Recall@5 / Recall@10：期望来源是否进前 K；
- MRR：首个期望来源名次的倒数（require_all 取最差一组）；
- no_answer：库外题是否正确判为本地无依据；
- latency p50/p95/max。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.core import paths  # noqa: E402
from app.core.config import runtime  # noqa: E402
from app.services import config_service, indexer, query_expand, rag_service, topic_carry  # noqa: E402


def _utcnow() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect_readonly(db: Path) -> sqlite3.Connection:
    """只读连接；sqlite-vec 可用时加载（失败则向量路自然降级）。"""
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    if runtime.enable_vec_ext:
        try:
            import sqlite_vec  # type: ignore[import-not-found]

            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
        except Exception as e:  # noqa: BLE001 —— 评测不因扩展缺失中断
            print(f"warning: sqlite-vec 加载失败，向量路将降级：{e}", file=sys.stderr)
    conn.execute("PRAGMA query_only=ON")
    return conn


def load_golden(path: Path) -> list[dict]:
    cases: list[dict] = []
    for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            case = json.loads(line)
        except json.JSONDecodeError as e:
            raise SystemExit(f"golden 第 {no} 行不是合法 JSON：{e}") from e
        if not isinstance(case, dict) or not case.get("question"):
            raise SystemExit(f"golden 第 {no} 行缺少 question")
        cases.append(case)
    return cases


def _prepare_profile(args) -> None:
    """进程内改写检索参数（不写库）：评测口径与生产隔离。"""
    orig = config_service.retrieval_params

    def patched(conn):
        p = orig(conn)
        # 评测要看到前 10 条，不能被生产默认的 rerank_keep=8 截断
        p["rerank_keep"] = max(int(p.get("rerank_keep") or 8), args.topk)
        p["rerank_top_n"] = max(int(p.get("rerank_top_n") or 30), args.topk * 2)
        if not args.allow_llm:
            # 默认确定性：不走 LLM 扩展 / catalog，避免每次评测的模型波动与费用
            p["expand_llm_fallback"] = False
            p["catalog_expand"] = False
            p["catalog_llm"] = False
        if args.no_rerank:
            p["rerank_enabled"] = False
        return p

    config_service.retrieval_params = patched

    if args.fts_only:
        # 评测可单独看关键词/元数据路：向量化直接返回 None（与未配置 embedding 等价）
        indexer._embed_texts = lambda conn, texts, on_batch=None: None  # noqa: SLF001


def _norm_path(p: str) -> str:
    return Path(str(p or "")).as_posix().lstrip("./").lower()


def _same_path(a: str, b: str) -> bool:
    a, b = _norm_path(a), _norm_path(b)
    return bool(a and b) and (a == b or a.endswith("/" + b) or b.endswith("/" + a))


def _manual_catalog(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT id, name, brand, status FROM manual ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def _resolve_manual_ids(expected: dict, manuals: list[dict]) -> list[int]:
    """优先用 manual_ids；没有时按 manual_names 在 ready 手册里找。"""
    ids = {int(x) for x in (expected.get("manual_ids") or []) if str(x).isdigit()}
    names = [str(x) for x in (expected.get("manual_names") or []) if x]
    if names:
        for m in manuals:
            if m.get("status") != "ready":
                continue
            name = m.get("name") or ""
            if any(n == name or n in name or name in n for n in names):
                ids.add(int(m["id"]))
    return sorted(ids)


def _groups(expected: dict, manuals: list[dict]) -> list[dict]:
    """把 golden 的期望来源拆成可独立匹配的组。"""
    sections = expected.get("section_hints") or []
    pages = [int(p) for p in (expected.get("pages") or []) if str(p).isdigit()]
    out: list[dict] = []
    for path in expected.get("note_paths") or []:
        out.append({"kind": "note", "path": str(path), "sections": sections})
    for mid in _resolve_manual_ids(expected, manuals):
        out.append({"kind": "manual", "manual_id": mid, "pages": pages, "sections": sections})
    return out


def _section_match(chunk: dict, sections: list[str]) -> bool:
    if not sections:
        return True
    title = (chunk.get("title_path") or "").lower()
    return any(str(s).lower() in title for s in sections if s)


def _page_match(chunk: dict, pages: list[int], tolerance: int) -> bool:
    page = chunk.get("page")
    if page is None or not pages:
        return False
    try:
        p = int(page)
    except (TypeError, ValueError):
        return False
    return any(abs(p - q) <= tolerance for q in pages)


def _match_group(chunk: dict, group: dict, tolerance: int) -> bool:
    if group["kind"] == "note":
        if not _same_path(chunk.get("note_path") or "", group["path"]):
            return False
        return _section_match(chunk, group.get("sections") or [])
    if chunk.get("manual_id") != group["manual_id"]:
        return False
    pages = group.get("pages") or []
    sections = group.get("sections") or []
    page_ok = _page_match(chunk, pages, tolerance) if pages else None
    section_ok = _section_match(chunk, sections) if sections else None
    if page_ok is None and section_ok is None:
        return True
    if page_ok is not None and section_ok is not None:
        return bool(page_ok or section_ok)
    return bool(page_ok if page_ok is not None else section_ok)


def _group_label(group: dict) -> str:
    if group["kind"] == "note":
        return f"笔记:{Path(group['path']).name}"
    parts = [f"手册#{group['manual_id']}"]
    if group.get("pages"):
        parts.append("p" + ",".join(str(p) for p in group["pages"][:6]))
    if group.get("sections"):
        parts.append("/".join(str(s) for s in group["sections"][:2]))
    return " ".join(parts)


def _first_rank(chunks: list[dict], group: dict, tolerance: int) -> int | None:
    for i, c in enumerate(chunks, 1):
        if _match_group(c, group, tolerance):
            return i
    return None


def _top_label(chunk: dict | None) -> str:
    if not chunk:
        return "—"
    if chunk.get("source_type") == "web":
        return f"网络:{chunk.get('site_name') or chunk.get('url')}"
    if chunk.get("manual_id"):
        title = (chunk.get("title_path") or "").replace("\n", " ")[:40]
        return f"手册#{chunk['manual_id']} p{chunk.get('page') or '?'} {title}"
    path = Path(chunk.get("note_path") or "").name or "?"
    title = (chunk.get("title_path") or "").replace("\n", " ")[:40]
    return f"笔记 {path} {title}".strip()


def _distinct_manuals(chunks: list[dict], groups: list[dict], k: int, tolerance: int) -> int:
    ids: set[int] = set()
    for c in chunks[:k]:
        for g in groups:
            if g["kind"] == "manual" and _match_group(c, g, tolerance):
                ids.add(int(g["manual_id"]))
                break
    return len(ids)


def _pass_at(ranks: list[int | None], require_all: bool, k: int,
             distinct: int, min_distinct: int) -> bool:
    if require_all:
        if not all(r is not None and r <= k for r in ranks):
            return False
    elif not any(r is not None and r <= k for r in ranks):
        return False
    return distinct >= min_distinct


def _local_no_answer(conn, question: str, result: dict) -> tuple[bool, dict]:
    """复刻 _generate_worker 的“本地无依据”判定（不跑 LLM、不联网）。

    只调 _weak_hit 不够：生产里还会做设备跑题（off_topic）、库里有没有这台设备
    （_device_missing）、问题概念是否被覆盖（_concept_missing）。库外题（松下 A6L）
    往往能捞到“顺带提到松下”的片段，只看 _weak_hit 会误判成有依据。
    """
    chunks = result.get("chunks") or []
    info: dict = {"focus": [], "off_topic": False, "weak_hit": False,
                  "concept_missing": False, "note_hit": False}
    if not chunks:
        info["reason"] = "no_chunks"
        return True, info
    note_hit = any(c.get("note_title_hit") for c in chunks)
    info["note_hit"] = note_hit
    if note_hit:
        info["reason"] = "note_hit"
        return False, info
    focus = topic_carry.subject_tokens(question)
    info["focus"] = focus
    off_topic = bool(focus) and not topic_carry.covers(topic_carry.chunk_texts(chunks), focus)
    if not off_topic and focus and rag_service._device_missing(conn, focus):  # noqa: SLF001
        off_topic = True
    info["off_topic"] = off_topic
    groups = query_expand.glossary_groups(query_expand.normalize(question))
    concept_missing = bool(chunks) and not result.get("catalog") and not result.get("toc") \
        and rag_service._concept_missing(chunks, groups)  # noqa: SLF001
    info["concept_missing"] = concept_missing
    weak = bool(rag_service._weak_hit(chunks, result, question))  # noqa: SLF001
    info["weak_hit"] = weak
    info["reason"] = "off_topic" if off_topic else (
        "concept_missing" if concept_missing else ("weak_hit" if weak else "strong_local")
    )
    return bool(off_topic or concept_missing or weak), info


def _evaluate_case(conn, case: dict, manuals: list[dict], args) -> dict:
    expected = case.get("expected") or {}
    groups = _groups(expected, manuals)
    question = str(case.get("question") or "")
    scope = case.get("scope") or {"mode": "all"}
    t0 = time.perf_counter()
    try:
        result = rag_service.retrieve(
            conn, question, scope,
            top_k=args.topk,
            history_hint=case.get("history_hint"),
        )
        chunks = result.get("chunks") or []
        error = ""
    except Exception as e:  # noqa: BLE001 —— 单题异常不中断整批评测
        chunks, result, error = [], {}, f"{type(e).__name__}: {e}"
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    require_all = bool(expected.get("require_all"))
    min_distinct = int(expected.get("min_distinct_manuals") or 0)
    ranks = [_first_rank(chunks, g, args.page_tolerance) for g in groups]
    distinct5 = _distinct_manuals(chunks, groups, 5, args.page_tolerance)
    distinct10 = _distinct_manuals(chunks, groups, 10, args.page_tolerance)

    local_info: dict = {}
    if expected.get("no_answer"):
        # 库外题：复刻生产的本地判定（无候选 / 设备跑题 / 概念缺失 / 弱命中）
        no_hit, local_info = _local_no_answer(conn, question, result)
        pass5 = pass10 = no_hit
        mrr = None
    else:
        pass5 = bool(groups) and _pass_at(ranks, require_all, 5, distinct5, min_distinct)
        pass10 = bool(groups) and _pass_at(ranks, require_all, 10, distinct10, min_distinct)
        hit_ranks = [r for r in ranks if r is not None]
        if require_all and not all(r is not None for r in ranks):
            mrr = 0.0
        elif hit_ranks:
            mrr = 1.0 / min(hit_ranks)
        else:
            mrr = 0.0

    hits = []
    for g, r in zip(groups, ranks):
        hits.append(f"{_group_label(g)}:{r if r is not None else '—'}")
    return {
        "id": case.get("id"),
        "question": question,
        "scope": scope,
        "tags": case.get("tags") or [],
        "pass5": pass5,
        "pass10": pass10,
        "mrr": mrr,
        "ranks": ranks,
        "group_labels": [_group_label(g) for g in groups],
        "group_hits": "；".join(hits) if hits else "—",
        "top": _top_label(chunks[0] if chunks else None),
        "chunks": len(chunks),
        "latency_ms": elapsed_ms,
        "error": error,
        "no_answer": bool(expected.get("no_answer")),
        "require_all": require_all,
        "min_distinct_manuals": min_distinct,
        "distinct_manuals": distinct10,
        "local_reason": local_info.get("reason") or "",
        "local_focus": local_info.get("focus") or [],
        "off_topic": bool(local_info.get("off_topic")),
        "weak_hit": bool(local_info.get("weak_hit")),
        "concept_missing": bool(local_info.get("concept_missing")),
        "brand_fallback": bool(result.get("brand_fallback")),
    }


def _fmt_pct(n: int, total: int) -> str:
    return f"{n}/{total}（{n / total * 100:.1f}%）" if total else f"{n}/0"


def build_report(cases: list[dict], rows: list[dict], args, db_path: Path,
                 warmup_ms: int = 0) -> str:
    total = len(rows)
    ok5 = sum(1 for r in rows if r["pass5"])
    ok10 = sum(1 for r in rows if r["pass10"])
    no_cases = [r for r in rows if r["no_answer"]]
    no_ok = sum(1 for r in no_cases if r["pass10"])
    mrr_values = [r["mrr"] for r in rows if r["mrr"] is not None]
    mrr = sum(mrr_values) / len(mrr_values) if mrr_values else 0.0
    lat = sorted(r["latency_ms"] for r in rows)

    def pct(p: float) -> int:
        if not lat:
            return 0
        idx = min(len(lat) - 1, max(0, int(round((len(lat) - 1) * p))))
        return lat[idx]

    out: list[str] = [
        "# 检索评测报告",
        "",
        f"- 数据库：`{db_path}`",
        f"- 评测口径：topk={args.topk}，page_tolerance={args.page_tolerance}，"
        f"LLM={'开' if args.allow_llm else '关'}，"
        f"rerank={'关' if args.no_rerank else '按配置'}，"
        f"fts_only={'是' if args.fts_only else '否'}",
        f"- 用例：{total}",
        f"- Recall@5：{_fmt_pct(ok5, total)}",
        f"- Recall@10：{_fmt_pct(ok10, total)}",
        f"- MRR：{mrr:.3f}",
        f"- 库外题（no_answer）：{_fmt_pct(no_ok, len(no_cases))}",
        f"- 检索耗时：p50={pct(0.5)}ms，p95={pct(0.95)}ms，max={lat[-1] if lat else 0}ms"
        + (f"（已预热 {warmup_ms}ms，首题模型加载不计入）" if warmup_ms else ""),
        "",
        "## 明细",
        "",
        "| id | 问题 | 范围 | @5 | @10 | MRR | 期望命中 | Top1 | 条数 | 耗时ms | 备注 |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        scope = r["scope"]
        if isinstance(scope, dict):
            mode = scope.get("mode") or "all"
            extra = scope.get("brands") or scope.get("notePath") or (
                f"manual#{scope.get('manualId')}" if scope.get("manualId") else ""
            )
            scope_s = f"{mode}:{extra}" if extra else mode
        else:
            scope_s = str(scope)
        mrr_s = "—" if r["mrr"] is None else f"{r['mrr']:.2f}"
        note = r["error"] or (f"库外:{r['local_reason']}" if r["no_answer"] else "")
        if r["require_all"]:
            note = (note + "；全部命中" if note else "全部命中")
        if r["brand_fallback"]:
            note = (note + "；品牌回退" if note else "品牌回退")
        if r["min_distinct_manuals"]:
            note = (note + f"；≥{r['min_distinct_manuals']}本(实际{r['distinct_manuals']})"
                    if note else f"≥{r['min_distinct_manuals']}本(实际{r['distinct_manuals']})")
        out.append(
            f"| {r['id']} | {r['question']} | {scope_s} | "
            f"{'✓' if r['pass5'] else '✗'} | {'✓' if r['pass10'] else '✗'} | {mrr_s} | "
            f"{r['group_hits']} | {r['top']} | {r['chunks']} | {r['latency_ms']} | {note} |"
        )

    # 按标签分类通过率（只列有 2 条以上的标签，避免噪声）
    tags: dict[str, list[dict]] = {}
    for r in rows:
        for t in r["tags"]:
            tags.setdefault(str(t), []).append(r)
    out += ["", "## 分类通过率（@10）", "", "| 标签 | 用例 | 通过 |", "|---|---|---|"]
    for tag, rs in sorted(tags.items(), key=lambda kv: -len(kv[1])):
        if len(rs) < 2:
            continue
        out.append(f"| {tag} | {len(rs)} | {_fmt_pct(sum(1 for r in rs if r['pass10']), len(rs))} |")
    out.append("")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description="知识助手检索评测（只读）")
    ap.add_argument("--golden", type=Path,
                    default=BACKEND / "tests" / "retrieval_eval" / "golden.jsonl",
                    help="golden.jsonl 路径")
    ap.add_argument("--db", type=Path, default=None, help="数据库路径（默认取运行时配置）")
    ap.add_argument("--topk", type=int, default=10, help="进 prompt 的片段数（默认 10）")
    ap.add_argument("--page-tolerance", type=int, default=1, help="页码容差（默认 ±1 页）")
    ap.add_argument("--allow-llm", action="store_true",
                    help="允许查询计划/catalog LLM（默认关闭，保证确定性）")
    ap.add_argument("--fts-only", action="store_true", help="不走向量路，只测关键词/元数据")
    ap.add_argument("--no-rerank", action="store_true", help="关闭精排")
    ap.add_argument("--out", type=Path, default=None, help="Markdown 报告输出路径")
    ap.add_argument("--json-out", type=Path, default=None, help="JSON 结果输出路径")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 条（冒烟用，0=全部）")
    ap.add_argument("--only", default="", help="只跑指定 id，逗号分隔（如 q13,q24,q26）")
    ap.add_argument("--no-warmup", action="store_true",
                    help="跳过预热（默认先跑一次以加载 embedding/reranker，避免首题耗时失真）")
    args = ap.parse_args()

    golden = args.golden
    if not golden.is_file():
        raise SystemExit(f"golden 不存在：{golden}")
    db_path = args.db or paths.db_path()
    if not Path(db_path).is_file():
        raise SystemExit(f"数据库不存在：{db_path}")

    cases = load_golden(golden)
    if args.only.strip():
        wanted = {x.strip() for x in args.only.split(",") if x.strip()}
        cases = [c for c in cases if str(c.get("id")) in wanted]
    if args.limit and args.limit > 0:
        cases = cases[: args.limit]
    _prepare_profile(args)
    conn = connect_readonly(Path(db_path))
    warmup_ms = 0
    try:
        manuals = _manual_catalog(conn)
        if not args.no_warmup:
            # 预加载 embedding / reranker：否则第一条用例会把模型加载时间算进检索耗时
            t0 = time.perf_counter()
            try:
                rag_service.retrieve(conn, "预热", {"mode": "all"}, top_k=1)
            except Exception as e:  # noqa: BLE001 —— 预热失败不影响后续用例
                print(f"warning: 预热失败：{e}", file=sys.stderr)
            warmup_ms = int((time.perf_counter() - t0) * 1000)
        rows = [_evaluate_case(conn, c, manuals, args) for c in cases]
    finally:
        conn.close()

    report = build_report(cases, rows, args, Path(db_path), warmup_ms=warmup_ms)
    if args.out:
        args.out.write_text(report, encoding="utf-8")
        print(f"已写入 {args.out}")
    else:
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 —— 老终端不支持就按默认编码输出
            pass
        print(report)
    if args.json_out:
        payload = {
            "generated_at": _utcnow(),
            "db": str(db_path),
            "golden": str(golden),
            "args": {
                "topk": args.topk,
                "page_tolerance": args.page_tolerance,
                "allow_llm": args.allow_llm,
                "fts_only": args.fts_only,
                "no_rerank": args.no_rerank,
                "warmup_ms": warmup_ms,
            },
            "cases": rows,
        }
        args.json_out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入 {args.json_out}")


if __name__ == "__main__":
    main()
