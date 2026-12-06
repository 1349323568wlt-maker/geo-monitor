"""密钥适配层（02 第 5.3 节；组 README S-R3）。

- 代码只读 os.environ；环境文件由启动脚本 scripts/gm001.sh 加载进环境变量（本模块不读任何文件）。
- 密钥值不打印、不入库、不进日志和导出；请求头只在内存里组装，不落盘。
- 变量名用厂商标准名（02 定稿第 5.3 节，主管 22:19／22:20），表见 PLATFORM_KEY_ENV。
"""

import logging
import os

from . import platforms

# 平台代码 → 环境变量名（厂商标准名）
PLATFORM_KEY_ENV = {code: platforms.key_env(code) for code in platforms.keyed_platforms()}
# 其他运行用敏感变量（看板会话等，P1 未用到，预留名字）
OTHER_SECRET_ENV = ("GM001_SESSION_SECRET",)

MASK = "***"


class MissingKey(Exception):
    """缺环境变量。消息里只有变量名，没有值。"""


def key_env_name(platform: str) -> str:
    try:
        return PLATFORM_KEY_ENV[platforms.code_of(platform)]
    except KeyError:
        raise MissingKey(f"未知平台，或该平台没有 API 密钥（qianwen、yuanbao）：{platform}")


def get_key(platform: str) -> str:
    name = key_env_name(platform)
    val = os.environ.get(name, "")
    if not val.strip():
        raise MissingKey(f"环境变量 {name} 未配置（平台 {platform}）；不得把密钥写进文件凑运行")
    return val


def env_status() -> list[tuple[str, str, bool]]:
    """(平台, 变量名, 是否已设置)。不返回值。"""
    return [(platforms.display(p), n, bool(os.environ.get(n, "").strip())) for p, n in PLATFORM_KEY_ENV.items()]


def secret_values() -> list[str]:
    names = list(PLATFORM_KEY_ENV.values()) + list(OTHER_SECRET_ENV)
    vals = {os.environ.get(n, "") for n in names}
    return sorted((v for v in vals if len(v) >= 6), key=len, reverse=True)


def redact(text):
    if not isinstance(text, str):
        return text
    for v in secret_values():
        if v in text:
            text = text.replace(v, MASK)
    return text


def contains_secret(text) -> bool:
    if not isinstance(text, str):
        return False
    return any(v in text for v in secret_values())


def auth_headers(platform: str) -> dict:
    """组装请求头（只在内存里用）。调用方不得记录、存储或返回它。"""
    return {"Authorization": "Bearer " + get_key(platform)}


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        record.msg = redact(msg)
        record.args = ()
        return True
