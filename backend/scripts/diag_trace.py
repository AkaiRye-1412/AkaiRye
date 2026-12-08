"""一次性诊断：对若干问题走真实 ask 流程，打印 trace 的判定与各路召回。

LLM 配额耗尽的今天，生成会失败，但检索日志（含 gates/web）照写——
这正好是验证「为什么去联网」最省事的方式。
"""

import json
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8686"


def call(path: str, payload=None, method="GET"):
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"_error": e.code, "_body": e.read().decode()[:200]}


def main(questions):
    for q in questions:
        # 每条问题单独开一个会话：同一会话并发提问会 409（state_conflict）
        s = call("/api/rag/sessions", {"title": "trace 诊断"}, "POST")
        sid = s.get("id")
        r = call("/api/rag/ask", {"session_id": sid, "question": q, "scope": {"mode": "all"}},
                 "POST")
        mid = r.get("message_id")
        if not mid:
            print(f"{q!r} → ask 失败 {r}")
            continue
        # 等生成结束（配额耗尽时会落一条「生成失败」，同样要等它落库）
        for _ in range(60):
            msg = call(f"/api/rag/messages/{mid}")
            if (msg.get("content") or "").strip():
                break
            time.sleep(1)
        d = call(f"/api/rag/traces/{mid}")
        t = d.get("trace") or {}
        gates = [k for k, v in (t.get("gates") or {}).items() if v]
        routes = [(x["name"], x["candidates"], x["in_scope"]) for x in (t.get("routes") or [])
                  if x.get("candidates")]
        loc = t.get("locate") or {}
        web = t.get("web") or {}
        sel = t.get("selected") or {}
        print(f"\n=== {q}")
        print(f"  判定 {gates or '本地命中'} | 无命中原因 {t.get('no_hit_reason')}")
        print(f"  取回 本地 {sel.get('local')} / 网络 {sel.get('web')} | 联网 {web.get('triggered')} "
              f"{web.get('query')!r}")
        print(f"  路径 {routes}")
        print(f"  定位 toc_strong={loc.get('toc_strong')} secv_strong={loc.get('secv_strong')} "
              f"catalog_skipped={loc.get('catalog_skipped')}")
        sv = loc.get("section_vector") or []
        print(f"  章节向量 {[(x.get('manual_id'), x.get('page'), round(x.get('cosine') or 0, 3)) for x in sv]}")


if __name__ == "__main__":
    qs = sys.argv[1:] or ["什么问题", "问题描述", "郑州美食推荐", "位置触发怎么配置 / 飞拍"]
    main(qs)
