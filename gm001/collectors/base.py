"""采集器共用：一次 HTTP 调用、按设计重试、原文落盘。

- 只用 urllib；不跟随重定向（防止 Authorization 头被带到别的地址）。
- 重试（02 第 5.1 节第 2 步）：最多重试 2 次，间隔 30 秒、120 秒（设计默认值）；带 Retry-After 的按它等。
  只对 429、5xx、网络错误／超时重试；401、402、400 等不重试（重试也不会好，白耗额度）。
- 请求头不落盘、不进日志；失败时保存错误体到 evidence 的 .error.json，保存前去掉密钥真值和 sk-/Bearer 形态（主管 00:19）。
"""

import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.request

RETRY_WAITS = (30, 120)
RETRY_AFTER_MAX = 300   # Retry-After 最多等 300 秒（复核 L-5）
RETRY_STATUS = {429, 500, 502, 503, 504}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


class CallResult:
    def __init__(self):
        self.ok = False
        self.http_status = None
        self.body = None          # 成功时的响应原文（bytes，不改）
        self.error_kind = None    # 失败类型（中文）
        self.attempts = 0
        self.elapsed_ms = 0
        self.attempt_log = []     # 每次尝试的 (HTTP 状态或错误类型, 耗时 ms)，只写应用日志
        self.error_code = None    # 错误体里的错误码（只留形如 Arrearage、invalid_request_error 的短码）
        self.error_body = None    # 脱敏后的错误体（bytes），供落盘 .error.json


_CODE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.]{1,47}$")



_SK_RE = re.compile(r"(sk-|Bearer\s+)[A-Za-z0-9._\-]{6,}", re.I)
ERROR_BODY_MAX = 16384


def redact_error_body(raw) -> bytes:
    """去掉密钥真值和形似 key 的片段后，返回可落盘的错误体。无法消毒时只保留错误码。"""
    if raw is None:
        return b""
    if isinstance(raw, bytes):
        text = raw[:ERROR_BODY_MAX].decode("utf-8", "replace")
    else:
        text = str(raw)[:ERROR_BODY_MAX]
    from .. import secrets_env
    text = secrets_env.redact(text)
    text = _SK_RE.sub(lambda m: m.group(1) + "***", text)
    if secrets_env.contains_secret(text):
        text = secrets_env.redact(text)
    if secrets_env.contains_secret(text):
        code = error_code_of(raw if isinstance(raw, (bytes, bytearray)) else text.encode())
        text = json.dumps({"redacted": True, "note": "错误体脱敏后仍含密钥形态，已丢弃正文",
                           "error_code": code}, ensure_ascii=False)
    return text.encode("utf-8")


def _keep_error(res, raw):
    if not raw:
        return
    res.error_code = error_code_of(raw)
    res.error_body = redact_error_body(raw)


def error_code_of(raw) -> str | None:
    """从错误体里只取错误码字段（error.code / code / error.type），不留 message 原文。
    码必须是字母开头、只含字母数字下划线点、不超过 48 位，且不以 sk 开头，否则丢弃。"""
    try:
        d = json.loads(raw)
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    err = d.get("error") if isinstance(d.get("error"), dict) else {}
    for v in (err.get("code"), d.get("code"), err.get("type")):
        if isinstance(v, str) and _CODE_RE.match(v) and not v.lower().startswith("sk"):
            return v
    return None


def _kind(status):
    return {400: "请求错误", 401: "鉴权失败", 402: "余额不足", 403: "无权限", 404: "接口不存在",
            422: "参数错误", 429: "限流"}.get(status, "服务端错误" if status and status >= 500 else f"HTTP{status}")


def _net_kind(exc):
    r = getattr(exc, "reason", exc)
    if isinstance(r, socket.gaierror):
        return "DNS"
    if isinstance(r, (socket.timeout, TimeoutError)):
        return "超时"
    if isinstance(r, ssl.SSLError):
        return "TLS"
    return "网络错误"


def post_json(url: str, payload: dict, headers: dict, timeout: float = 180, sleep=time.sleep,
              opener=None, waits=RETRY_WAITS) -> CallResult:
    """POST 一次（失败按设计最多再试 len(waits) 次）。headers 只在内存里用。"""
    opener = opener or OPENER
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    res = CallResult()
    t_all = time.monotonic()
    for attempt in range(len(waits) + 1):
        res.attempts = attempt + 1
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers=dict(headers, **{"Content-Type": "application/json"}))
        t0 = time.monotonic()
        retry_after = None
        try:
            with opener.open(req, timeout=timeout) as resp:
                body = resp.read()
                res.http_status = resp.status
                res.attempt_log.append((resp.status, int((time.monotonic() - t0) * 1000)))
                if 200 <= resp.status < 300:
                    res.ok, res.body, res.error_kind = True, body, None
                    break
                res.error_kind = _kind(resp.status)
                _keep_error(res, body)
                retryable = resp.status in RETRY_STATUS
        except urllib.error.HTTPError as e:
            res.http_status = e.code
            res.error_kind = _kind(e.code)
            res.attempt_log.append((e.code, int((time.monotonic() - t0) * 1000)))
            ra = e.headers.get("Retry-After") if e.headers else None
            if ra and ra.strip().isdigit():
                retry_after = min(int(ra.strip()), RETRY_AFTER_MAX)   # 复核 L-5：设上限
            elif ra:
                try:   # HTTP 日期格式
                    from email.utils import parsedate_to_datetime
                    from datetime import datetime, timezone
                    sec = (parsedate_to_datetime(ra) - datetime.now(timezone.utc)).total_seconds()
                    retry_after = max(0, min(int(sec), RETRY_AFTER_MAX))
                except (TypeError, ValueError):
                    retry_after = None
            try:
                _keep_error(res, e.read()[:ERROR_BODY_MAX])
            except Exception:
                pass
            retryable = e.code in RETRY_STATUS
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, ssl.SSLError) as e:
            res.http_status = None
            res.error_kind = _net_kind(e)
            res.attempt_log.append((res.error_kind, int((time.monotonic() - t0) * 1000)))
            retryable = True
        if not retryable or attempt >= len(waits):
            break
        sleep(retry_after if retry_after is not None else waits[attempt])
    res.elapsed_ms = int((time.monotonic() - t_all) * 1000)
    return res
