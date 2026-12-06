"""OpenAI 兼容 Chat Completions 采集器：腾讯混元（TokenHub）。

依据（2026-12-06 00:0x 上海时间检索官方文档）：
- TokenHub 语言模型调用概览 https://cloud.tencent.com/document/product/1823/130079 ：广州 Base URL
  https://tokenhub.tencentmaas.com/v1；POST /v1/chat/completions；Authorization: Bearer。
- TokenHub 联网搜索 https://cloud.tencent.com/document/product/1823/132358 ：Chat API 用 web_search_options.enable=true
  开启（需在控制台「开通管理 > 插件」打开联网搜索）；**支持矩阵只列 hy4、hy3 等，未列 hy4-flash**；来源在 search_info.search_results。
- OpenAI Chat Completions 协议字段说明 https://cloud.tencent.com/document/product/1823/135872 ：返回 usage、search_info。
所以：hy4-flash 按配置 web_search=false 不开搜索，记录 web_on=关；若配置改为 hy4 并开搜索，web_search_options 才会发出。
模型、是否联网、max_tokens、thinking 等都从 config/platform-params.json 读。解析只取 message.content，不取 reasoning_content。
"""

import json

from .. import secrets_env
from . import base

PLATFORMS = {"hunyuan": {"url": "https://tokenhub.tencentmaas.com/v1/chat/completions", "timeout": 300}}
_ALLOWED_EXTRA = {"max_tokens", "reasoning_effort", "temperature", "top_p", "thinking"}


def params(platform: str) -> dict:
    from .responses_api import _params_file
    j = json.loads(_params_file().read_text(encoding="utf-8"))
    c = j.get(platform) or {}
    if not c.get("model"):
        raise ValueError(f"平台参数配置缺 {platform}.model")
    extra = c.get("extra") or {}
    bad = set(extra) - _ALLOWED_EXTRA
    if bad:
        raise ValueError(f"平台参数配置含不允许的字段：{sorted(bad)}")
    return {"model": c["model"], "extra": extra, "web_search": bool(c.get("web_search"))}


def build_request(platform: str, question: str, history: list | None = None) -> dict:
    c = params(platform)
    msgs = list(history or []) + [{"role": "user", "content": question}]
    body = dict({"model": c["model"], "messages": msgs, "stream": False}, **c["extra"])
    if c["web_search"]:
        body["web_search_options"] = {"enable": True}
    return body


def make_caller(platform: str):
    c = PLATFORMS[platform]

    def call(question: str, history: list | None = None, **kw):
        payload = build_request(platform, question, history)
        headers = secrets_env.auth_headers(platform)  # 只在内存
        kw.setdefault("timeout", c["timeout"])
        res = base.post_json(c["url"], payload, headers, **kw)
        del headers
        return payload, res
    return call


def norm_usage(u: dict) -> dict:
    u = u or {}
    inp = int(u.get("prompt_tokens") or 0)
    hit = int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    out = int(u.get("completion_tokens") or 0)
    reason = int((u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
    return {"hit": hit, "miss": inp - hit, "out": out, "reasoning": reason, "total": int(u.get("total_tokens") or inp + out)}


def parse(body: bytes) -> dict:
    j = json.loads(body.decode("utf-8"))
    if j.get("error"):
        e = j["error"] if isinstance(j["error"], dict) else {}
        return {"error": str(e.get("code") or e.get("type") or "error"), "text": "", "citations": [],
                "finish_reason": None, "model": j.get("model"), "usage": j.get("usage") or {},
                "n_search_calls": 0, "n_sources": 0}
    ch = (j.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    srcs = ((j.get("search_info") or {}).get("search_results") or [])
    cites, seen = [], set()
    for s in srcs:
        u = s.get("url")
        if u and u not in seen:
            seen.add(u)
            cites.append({"url": u, "title": s.get("name"), "kind": "搜索来源"})
    return {"error": None, "text": msg.get("content") or "", "citations": cites,
            "citation_source": "search_info.search_results" if cites else "无",
            "finish_reason": ch.get("finish_reason"), "model": j.get("model"), "usage": j.get("usage") or {},
            "n_search_calls": 1 if j.get("search_info") else 0, "n_sources": len(srcs)}
