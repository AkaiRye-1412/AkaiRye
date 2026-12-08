"""材料层评测：走真实 /api/rag/ask，统计「最后喂给模型的到底是什么」。

为什么需要（2026-12-09）：`eval_retrieval.py` 只看 `retrieve()` 返回的前 10 条，
可 **召回命中 ≠ 被采纳**。q24「位置触发怎么配置 / 飞拍」在基线里 Recall@10 是 ✓，
真实问答却是 `local=0 / web=10`——本地那几条被 `weak_hit` 判弱、又被库外清噪整批丢掉了，
答案全部来自网络。这类「静默退化」在纯召回口径下永远看不见。

本脚本不改代码路径，只按 golden 逐题调 ask 并读 trace，所以它测的是**生产口径**：
判定档位、本地被采纳几条、是否联网、联网查询词、无命中原因。
LLM 配额耗尽时生成会失败，但 trace 在生成之前就已落库，统计照样有效。

    python scripts/eval_materials.py            # 需要服务在 8686 上跑着
    python scripts/eval_materials.py --only q10,q24
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent


def call(base: str, path: str, payload=None, method="GET"):
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"_error": e.code, "_body": e.read().decode()[:160]}


def load_golden(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(json.loads(line))
    return out


def run_case(base: str, case: dict) -> dict:
    s = call(base, "/api/rag/sessions", {"title": f"材料评测 {case['id']}"}, "POST")
    sid = s.get("id")
    if not sid:
        return {"id": case["id"], "error": f"建会话失败 {s}"}
    r = call(base, "/api/rag/ask",
             {"session_id": sid, "question": case["question"], "scope": case["scope"]}, "POST")
    mid = r.get("message_id")
    if not mid:
        return {"id": case["id"], "error": f"提问失败 {r}"}
    # 等到回答落库：配额耗尽时是「生成失败（model_error）」也算完成，trace 已经写好了
    for _ in range(90):
        msg = call(base, f"/api/rag/messages/{mid}")
        if (msg.get("content") or "").strip():
            break
        time.sleep(1)
    d = call(base, f"/api/rag/traces/{mid}")
    t = d.get("trace") or {}
    gates = [k for k, v in (t.get("gates") or {}).items() if v]
    web = t.get("web") or {}
    sel = t.get("selected") or {}
    return {
        "id": case["id"],
        "question": case["question"],
        "scope": case["scope"].get("mode"),
        "trace": bool(t),
        "gates": gates,
        "local": sel.get("local"),
        "web": sel.get("web"),
        "web_triggered": bool(web.get("triggered")),
        "web_query": web.get("query"),
        "no_hit_reason": t.get("no_hit_reason"),
        "elapsed_ms": t.get("elapsed_total_ms") or t.get("total_ms"),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="材料层评测（走真实 ask + trace）")
    ap.add_argument("--golden", type=Path,
                    default=BACKEND / "tests" / "retrieval_eval" / "golden.jsonl")
    ap.add_argument("--base-url", default="http://127.0.0.1:8686")
    ap.add_argument("--only", default="", help="只跑指定 id，逗号分隔")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--json-out", type=Path, default=None)
    args = ap.parse_args()

    cases = load_golden(args.golden)
    if args.only:
        want = {x.strip() for x in args.only.split(",") if x.strip()}
        cases = [c for c in cases if c["id"] in want]
    if args.limit:
        cases = cases[: args.limit]
    if not cases:
        raise SystemExit("没有可跑的用例")

    rows = []
    for i, case in enumerate(cases, 1):
        row = run_case(args.base_url, case)
        rows.append(row)
        if "error" in row:
            print(f"[{i}/{len(cases)}] {row['id']} 失败：{row['error']}")
            continue
        flag = ""
        if row["local"] == 0 and not row["gates"] and row["trace"]:
            flag = "  ← 本地零采纳"
        print(f"[{i}/{len(cases)}] {row['id']:>4} 本地 {row['local']} / 网络 {row['web']}"
              f" | {','.join(row['gates']) or '本地命中'} | {row['elapsed_ms']}ms{flag}")

    ok = [r for r in rows if "error" not in r and r["trace"]]
    if not ok:
        raise SystemExit("没有拿到任何 trace（服务没起或全失败）")

    web_cases = [r for r in ok if r["web_triggered"]]
    zero_local = [r for r in ok if (r["local"] or 0) == 0]
    web_only = [r for r in ok if (r["local"] or 0) == 0 and (r["web"] or 0) > 0]
    gates = Counter(g for r in ok for g in (r["gates"] or []))
    reasons = Counter(r["no_hit_reason"] for r in ok if r["no_hit_reason"])

    print("\n## 材料层汇总")
    print(f"- 用例：{len(ok)}（失败 {len(rows) - len(ok)}）")
    print(f"- 本地零采纳：{len(zero_local)}/{len(ok)}"
          f"（其中全靠网络：{len(web_only)}，反问：{gates.get('clarify', 0)}）")
    print(f"- 触发联网：{len(web_cases)}/{len(ok)}")
    print(f"- 判定档位：{dict(gates) or '无（全部本地命中）'}")
    print(f"- 无命中原因：{dict(reasons) or '无'}")

    if zero_local:
        print("\n| id | 问题 | 本地 | 网络 | 判定 | 联网查询 |")
        print("|---|---|---|---|---|---|")
        for r in zero_local:
            print(f"| {r['id']} | {r['question']} | {r['local']} | {r['web']} | "
                  f"{','.join(r['gates']) or '—'} | {r['web_query'] or '—'} |")

    if args.json_out:
        args.json_out.write_text(json.dumps(rows, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        print(f"\n已写入 {args.json_out}")


if __name__ == "__main__":
    main()
