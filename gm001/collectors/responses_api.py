"""OpenAI 兼容 Responses API 采集器：Kimi（Moonshot）与千问 API（百炼 dashscope），都用服务端 web_search 工具。

依据：
- 02 第 10 节平台参数表：Kimi 用 Responses API 的 web_search，来源用 include 取 web_search_call.action.sources；
  千问 dashscope 的引用字段「API 接通后据实际响应补记」。
- Kimi 官方 Responses API 文档（https://platform.kimi.com/docs/api/responses，2026-12-05 23:3x 已读）：
  POST https://api.moonshot.cn/v1/responses；tools=[{"type":"web_search"}]；include=["web_search_call.action.sources"]；
  K3 系列始终思考，max_output_tokens 默认 131072；output 顺序为 web_search_call（如有）、reasoning、message；
  status=incomplete 且 incomplete_details.reason=max_output_tokens 表示被截断；usage.input_tokens 含缓存命中，
  output_tokens 含推理 token；实际执行的搜索每次 0.03 元。
- 百炼联网搜索文档（https://help.aliyun.com/zh/model-studio/web-search，2026-12-05 23:3x 检索摘要）：
  OpenAI 兼容 Chat Completions 不返回搜索来源；Responses API 用 tools 里的 web_search，来源在 web_search_call 里返回；
  Qwen-Plus 系列支持 Responses 的 web_search。端点按主管 23:17：dashscope.aliyuncs.com/compatible-mode/v1。
解析只取 message 里的 output_text 正文，不取 reasoning（思维链）。
"""

import json

from .. import secrets_env
from . import base

# 端点固定在代码里；模型和请求参数（max_output_tokens、reasoning.effort 等）从配置文件读：
# GM001_PLATFORM_PARAMS 指定，缺省为仓库 config/platform-params.json（主管 23:35 F：参数写进配置，不写死）。
PLATFORMS = {
    "kimi": {"url": "https://api.moonshot.cn/v1/responses", "timeout": 600},
    "dashscope": {"url": "https://dashscope.aliyuncs.com/compatible-mode/v1/responses", "timeout": 300},
}
_ALLOWED_EXTRA = {"include", "max_output_tokens", "reasoning", "temperature", "top_p"}


def _params_file():
    import os
    from pathlib import Path
    from .. import config
    return Path(os.environ.get("GM001_PLATFORM_PARAMS") or (config.REPO_ROOT / "config" / "platform-params.json"))


def params(platform: str) -> dict:
    """读配置里该平台的 model 和 extra（只允许白名单内的请求字段）。"""
    p = _params_file()
    j = json.loads(p.read_text(encoding="utf-8"))
    c = j.get(platform) or {}
    if not c.get("model"):
        raise ValueError(f"平台参数配置缺 {platform}.model")
    extra = c.get("extra") or {}
    bad = set(extra) - _ALLOWED_EXTRA
    if bad:
        raise ValueError(f"平台参数配置含不允许的字段：{sorted(bad)}")
    return {"model": c["model"], "extra": extra, "file": str(p)}
BANNED_MODELS = {"qwen-flash", "qwen3.8-flash"}


def build_request(platform: str, question: str, history: list | None = None) -> dict:
    """history 非空时 input 用消息数组（user、assistant、…、本题 user）；Kimi 官方 Responses 文档支持（未实测多轮）。"""
    c = params(platform)
    if c["model"] in BANNED_MODELS:
        raise ValueError("禁用模型")
    return dict({"model": c["model"], "input": (list(history) + [{"role": "user", "content": question}]) if history else question, "tools": [{"type": "web_search"}], "stream": False},
                **c["extra"])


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
    inp = int(u.get("input_tokens") or 0)
    det = u.get("input_tokens_details") or {}
    hit = int(det.get("cached_tokens") or 0)
    write = int(det.get("cache_write_tokens") or 0)
    out = int(u.get("output_tokens") or 0)
    reason = int((u.get("output_tokens_details") or {}).get("reasoning_tokens") or 0)
    return {"hit": hit, "miss": inp - hit, "cache_write": write, "out": out, "reasoning": reason,
            "total": int(u.get("total_tokens") or inp + out)}


def parse(body: bytes) -> dict:
    j = json.loads(body.decode("utf-8"))
    if j.get("error"):
        e = j["error"] if isinstance(j["error"], dict) else {}
        return {"error": str(e.get("code") or e.get("type") or "error"), "text": "", "citations": [],
                "finish_reason": None, "model": j.get("model"), "usage": j.get("usage") or {},
                "n_search_calls": 0, "n_sources": 0}
    texts, ann, sources, n_search = [], [], [], 0
    for it in j.get("output") or []:
        t = it.get("type")
        if t == "web_search_call":
            n_search += 1
            for s in ((it.get("action") or {}).get("sources") or []):
                if s.get("url"):
                    sources.append({"url": s["url"], "title": s.get("title")})
        elif t == "message":
            for part in it.get("content") or []:
                if part.get("type") == "output_text":
                    texts.append(part.get("text") or "")
                    for a in part.get("annotations") or []:
                        url = a.get("url") or (a.get("url_citation") or {}).get("url")
                        if url:
                            ann.append({"url": url, "title": a.get("title") or (a.get("url_citation") or {}).get("title")})
        # reasoning：思维链，不取
    # 主管 23:35 B：两类分开保存——角标引用（message 里的 annotations）与搜索来源（web_search_call 命中的全部来源），各自按 URL 去重
    cites = []
    for kind, lst in (("角标引用", ann), ("搜索来源", sources)):
        seen = set()
        for c in lst:
            if c["url"] not in seen:
                seen.add(c["url"])
                cites.append(dict(c, kind=kind))
    status = j.get("status")
    finish = "stop" if status == "completed" else (
        "length" if (j.get("incomplete_details") or {}).get("reason") == "max_output_tokens" else status)
    return {"error": None, "text": "".join(texts), "citations": cites,
            "citation_source": "+".join(x for x, ok in (("annotations", ann), ("web_search_call.sources", sources)) if ok) or "无",
            "finish_reason": finish, "model": j.get("model"), "usage": j.get("usage") or {},
            "n_search_calls": n_search, "n_sources": len(sources)}
