"""DeepSeek 采集器（02 第 5.1、第 10 节平台参数表：deepseek_web_search 只支持 deepseek-flash，
引用在 message.annotations 的 url_citation）。

请求：POST https://api.deepseek.com/chat/completions，非流式；
  model=deepseek-flash，thinking=disabled（关闭思考 = 联网搜索，官方称与网页端联网搜索一致），
  tools=[{"type": "deepseek_web_search"}]，不设 tool_choice（官方：不能指定）。
官方文档：https://api-docs.deepseek.com/ 「联网工具」页。
"""

import json

from .. import secrets_env
from . import base

PLATFORM = "deepseek"
URL = "https://api.deepseek.com/chat/completions"
MODEL = "deepseek-flash"
MAX_TOKENS = 2048  # 设计默认值，试跑后修正


def build_request(question: str, history: list | None = None) -> dict:
    """history＝追问的上文：[{"role":"user",…},{"role":"assistant",…}]，只放回答正文（不放思维链）。"""
    return {
        "model": MODEL,
        "messages": list(history or []) + [{"role": "user", "content": question}],
        "thinking": {"type": "disabled"},
        "tools": [{"type": "deepseek_web_search"}],
        "max_tokens": MAX_TOKENS,
        "stream": False,
    }


def call(question: str, history: list | None = None, **kw) -> tuple[dict, base.CallResult]:
    payload = build_request(question, history)
    headers = secrets_env.auth_headers(PLATFORM)  # 只在内存
    res = base.post_json(URL, payload, headers, **kw)
    del headers
    return payload, res


def norm_usage(u: dict) -> dict:
    """统一用量字段：兼容 prompt_tokens／completion_tokens／prompt_cache_hit_tokens（Chat Completions）
    与 input_tokens／cache_read_input_tokens／output_tokens（官方「用量与计费」表）两种写法。"""
    u = u or {}
    hit = u.get("prompt_cache_hit_tokens", u.get("cache_read_input_tokens")) or 0
    if u.get("prompt_cache_miss_tokens") is not None:
        miss = u["prompt_cache_miss_tokens"]
    elif u.get("prompt_tokens") is not None:
        miss = u["prompt_tokens"] - hit
    else:
        miss = u.get("input_tokens") or 0
    out = u.get("completion_tokens", u.get("output_tokens")) or 0
    return {"hit": int(hit), "miss": int(miss), "out": int(out), "total": int(hit) + int(miss) + int(out)}


def parse(body: bytes) -> dict:
    """从响应原文取：回答文本、引用（annotations 顺序，按 URL 去重）、搜索结果数、结束原因、模型名、用量。"""
    j = json.loads(body.decode("utf-8"))
    if j.get("error") is not None:  # 官方：生成中途出错时 HTTP 仍为 200，响应体为 {"error": {...}, "usage": {...}}
        e = j["error"] if isinstance(j["error"], dict) else {}
        return {"error": str(e.get("type") or e.get("code") or "error"), "text": "", "citations": [],
                "finish_reason": None, "model": j.get("model"), "usage": j.get("usage") or {},
                "n_search_calls": 0, "n_sources": 0}
    choice = (j.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    cites, seen = [], set()
    for a in msg.get("annotations") or []:
        if a.get("type") != "url_citation":
            continue
        uc = a.get("url_citation") or {}
        url = uc.get("url")
        if not url or url in seen:
            continue
        seen.add(url)
        cites.append({"url": url, "title": uc.get("title"), "kind": "角标引用"})
    n_sources, n_search = 0, 0
    for step in msg.get("server_tool_calls") or []:
        for c in step.get("calls") or []:
            if c.get("type") == "deepseek_web_search":
                n_search += 1
                n_sources += len(c.get("sources") or [])
    # 复核 L-4：搜索次数以 usage.server_tool_use.tool_search 为准（计费口径）；没有该字段时退回按 calls 数
    stu = ((j.get("usage") or {}).get("server_tool_use") or {}).get("tool_search")
    if isinstance(stu, int):
        n_search = stu
    return {
        "error": None,
        "text": msg.get("content") or "",
        "citations": cites,
        "citation_source": "annotations" if cites else "无",
        "finish_reason": choice.get("finish_reason"),
        "model": j.get("model"),
        "usage": j.get("usage") or {},
        "n_search_calls": n_search,
        "n_sources": n_sources,
    }
