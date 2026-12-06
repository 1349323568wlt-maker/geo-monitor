"""任务展开（02 第 8.1 节第 2 项 expand_run；第 9.1 节 run／task）。

daily_api：同日同题库只展开一次（重复调用返回已有 run_id，E_RUN_EXISTS 语义）。
trial（主管 23:35）：试跑，每次调用都新建一个批次，不占 daily_api 名额，汇总和统计按 run_id 分开。
试跑限量（主管 23:08：第一次真实试跑只用 3 道题、每题 1 次）用 qids／repeats 参数；
默认按题库全部题目 × 每题 repeat_default 次展开。
"""

from . import config, db, platforms, records
from .errors import err


def expand_run(conn, prompt_set_id: int, run_date: str, platform_codes: list[str],
               run_type: str = "daily_api", qids: list[str] | None = None, repeats: int | None = None,
               by: str = "cli") -> dict:
    if run_type not in ("daily_api", "trial"):
        raise err("E_BAD_ENUM", 422, "本期只做 daily_api 和 trial 的展开；weekly_manual 属 P3")
    ps = conn.execute("SELECT id, version FROM prompt_set WHERE id = ?", (prompt_set_id,)).fetchone()
    if ps is None:
        raise err("E_NO_PROMPT_SET", 404, "题库不存在", prompt_set_id)
    codes = []
    for p in platform_codes:
        try:
            c = platforms.code_of(p)
        except KeyError:
            raise err("E_PLATFORM_DISABLED", 423, f"未知平台：{p}")
        if platforms.key_env(c) is None:
            raise err("E_PLATFORM_DISABLED", 423, f"{c} 没有 API，不能展开 daily_api 任务")
        codes.append(c)
    old = None if run_type == "trial" else conn.execute(
        "SELECT id, n_tasks FROM run WHERE prompt_set_id = ? AND run_date = ? AND run_type = ?",
        (prompt_set_id, run_date, run_type)).fetchone()
    if old:
        return {"run_id": old["id"], "n_tasks": old["n_tasks"], "existed": True, "code": "E_RUN_EXISTS"}
    rows = conn.execute("SELECT qid, repeat_default FROM prompt WHERE prompt_set_id = ? ORDER BY qid",
                        (prompt_set_id,)).fetchall()
    if qids:
        want = set(qids)
        missing = want - {r["qid"] for r in rows}
        if missing:
            raise err("E_NO_PROMPT_SET", 404, f"题库里没有这些题号：{sorted(missing)}")
        rows = [r for r in rows if r["qid"] in want]
    tasks = []
    for c in codes:
        for r in rows:
            n = repeats if repeats else r["repeat_default"]
            for seq in range(1, n + 1):
                tasks.append((c, r["qid"], seq))
    with conn:
        cur = conn.execute(
            "INSERT INTO run (prompt_set_id, run_date, created_at, node_id, n_tasks, run_type) VALUES (?,?,?,?,?,?)",
            (prompt_set_id, run_date, config.now_iso(), config.node_id(), len(tasks), run_type),
        )
        run_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO task (run_id, platform, qid, repeat_seq, state, attempts) VALUES (?,?,?,?, 'pending', 0)",
            [(run_id, c, q, s) for c, q, s in tasks],
        )
        db.audit(conn, by, "改配置", f"run {run_id}",
                 f"展开 {run_type} {run_date} {ps['version']} 平台{codes} 题{len(rows)} 共{len(tasks)}个任务"
                 + ("（试跑限量）" if qids or repeats else ""))
    return {"run_id": run_id, "n_tasks": len(tasks), "existed": False}


def cancel_tasks(conn, run_id: int, platform: str, reason: str, qids: list[str] | None = None, by: str = "cli") -> dict:
    """把 pending 任务改为「取消」并写原因（主管 23:35：不物理删除）。只动 pending，已跑过的不动。"""
    if not reason or not reason.strip():
        raise err("E_MISSING_REQUIRED", 400, "取消必须写原因")
    q = "SELECT id, qid, repeat_seq FROM task WHERE run_id = ? AND platform = ? AND state = 'pending'"
    rows = [r for r in conn.execute(q, (run_id, platforms.code_of(platform))).fetchall()
            if not qids or r["qid"] in qids]
    with conn:
        for r in rows:
            conn.execute("UPDATE task SET state = '取消', cancel_reason = ? WHERE id = ? AND state = 'pending'",
                         (reason, r["id"]))
        db.audit(conn, by, "改配置", f"run {run_id}",
                 f"取消 {platform} pending 任务 {len(rows)} 个（{','.join(r['qid'] + '#' + str(r['repeat_seq']) for r in rows)}）：{reason}")
    return {"cancelled": [dict(r) for r in rows], "reason": reason}


def set_run_type(conn, run_id: int, run_type: str, reason: str, by: str = "cli") -> dict:
    """把已展开的批次改标 run_type（主管 23:35：把 12-05 那次试跑重新标成 trial）。只允许改成 trial。"""
    if run_type != "trial":
        raise err("E_BAD_ENUM", 422, "只允许把批次改标为 trial")
    old = conn.execute("SELECT run_type FROM run WHERE id = ?", (run_id,)).fetchone()
    if old is None:
        raise err("E_NO_TASK", 404, "run 不存在", run_id)
    with conn:
        conn.execute("UPDATE run SET run_type = ? WHERE id = ?", (run_type, run_id))
        db.audit(conn, by, "改配置", f"run {run_id}", f"run_type {old['run_type']} → {run_type}：{reason}")
    # S2-2：改标 trial 的同时给这批已有 API 记录补 session_no=trial-run<id> 并重算 record_uid，
    # 否则它们留着空 session，同日同题会和正式批次的记录撞号。
    fix = fix_trial_sessions(conn, apply=True, run_ids=[run_id], by=by)
    return {"run_id": run_id, "from": old["run_type"], "to": run_type, "uid_fixed": fix["n_changed"]}


_EVIDENCE_TRIGGER = ("CREATE TRIGGER evidence_no_update BEFORE UPDATE ON evidence_file "
                     "BEGIN SELECT RAISE(ABORT, 'evidence_file 只增不改'); END")


def fix_trial_sessions(conn, apply: bool = False, run_ids: list[int] | None = None, by: str = "cli") -> dict:
    """S2-2(a)：把 trial 批次里 session_no 为空的 API 记录改成 trial-run<run_id>，并按 N-S1 公式重算 record_uid，
    同步 citation、evidence_file、outbox 里的 record_uid。幂等：已经是 trial-run<id> 的不动，重复执行改 0 条。
    apply=False 只统计不写。evidence_file 有「只增不改」触发器：在同一事务里临时撤掉再原样建回，
    只改 record_uid 一列，事务内核对其余列不变。任何一条新 record_uid 与库里已有的撞号 → 整体不改。"""
    q = ("SELECT a.id, a.record_uid, a.run_id, a.platform, a.prompt_set_version, a.qid, a.repeat_seq, a.asked_at, "
         "a.node_id, a.source_path, COALESCE(a.session_no,'') AS session_no FROM answer a JOIN run r ON r.id = a.run_id "
         "WHERE r.run_type = 'trial' AND a.is_sample = 0 AND a.source_path = 'api' AND COALESCE(a.session_no,'') = ''")
    args = ()
    if run_ids:
        q += " AND a.run_id IN (%s)" % ",".join("?" * len(run_ids))
        args = tuple(run_ids)
    rows = conn.execute(q + " ORDER BY a.id", args).fetchall()
    plan, bad = [], []
    for a in rows:
        day = (a["asked_at"] or "")[:10]
        old_f = records.record_uid("api", a["platform"], a["prompt_set_version"] or "", a["qid"], a["repeat_seq"] or "",
                                   day, a["node_id"], "")
        if old_f != a["record_uid"]:
            bad.append({"answer_id": a["id"], "why": "旧 record_uid 与公式（空 session）不符，未改"})
            continue
        sess = f"trial-run{a['run_id']}"
        new = records.record_uid("api", a["platform"], a["prompt_set_version"] or "", a["qid"], a["repeat_seq"] or "",
                                 day, a["node_id"], sess)
        plan.append((a["id"], a["run_id"], a["record_uid"], new, sess))
    news = [p[3] for p in plan]
    if len(set(news)) != len(news):
        raise err("E_DUP_RECORD", 409, "重算后的 record_uid 彼此相撞，整体不改")
    for aid, rid, old_u, new_u, sess in plan:
        hit = conn.execute("SELECT id FROM answer WHERE record_uid = ?", (new_u,)).fetchone()
        if hit is not None:
            raise err("E_DUP_RECORD", 409, f"answer {aid} 重算后的 record_uid 与 answer {hit['id']} 相撞，整体不改")
    by_run = {}
    for _a, rid, *_ in plan:
        by_run[rid] = by_run.get(rid, 0) + 1
    res = {"n_changed": len(plan) if apply else 0, "n_to_change": len(plan), "by_run": by_run, "skipped_mismatch": bad,
           "applied": bool(apply)}
    if not apply or not plan:
        return res
    ev_before = conn.execute("SELECT COUNT(*) FROM evidence_file").fetchone()[0]
    cit_before = conn.execute("SELECT COUNT(*) FROM citation").fetchone()[0]
    conn.commit()
    try:
        conn.execute("BEGIN")
        conn.execute("DROP TRIGGER IF EXISTS evidence_no_update")
        for aid, rid, old_u, new_u, sess in plan:
            conn.execute("UPDATE answer SET session_no = ?, record_uid = ? WHERE id = ?", (sess, new_u, aid))
            conn.execute("UPDATE citation SET record_uid = ? WHERE record_uid = ?", (new_u, old_u))
            conn.execute("UPDATE evidence_file SET record_uid = ? WHERE record_uid = ?", (new_u, old_u))
            conn.execute("UPDATE outbox SET record_uid = ? WHERE record_uid = ?", (new_u, old_u))
        conn.execute(_EVIDENCE_TRIGGER)
        if conn.execute("SELECT COUNT(*) FROM evidence_file").fetchone()[0] != ev_before or \
                conn.execute("SELECT COUNT(*) FROM citation").fetchone()[0] != cit_before:
            raise RuntimeError("改 record_uid 后 evidence_file／citation 条数变了，回滚")
        orphan = conn.execute("SELECT COUNT(*) FROM citation c WHERE NOT EXISTS (SELECT 1 FROM answer a WHERE a.record_uid = c.record_uid)").fetchone()[0]
        if orphan:
            raise RuntimeError(f"改 record_uid 后有 {orphan} 条 citation 找不到记录，回滚")
        db.audit(conn, by, "改配置", "answer.record_uid",
                 f"S2-2：{len(plan)} 条 trial API 记录补 session_no=trial-run<批次号> 并重算 record_uid（按批次 {by_run}）")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        # 触发器是事务的一部分，回滚会一起恢复；再确认一次
        n = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name='evidence_no_update'").fetchone()[0]
        if n == 0:
            conn.execute(_EVIDENCE_TRIGGER)
            conn.commit()
        raise
    return res


def ensure_daily(conn, prompt_set_id: int, run_date: str, repeats_by_platform: dict, by: str = "daily") -> dict:
    """每日自动采集用：当日 daily_api 批次没有就按计划展开（各平台各自的重复系数）；
    已有（例如当天已手动跑过一部分平台）就只给批次里还没有的平台补任务，已有平台不动。返回 run_id 和新增任务数。"""
    old = conn.execute("SELECT id FROM run WHERE prompt_set_id = ? AND run_date = ? AND run_type = 'daily_api'",
                       (prompt_set_id, run_date)).fetchone()
    rows = conn.execute("SELECT qid FROM prompt WHERE prompt_set_id = ? ORDER BY qid", (prompt_set_id,)).fetchall()
    with conn:
        if old is None:
            cur = conn.execute("INSERT INTO run (prompt_set_id, run_date, created_at, node_id, n_tasks, run_type) "
                               "VALUES (?,?,?,?,0,'daily_api')", (prompt_set_id, run_date, config.now_iso(), config.node_id()))
            run_id, existed = cur.lastrowid, False
        else:
            run_id, existed = old["id"], True
        have = {r[0] for r in conn.execute("SELECT DISTINCT platform FROM task WHERE run_id = ?", (run_id,))}
        added = {}
        for plat, n in repeats_by_platform.items():
            c = platforms.code_of(plat)
            if c in have:
                continue
            ts = [(run_id, c, r["qid"], k) for r in rows for k in range(1, int(n) + 1)]
            conn.executemany("INSERT INTO task (run_id, platform, qid, repeat_seq, state, attempts) VALUES (?,?,?,?, 'pending', 0)", ts)
            added[c] = len(ts)
        if added:
            conn.execute("UPDATE run SET n_tasks = (SELECT COUNT(*) FROM task WHERE run_id = ?) WHERE id = ?", (run_id, run_id))
            db.audit(conn, by, "改配置", f"run {run_id}", f"每日计划展开 {run_date}：" +
                     "，".join(f"{k} {v} 个" for k, v in added.items()) + ("（补进已有批次）" if existed else ""))
    return {"run_id": run_id, "existed": existed, "added": added}


def trial_collision_report(conn) -> list[dict]:
    """逐个 trial 批次检查：每条 API 记录当前的 record_uid 是否等于「同日同题同次、空 session」的正式批次号位。
    n_in_formal_slot＞0 ＝ 这批试跑占着正式批次的号，同日 daily_api 会撞号。n_other_holder＝正式号位被别的记录占着。"""
    out = []
    for r in conn.execute("SELECT id, run_date, run_type FROM run WHERE run_type = 'trial' ORDER BY id").fetchall():
        rows = conn.execute("SELECT id, record_uid, platform, prompt_set_version, qid, repeat_seq, asked_at, node_id, "
                            "COALESCE(session_no,'') AS s FROM answer WHERE run_id = ? AND source_path = 'api' AND is_sample = 0",
                            (r["id"],)).fetchall()
        in_slot = other = empty = 0
        for a in rows:
            if a["s"] == "":
                empty += 1
            f = records.record_uid("api", a["platform"], a["prompt_set_version"] or "", a["qid"], a["repeat_seq"] or "",
                                   (a["asked_at"] or "")[:10], a["node_id"], "")
            if f == a["record_uid"]:
                in_slot += 1
            elif conn.execute("SELECT 1 FROM answer WHERE record_uid = ?", (f,)).fetchone():
                other += 1
        out.append({"run_id": r["id"], "run_date": r["run_date"], "n_api_records": len(rows), "n_empty_session": empty,
                    "n_in_formal_slot": in_slot, "n_other_holder": other})
    return out
