"""记录写入（02 第 4.2、7.1、8.1 第 4 项、9.1 节）。

- 必填八项：source_path、logged_in、account_history、city_egress、model、web_on、asked_at、repeat_seq。
  API 采集通道缺任一项 → 存为「待补」并返回告警；人工表单缺项 → 不保存，报 E_MISSING_REQUIRED。
- 失败（失败·被拦／失败·无回答／失败·接口错）必须带原因，单独存；提及、引用、说错三格为空（NULL），failed=1，不记 0。
- 只有「成功」进统计（分母 N）；失败、待补、待人工核、解析失败都不进。
- 主管 2026-12-05 22:10 裁定：
  N-S1 record_uid = sha256(source_path|platform|prompt_set_version|qid|repeat_seq|call_date|node_id|session_no)，
       session_no 只有 App 人工记录填，其他为空串；answer 带 prompt_set_id、prompt_set_version、run_id、task_id；
       同一 task 只存最终一条记录，task.attempts 记尝试次数，失败原因取最后一次。
  N-S3 E-EN2 样本走单独通道（via="sample"）：is_sample=1，缺的必填项填「样本未记录」，不走「待补」规则；
       平台允许「千问」（qianwen）。
"""

import hashlib
from datetime import datetime

from . import SCHEMA_VERSION, config, platforms, secrets_env
from .db import FAIL_STATUSES, STATUSES
from .errors import err

REQUIRED8 = ("source_path", "logged_in", "account_history", "city_egress", "model", "web_on", "asked_at", "repeat_seq")
REQUIRED8_CN = {
    "source_path": "来源路径", "logged_in": "是否登录", "account_history": "账号是否有历史",
    "city_egress": "城市与出口", "model": "模型", "web_on": "是否联网", "asked_at": "日期", "repeat_seq": "重复序号",
}
ENUMS = {
    "source_path": ("api", "web", "app"),
    "logged_in": ("是", "否", "不适用"),
    "account_history": ("有", "无", "不适用"),
    "web_on": ("开", "关", "界面没有该开关"),
}
# 提到／引用／说错：库里存 1／0；失败记录存空（NULL，不记 0）；failed 存 0／1（02 第 4.3 节 E-EN2 映射）
FLAGS = ("mention", "cited_own_domain", "wrong")
_FLAG_IN = {"是": 1, "否": 0, 1: 1, 0: 0, True: 1, False: 0, "1": 1, "0": 0}
SAMPLE_FILL = "样本未记录"
COLUMNS = (
    "record_no", "asked_at", "platform", "channel", "qid", "question", "repeat_seq", "answer_text",
    "mention", "cited_own_domain", "wrong", "failed",
    "record_uid", "prompt_set_id", "prompt_set_version", "run_id", "task_id", "is_sample", "source_path", "logged_in", "account_history", "city_egress", "model",
    "web_on", "session_no", "operator", "account_label", "citation_rank", "mention_rank", "status", "fail_reason",
    "parser_version", "evidence_id", "node_id", "schema_version", "judge",
)


def stat_eligible(status: str, is_sample: int = 0, sample_channel: bool = False) -> bool:
    """只有「成功」进统计；样本记录只在样本通道里进统计（N-S3）。"""
    return status == "成功" and bool(is_sample) == bool(sample_channel)


def _blank(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def record_uid(source_path, platform, ps_version, qid, repeat_seq, call_date, node_id, session_no="") -> str:
    """N-S1：sha256(source_path|platform|prompt_set_version|qid|repeat_seq|call_date|node_id|session_no)，
    分隔符为半角 |，UTF-8，小写十六进制。session_no 只有 App 人工记录填，其他传空串。"""
    parts = (source_path, platform, ps_version, qid, repeat_seq, call_date, node_id, session_no)
    s = "|".join("" if x is None else str(x) for x in parts)
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def uid_session(source_path, session_no) -> str:
    """参与 N-S1 公式的 session_no：只有 App 人工记录和试跑批次（trial-run<批次号>）填，其他为空串。"""
    s_no = session_no or ""
    return s_no if (source_path == "app" or s_no.startswith("trial-run")) else ""


def planned_uid(run, task, ps_version: str, call_date: str, node_id: str | None = None) -> str:
    """采集器调用前预算：这个 task 将要写入的记录的 record_uid（与 submit_record 同一公式、同一取值）。
    API 记录：source_path=api；试跑批次 session_no=trial-run<run_id>，其他为空串。"""
    sess = f"trial-run{run['id']}" if run["run_type"] == "trial" else ""
    return record_uid("api", platforms.code_of(task["platform"]), ps_version or "", task["qid"],
                      task["repeat_seq"] or "", call_date, node_id or config.node_id(), uid_session("api", sess))


def uid_conflict(conn, uid: str, task_id: int):
    """库里已有同 record_uid 但属于另一个 task 的记录 → 返回该记录（id、task_id、run_id、status）；没有返回 None。"""
    return conn.execute("SELECT id, task_id, run_id, status FROM answer WHERE record_uid = ? "
                        "AND (task_id IS NULL OR task_id <> ?)", (uid, task_id)).fetchone()


def _check_asked_at(v: str) -> str:
    try:
        dt = datetime.fromisoformat(v)
    except ValueError:
        raise err("E_BAD_ENUM", 422, "asked_at 不是 ISO 8601", v)
    if dt.tzinfo is None:
        raise err("E_BAD_ENUM", 422, "asked_at 须带时区（+08:00）", v)
    return dt.astimezone(config.TZ).isoformat(timespec="seconds")


def submit_record(conn, rec: dict, via: str = "api") -> dict:
    """写入一条记录。via = 'api'（采集通道）或 'manual'（人工表单）。返回 record_uid、status、warnings。"""
    if via not in ("api", "manual", "sample"):
        raise ValueError(via)
    r = {k: rec.get(k) for k in COLUMNS}
    r["is_sample"] = 1 if via == "sample" else 0
    warnings = []
    if not _blank(r["platform"]):
        try:
            r["platform"] = platforms.code_of(r["platform"])
        except KeyError:
            raise err("E_BAD_ENUM", 422, "平台不在清单内", r["platform"])

    if via == "api" and not _blank(r["platform"]) and platforms.key_env(r["platform"]) is None:
        raise err("E_BAD_ENUM", 422, f"平台 {r['platform']} 没有 API，不能走 API 通道")
    for k in ("platform", "qid"):
        if _blank(r[k]):
            raise err("E_MISSING_REQUIRED", 400, f"缺 {k}，无法定位记录")
    for k, allowed in ENUMS.items():
        if not _blank(r[k]) and r[k] not in allowed:
            raise err("E_BAD_ENUM", 422, f"{k} 取值不合法", {"value": r[k], "allowed": allowed})
    for k in FLAGS:
        v = r[k]
        if v is None or (isinstance(v, str) and v.strip() in ("", "失败")):
            r[k] = None
        elif v in _FLAG_IN:
            r[k] = _FLAG_IN[v]
        else:
            raise err("E_BAD_ENUM", 422, f"{k} 取值不合法（是／否／1／0）", v)
    if r["status"] is not None and r["status"] not in STATUSES:
        raise err("E_BAD_ENUM", 422, "status 取值不合法", r["status"])
    # Gemini 联网字段一律拒收（02 第 3.1 节、8.1 第 4 项）
    if r["platform"] == "gemini" and (r["web_on"] == "开" or rec.get("grounding") or rec.get("groundingMetadata")):
        raise err("E_GROUNDING_FORBIDDEN", 403, "Google/Gemini 联网结果一律拒收（条款限制，Q8 未批）")
    if not _blank(r["asked_at"]):
        r["asked_at"] = _check_asked_at(r["asked_at"])
    if not _blank(r["repeat_seq"]):
        try:
            r["repeat_seq"] = int(r["repeat_seq"])
            assert r["repeat_seq"] >= 1
        except (ValueError, AssertionError):
            raise err("E_BAD_ENUM", 422, "repeat_seq 须为 ≥1 的整数", rec.get("repeat_seq"))
    # 密钥值不得入库
    for k, v in r.items():
        if secrets_env.contains_secret(v):
            raise err("E_FORBIDDEN_CONTENT", 422, f"字段 {k} 含密钥值，拒收（值已隐去）")

    if via in ("api", "manual") and r["task_id"] is None:
        raise err("E_MISSING_REQUIRED", 400, "记录必须带 task_id（02 第 9.1 节：只有 is_sample=1 的样本记录允许为空）")
    if via == "sample":
        r["run_id"] = r["task_id"] = None
        r["session_no"] = ""
    task = _link_task(conn, r)
    _link_prompt_set(conn, r)
    if r["prompt_set_id"] is None:
        raise err("E_NO_PROMPT_SET", 404, "记录找不到对应的题库（prompt_set_id／prompt_set_version）")
    missing = [k for k in REQUIRED8 if _blank(r[k])]
    status = r["status"] or "成功"
    if missing and via == "sample":
        if "repeat_seq" in missing or "asked_at" in missing:
            raise err("E_MISSING_REQUIRED", 400, "样本记录缺日期或第几次，无法定位", missing)
        for k in missing:
            r[k] = SAMPLE_FILL
        missing = []
    if missing:
        names = "、".join(REQUIRED8_CN[k] for k in missing)
        if via == "manual":
            raise err("E_MISSING_REQUIRED", 400, f"缺必填：{names}，不保存", missing)
        warnings.append(f"缺必填：{names}，记为待补，不进统计")
        r["fail_reason"] = "；".join(x for x in (r["fail_reason"], f"待补：缺{names}") if x)
        status = "待补"
    if status in FAIL_STATUSES:
        if _blank(r["fail_reason"]):
            raise err("E_MISSING_REQUIRED", 400, "失败记录必须带原因")
    if status in FAIL_STATUSES or (status == "待补" and r["status"] in FAIL_STATUSES):
        r["mention"] = r["cited_own_domain"] = r["wrong"] = None   # 失败：三格为空，不记 0
        r["failed"] = 1
        if _blank(r["answer_text"]):
            r["answer_text"] = r["fail_reason"]
    else:
        r["failed"] = 0
    r["status"] = status

    r["node_id"] = r["node_id"] or config.node_id()
    r["schema_version"] = SCHEMA_VERSION
    r["parser_version"] = r["parser_version"] or "p1-0"
    call_date = (r["asked_at"] or config.now_iso())[:10]
    # 试跑（run_type=trial）的 API 记录 session_no 写「trial-run<批次号>」，参与 N-S1 公式，
    # 使同日同题的试跑与正式批次、以及多次试跑之间 record_uid 不相撞（主管 23:35：试跑不占 daily_api 名额）。
    sess = uid_session(r["source_path"], r["session_no"])
    uid = record_uid(r["source_path"] or "", r["platform"], r["prompt_set_version"] or "", r["qid"],
                     r["repeat_seq"] or "", call_date, r["node_id"], sess)
    if r["record_uid"] and r["record_uid"] != uid:
        raise err("E_BAD_ENUM", 422, "record_uid 与按设计公式重算的不一致")
    r["record_uid"] = uid

    old = conn.execute("SELECT status, task_id FROM answer WHERE record_uid = ?", (uid,)).fetchone()
    if old is not None and r["task_id"] is not None and old["task_id"] is not None and old["task_id"] != r["task_id"]:
        raise err("E_DUP_RECORD", 409, "record_uid 与另一任务的记录相撞（同日同题同次），不写入", uid)
    if old is None and r["task_id"] is not None:
        old = conn.execute("SELECT status, record_uid FROM answer WHERE task_id = ?", (r["task_id"],)).fetchone()
        if old:
            uid = old["record_uid"]
    if old:
        return {"record_uid": uid, "status": old["status"], "warnings": ["E_DUP_RECORD：已存在，幂等返回"], "duplicate": True}
    cols = ",".join(COLUMNS)
    with conn:
        conn.execute(f"INSERT INTO answer ({cols}) VALUES ({','.join('?' * len(COLUMNS))})", [r[c] for c in COLUMNS])
        if task is not None:
            # N-S1：task.attempts 记尝试次数，失败原因取最后一次
            attempts = int(rec.get("attempts") or 1)
            conn.execute(
                "UPDATE task SET attempts = ?, state = ?, last_error = ? WHERE id = ?",
                (attempts, "失败" if status in FAIL_STATUSES else "完成",
                 r["fail_reason"] if status in FAIL_STATUSES else None, task["id"]),
            )
    return {"record_uid": uid, "status": status, "warnings": warnings, "duplicate": False}


def _link_prompt_set(conn, r) -> None:
    """按 prompt_set_id 或 prompt_set_version 互相补齐；两者都给时必须一致。"""
    if r["prompt_set_id"] is not None:
        row = conn.execute("SELECT version FROM prompt_set WHERE id = ?", (r["prompt_set_id"],)).fetchone()
        if row is None:
            raise err("E_NO_PROMPT_SET", 404, "prompt_set_id 不存在", r["prompt_set_id"])
        if r["prompt_set_version"] and r["prompt_set_version"] != row["version"]:
            raise err("E_BAD_ENUM", 422, "prompt_set_id 与 prompt_set_version 不一致")
        r["prompt_set_version"] = row["version"]
    elif r["prompt_set_version"]:
        row = conn.execute("SELECT id FROM prompt_set WHERE version = ?", (r["prompt_set_version"],)).fetchone()
        if row:
            r["prompt_set_id"] = row["id"]


def _link_task(conn, r):
    if r["task_id"] is None:
        return None
    t = conn.execute("SELECT t.*, run.prompt_set_id FROM task t JOIN run ON run.id = t.run_id WHERE t.id = ?",
                     (r["task_id"],)).fetchone()
    if t is None:
        raise err("E_NO_TASK", 404, "task_id 不存在", r["task_id"])
    if r["run_id"] is not None and r["run_id"] != t["run_id"]:
        raise err("E_BAD_ENUM", 422, "run_id 与 task 不一致")
    r["run_id"] = t["run_id"]
    if r["prompt_set_id"] is None:
        r["prompt_set_id"] = t["prompt_set_id"]
    elif r["prompt_set_id"] != t["prompt_set_id"]:
        raise err("E_BAD_ENUM", 422, "prompt_set_id 与 task 所属 run 不一致")
    for k_rec, k_task in (("qid", "qid"), ("repeat_seq", "repeat_seq")):
        if not _blank(r[k_rec]) and str(r[k_rec]) != str(t[k_task]):
            raise err("E_BAD_ENUM", 422, f"{k_rec} 与 task 不一致")
    if platforms.code_of(t["platform"]) != r["platform"]:
        raise err("E_BAD_ENUM", 422, "platform 与 task 不一致")
    return t
