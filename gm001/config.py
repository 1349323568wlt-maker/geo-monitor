"""路径与时区配置。只读 os.environ，不读任何文件里的密钥。"""

import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
REPO_ROOT = Path(__file__).resolve().parent.parent


def home() -> Path:
    """运行数据目录（库、日志、证据、导出），默认仓库下 var/（已 gitignore）。"""
    return Path(os.environ.get("GM001_HOME", str(REPO_ROOT / "var"))).resolve()


def db_path() -> Path:
    return Path(os.environ.get("GM001_DB", str(home() / "gm001.sqlite3"))).resolve()


def node_id() -> str:
    """Node id written into record_uid. Set GM001_NODE_ID in the environment; default is dev1."""
    return os.environ.get("GM001_NODE_ID", "dev1")


def city_egress() -> str:
    """Required record field「城市与出口」(city and egress). Set by the deployment environment; empty → the record is marked incomplete."""
    return os.environ.get("GM001_CITY_EGRESS", "")


def db_label() -> str:
    """Label shown in report headers. Set GM001_DB_LABEL in the environment; default is「开发库」."""
    return os.environ.get("GM001_DB_LABEL", "开发库")


def prompt_dirs() -> list[Path]:
    """题库导入白名单目录（02 第 8.1 节第 1 项：path 限白名单目录）。冒号分隔。"""
    raw = os.environ.get("GM001_PROMPT_DIRS", str(home() / "inputs"))
    return [Path(p).resolve() for p in raw.split(":") if p.strip()]


def now_iso() -> str:
    """ISO 8601，带 +08:00（02 第 9 节）。"""
    return datetime.now(TZ).isoformat(timespec="seconds")


def ensure_dirs() -> None:
    for sub in ("", "logs", "evidence", "exports", "inputs"):
        (home() / sub).mkdir(parents=True, exist_ok=True)
