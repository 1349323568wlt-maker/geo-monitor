"""应用日志：写 var/logs/gm001.log，统一经 RedactingFilter 脱敏。不记录请求头。"""

import logging

from . import config
from .secrets_env import RedactingFilter

_bound = None  # 当前日志文件路径


def setup(level=logging.INFO) -> logging.Logger:
    global _bound
    log = logging.getLogger("gm001")
    target = config.home() / "logs" / "gm001.log"
    if _bound != target:
        for h in list(log.handlers):
            log.removeHandler(h)
            h.close()
        config.ensure_dirs()
        h = logging.FileHandler(target, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        h.addFilter(RedactingFilter())
        log.addHandler(h)
        log.setLevel(level)
        _bound = target
    return log
