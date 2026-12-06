"""SQLite 库结构与迁移（02 第 9.1 节）。迁移可重复执行：已执行的版本跳过。

表：prompt_set、prompt、run、task、answer、client、citation、evidence_file、
calibration_result、user、session、audit_log、outbox（outbox 本期不启用同步，只建表）。
迁移 2：run_type 加 trial、task 加「取消」（主管 23:35）。
含主管 2026-12-05 22:10 裁定 N-S1、N-S2、N-S3、N-L6 的表结构改动（迁移 1 尚未在任何正式库执行过，直接改在迁移 1 里）。
题库两张表在数据库层禁止 UPDATE／DELETE（02 第 4.1 节「导入后题面不可改」）。
"""

import sqlite3
from pathlib import Path

from . import SCHEMA_VERSION, config

STATUSES = ("成功", "失败·被拦", "失败·无回答", "失败·接口错", "解析失败", "待人工核", "待补")
FAIL_STATUSES = ("失败·被拦", "失败·无回答", "失败·接口错")

_M1 = """
CREATE TABLE IF NOT EXISTS prompt_set (
  id INTEGER PRIMARY KEY,
  version TEXT NOT NULL UNIQUE,
  sha256 TEXT NOT NULL,
  source_path TEXT NOT NULL,
  imported_at TEXT NOT NULL,
  imported_by TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prompt (
  id INTEGER PRIMARY KEY,
  prompt_set_id INTEGER NOT NULL REFERENCES prompt_set(id),
  qid TEXT NOT NULL,
  qtype TEXT NOT NULL CHECK (qtype IN ('名称直问','品类问','对比问','事实核验问','追问类','样本')),  -- 样本＝E-EN2 样本专用题库（N-S3）
  text TEXT NOT NULL,
  fact_ref TEXT,
  repeat_default INTEGER NOT NULL DEFAULT 3,
  channel TEXT,
  note TEXT,
  follow_up_of TEXT,
  UNIQUE (prompt_set_id, qid)
);
CREATE TRIGGER IF NOT EXISTS prompt_set_no_update BEFORE UPDATE ON prompt_set
  BEGIN SELECT RAISE(ABORT, 'prompt_set 只读：要改请发新版本'); END;
CREATE TRIGGER IF NOT EXISTS prompt_set_no_delete BEFORE DELETE ON prompt_set
  BEGIN SELECT RAISE(ABORT, 'prompt_set 只读：要改请发新版本'); END;
CREATE TRIGGER IF NOT EXISTS prompt_no_update BEFORE UPDATE ON prompt
  BEGIN SELECT RAISE(ABORT, 'prompt 只读：题面不可改，要改请发新版本'); END;
CREATE TRIGGER IF NOT EXISTS prompt_no_delete BEFORE DELETE ON prompt
  BEGIN SELECT RAISE(ABORT, 'prompt 只读：题面不可改，要改请发新版本'); END;

CREATE TABLE IF NOT EXISTS run (
  id INTEGER PRIMARY KEY,
  prompt_set_id INTEGER NOT NULL REFERENCES prompt_set(id),
  run_date TEXT NOT NULL,
  created_at TEXT NOT NULL,
  node_id TEXT NOT NULL,
  n_tasks INTEGER NOT NULL,
  run_type TEXT NOT NULL CHECK (run_type IN ('daily_api','weekly_manual')),
  UNIQUE (prompt_set_id, run_date, run_type)
);
CREATE TABLE IF NOT EXISTS task (
  id INTEGER PRIMARY KEY,
  run_id INTEGER NOT NULL REFERENCES run(id),
  platform TEXT NOT NULL,
  qid TEXT NOT NULL,
  repeat_seq INTEGER NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending','进行中','完成','失败')),  -- 02 定稿第 9.1 节
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  UNIQUE (run_id, platform, qid, repeat_seq)
);

CREATE TABLE IF NOT EXISTS answer (
  id INTEGER PRIMARY KEY,
  -- E-EN2 的 12 列（顺序与导出一致）
  record_no TEXT,
  asked_at TEXT,
  platform TEXT NOT NULL,
  channel TEXT,
  qid TEXT NOT NULL,
  question TEXT,
  repeat_seq INTEGER,
  answer_text TEXT,
  mention INTEGER CHECK (mention IN (0,1)),                    -- 1 是／0 否／NULL 失败或未判
  cited_own_domain INTEGER CHECK (cited_own_domain IN (0,1)),
  wrong INTEGER CHECK (wrong IN (0,1)),
  failed INTEGER NOT NULL DEFAULT 0 CHECK (failed IN (0,1)),
  -- 追加列
  record_uid TEXT NOT NULL UNIQUE,
  prompt_set_id INTEGER REFERENCES prompt_set(id),   -- N-S1
  prompt_set_version TEXT,                           -- N-S1
  run_id INTEGER REFERENCES run(id),                 -- N-S1
  task_id INTEGER REFERENCES task(id),               -- N-S1：同一 task 只存最终一条
  is_sample INTEGER NOT NULL DEFAULT 0 CHECK (is_sample IN (0,1)),  -- N-S3
  source_path TEXT,
  logged_in TEXT,
  account_history TEXT,
  city_egress TEXT,
  model TEXT,
  web_on TEXT,
  session_no TEXT,
  operator TEXT,
  account_label TEXT,
  citation_rank TEXT,
  mention_rank TEXT,
  status TEXT NOT NULL CHECK (status IN ('成功','失败·被拦','失败·无回答','失败·接口错','解析失败','待人工核','待补')),
  fail_reason TEXT,
  parser_version TEXT NOT NULL,
  evidence_id INTEGER,
  node_id TEXT NOT NULL,
  schema_version INTEGER NOT NULL,
  judge TEXT  -- JSON：自动判定明细（引用帖是／否／不确定、电话有无、其他号码有无、运营主体错写法、竞品名），P2 加
);
CREATE INDEX IF NOT EXISTS answer_stat_idx ON answer (platform, qid, source_path, status);
CREATE UNIQUE INDEX IF NOT EXISTS answer_task_once ON answer (task_id) WHERE task_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS client (  -- N-S2：本期不做接口，从 ~/gm001/config/clients.json 导入
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  aliases TEXT NOT NULL DEFAULT '[]',   -- JSON：[{"alias":"…","strength":"strong|weak"}]
  own_domains TEXT NOT NULL,            -- JSON：["example.com", …]，一级域名，至少 1 个
  prompt_set_id INTEGER REFERENCES prompt_set(id),
  rules TEXT NOT NULL DEFAULT '{}'      -- JSON：GEO 组客户配置里的判定规则（知乎帖、电话、运营主体错写法等），P2 加
);

CREATE TABLE IF NOT EXISTS citation (
  id INTEGER PRIMARY KEY,
  record_uid TEXT NOT NULL,
  seq INTEGER NOT NULL,
  url TEXT NOT NULL,
  domain1 TEXT NOT NULL,
  title TEXT,
  category TEXT,
  UNIQUE (record_uid, seq)
);
CREATE TABLE IF NOT EXISTS evidence_file (
  id INTEGER PRIMARY KEY,
  record_uid TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('response_json','screenshot')),
  path TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  bytes INTEGER NOT NULL,
  uploaded_by TEXT,
  uploaded_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS evidence_no_update BEFORE UPDATE ON evidence_file
  BEGIN SELECT RAISE(ABORT, 'evidence_file 只增不改'); END;
CREATE TABLE IF NOT EXISTS calibration_result (
  id INTEGER PRIMARY KEY,
  platform TEXT NOT NULL,
  week TEXT NOT NULL,
  rule TEXT NOT NULL,
  metric TEXT NOT NULL CHECK (metric IN ('m','c','d')),  -- N-L6
  g_app REAL,
  g_api REAL,
  tau REAL NOT NULL,
  status TEXT NOT NULL,
  n_questions INTEGER NOT NULL,
  computed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user (
  id INTEGER PRIMARY KEY,
  login TEXT NOT NULL UNIQUE,
  pwd_hash TEXT NOT NULL,
  salt TEXT NOT NULL,
  iters INTEGER NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('admin','member')),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS session (
  token_sha256 TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES user(id),
  expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  user TEXT NOT NULL,
  action TEXT NOT NULL,
  target TEXT,
  detail TEXT
);
CREATE TABLE IF NOT EXISTS outbox (
  record_uid TEXT PRIMARY KEY,
  batch_id TEXT,
  state TEXT NOT NULL CHECK (state IN ('待发','已确认')),
  tries INTEGER NOT NULL DEFAULT 0,
  next_try_at TEXT,
  confirmed_at TEXT
);
"""

# 迁移 2（主管 23:35 裁定 E）：
# - run_type 增加 trial（试跑）。试跑不占 daily_api 名额：唯一约束改为部分唯一索引，只约束非 trial 的批次；
#   同日可有多个 trial 批次。
# - task.state 增加「取消」，并加 cancel_reason（取消原因，必填由程序保证）。不物理删除任务。
# SQLite 改 CHECK 约束须重建表；重建期间关闭外键检查（见 migrate），完成后跑 foreign_key_check。
_M2 = """
CREATE TABLE run_new (
  id INTEGER PRIMARY KEY,
  prompt_set_id INTEGER NOT NULL REFERENCES prompt_set(id),
  run_date TEXT NOT NULL,
  created_at TEXT NOT NULL,
  node_id TEXT NOT NULL,
  n_tasks INTEGER NOT NULL,
  run_type TEXT NOT NULL CHECK (run_type IN ('daily_api','weekly_manual','trial'))
);
INSERT INTO run_new (id, prompt_set_id, run_date, created_at, node_id, n_tasks, run_type)
  SELECT id, prompt_set_id, run_date, created_at, node_id, n_tasks, run_type FROM run;
DROP TABLE run;
ALTER TABLE run_new RENAME TO run;
CREATE UNIQUE INDEX run_formal_once ON run (prompt_set_id, run_date, run_type) WHERE run_type <> 'trial';

CREATE TABLE task_new (
  id INTEGER PRIMARY KEY,
  run_id INTEGER NOT NULL REFERENCES run(id),
  platform TEXT NOT NULL,
  qid TEXT NOT NULL,
  repeat_seq INTEGER NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending','进行中','完成','失败','取消')),
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  cancel_reason TEXT,
  UNIQUE (run_id, platform, qid, repeat_seq),
  CHECK (state <> '取消' OR (cancel_reason IS NOT NULL AND cancel_reason <> ''))
);
INSERT INTO task_new (id, run_id, platform, qid, repeat_seq, state, attempts, last_error)
  SELECT id, run_id, platform, qid, repeat_seq, state, attempts, last_error FROM task;
DROP TABLE task;
ALTER TABLE task_new RENAME TO task;
"""

# 迁移 3（主管 23:35 B）：引用分两类。citation.kind：角标引用（正文里带的）／搜索来源（搜索命中的全部来源）。
# 老记录按 answer.judge.citation_source 回填（annotations→角标引用；web_search_call.sources→搜索来源；无 judge→角标引用）。
_M3 = """
ALTER TABLE citation ADD COLUMN kind TEXT CHECK (kind IN ('角标引用','搜索来源'));
UPDATE citation SET kind = CASE
  (SELECT json_extract(a.judge, '$.citation_source') FROM answer a WHERE a.record_uid = citation.record_uid)
  WHEN 'web_search_call.sources' THEN '搜索来源' ELSE '角标引用' END;
"""

# 迁移 4（复核 S-1）：task.started_at 记进入「进行中」的时间，供超时（stale）判定。
_M4 = """
ALTER TABLE task ADD COLUMN started_at TEXT;
"""

# 迁移 5（复核 S2-1）：task.followup_of 记「这条追问任务接的是哪个任务」（A12 → 同批次同平台同第几次的 A06 任务），
# 追问在同一会话里发：上文＝上一题的题面＋回答，由采集器运行时从库里取。题库是只读的，所以接哪一题写在计划配置里。
_M5 = """
ALTER TABLE task ADD COLUMN followup_of INTEGER REFERENCES task(id);
"""

MIGRATIONS = {1: _M1, 2: _M2, 3: _M3, 4: _M4, 5: _M5}
REBUILD = {2}   # 需要关闭外键检查的迁移（重建表）


def connect(path: Path | str | None = None, readonly: bool = False) -> sqlite3.Connection:
    """readonly=True（复核 L2-9，dry-run 用）：只读 URI 打开，库文件不存在就报错、不新建，不改 journal_mode，不写任何东西。"""
    p = Path(path) if path else config.db_path()
    if readonly:
        if not p.exists():
            raise FileNotFoundError(f"库文件不存在（只读模式不新建）：{p}")
        from urllib.parse import quote
        wal = Path(str(p) + "-wal")
        # 没有未合并的 -wal（没人在写）：immutable=1，SQLite 不碰 -wal／-shm，打开关闭都不留文件；
        # 有非空 -wal（别的进程正在写）：只能 mode=ro 才读得到最新内容，此时 -shm 本来就在。
        flag = "mode=ro" if (wal.exists() and wal.stat().st_size > 0) else "mode=ro&immutable=1"
        conn = sqlite3.connect(f"file:{quote(str(p))}?{flag}", uri=True)
        conn.row_factory = sqlite3.Row
        return conn
    if str(p) != ":memory:":
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(p) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def migrate(conn: sqlite3.Connection) -> list[int]:
    """执行未执行过的迁移，返回本次执行的版本号列表；重复执行返回空列表。"""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
    applied = []
    for v in sorted(MIGRATIONS):
        if v in done:
            continue
        if v in REBUILD:
            conn.commit()
            conn.execute("PRAGMA foreign_keys = OFF")   # 事务外才生效
            conn.execute("PRAGMA legacy_alter_table = OFF")
        try:
            conn.executescript("BEGIN;" + MIGRATIONS[v] +
                               f"INSERT INTO schema_migrations VALUES ({v}, '{config.now_iso()}');COMMIT;")
        except Exception:
            conn.rollback()
            raise
        finally:
            if v in REBUILD:
                conn.execute("PRAGMA foreign_keys = ON")
        bad = conn.execute("PRAGMA foreign_key_check").fetchall()
        if bad:
            raise RuntimeError(f"迁移 {v} 后外键检查不通过：{len(bad)} 处")
        applied.append(v)
    assert max(MIGRATIONS) == SCHEMA_VERSION
    return applied


def audit(conn: sqlite3.Connection, user: str, action: str, target: str = "", detail: str = "") -> None:
    conn.execute(
        "INSERT INTO audit_log (at, user, action, target, detail) VALUES (?,?,?,?,?)",
        (config.now_iso(), user, action, target, detail),
    )
