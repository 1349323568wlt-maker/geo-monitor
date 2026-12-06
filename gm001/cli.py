"""命令行入口：python3 -m gm001 <子命令>（建议经 scripts/gm001.sh 启动，以加载环境文件）。

不监听端口，不注册常驻服务。
"""

import argparse
import logging
from pathlib import Path
import json
import sys

import csv

from . import DESIGN_MD5, SCHEMA_VERSION, VERSION, clients, collect, config, db, logutil, prompts, runs, samples, secrets_env
from .errors import GMError


def _out(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=1))


def cmd_migrate(a) -> int:
    conn = db.connect()
    applied = db.migrate(conn)
    _out({"db": str(config.db_path()), "applied": applied, "schema_version": SCHEMA_VERSION})
    return 0


def cmd_import(a) -> int:
    conn = db.connect()
    db.migrate(conn)
    res = prompts.import_prompt_set(conn, a.path, a.expect_sha256, imported_by=a.by)
    logutil.setup().info("导入题库 %s", json.dumps(res, ensure_ascii=False))
    _out(res)
    return 0


def cmd_import_clients(a) -> int:
    conn = db.connect()
    db.migrate(conn)
    _out(clients.import_clients(conn, a.path, by=a.by))
    return 0


def cmd_import_sample(a) -> int:
    conn = db.connect()
    db.migrate(conn)
    res = samples.import_e_en2(conn, a.path, by=a.by)
    logutil.setup().info("导入 E-EN2 样本 %s", json.dumps(res, ensure_ascii=False))
    _out(res)
    return 0


def cmd_check_env(a) -> int:
    rows = secrets_env.env_status()
    for p, n, ok in rows:
        print(f"{p}\t{n}\t{'已设置' if ok else '未设置'}")
    return 0


def cmd_import_geo_client(a) -> int:
    from . import geo_client
    conn = db.connect()
    db.migrate(conn)
    _out(geo_client.import_client_config(conn, a.path, a.competitors, by=a.by))
    return 0


def cmd_import_draft(a) -> int:
    from . import geo_client
    conn = db.connect()
    db.migrate(conn)
    _out(geo_client.import_draft_prompts(conn, a.path, a.version, by=a.by, expect_sha256=a.expect_sha256))
    return 0


def cmd_expand(a) -> int:
    conn = db.connect()
    db.migrate(conn)
    qids = [q.strip() for q in a.qids.split(",")] if a.qids else None
    res = runs.expand_run(conn, a.prompt_set_id, a.date or config.now_iso()[:10], a.platforms.split(","),
                          run_type=a.run_type, qids=qids, repeats=a.repeats, by=a.by)
    logutil.setup().info("展开任务 %s", json.dumps(res, ensure_ascii=False))
    _out(res)
    return 0


def cmd_cancel_tasks(a) -> int:
    conn = db.connect()
    db.migrate(conn)
    qids = [q.strip() for q in a.qids.split(",")] if a.qids else None
    res = runs.cancel_tasks(conn, a.run_id, a.platform, a.reason, qids=qids, by=a.by)
    logutil.setup().info("取消任务 %s", json.dumps(res, ensure_ascii=False))
    _out(res)
    return 0


def cmd_set_run_type(a) -> int:
    conn = db.connect()
    db.migrate(conn)
    res = runs.set_run_type(conn, a.run_id, a.run_type, a.reason, by=a.by)
    logutil.setup().info("改标批次 %s", json.dumps(res, ensure_ascii=False))
    _out(res)
    return 0


def cmd_backup_db(a) -> int:
    """S2-2：先备份主库再动它。用 SQLite 在线备份接口（不动原库），输出路径、sha256、各表行数。"""
    import hashlib
    import sqlite3
    src = config.db_path()
    dst = Path(a.out)
    if dst.exists():
        raise SystemExit(f"目标已存在，拒绝覆盖：{dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    s = db.connect(src, readonly=True)       # 没人在写时用 immutable，不在主库旁边留 -wal／-shm
    d = sqlite3.connect(str(dst))
    s.backup(d)
    d.close()
    dst.chmod(0o600)
    tabs = ("prompt_set", "prompt", "run", "task", "answer", "citation", "evidence_file", "audit_log")
    c = db.connect(dst, readonly=True)
    counts = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tabs}
    c.close()
    s.close()
    _out({"source": str(src), "backup": str(dst), "bytes": dst.stat().st_size,
          "sha256": hashlib.sha256(dst.read_bytes()).hexdigest(), "row_counts": counts})
    return 0


def cmd_fix_trial_sessions(a) -> int:
    """S2-2(a)：trial 批次的 API 记录补 session_no 并重算 record_uid（默认只看不改；--apply 才写）。幂等。"""
    conn = db.connect()
    if a.apply:       # 只看不改时不迁移（不写库）
        db.migrate(conn)
    ids = [int(x) for x in a.run_ids.split(",")] if a.run_ids else None
    before = runs.trial_collision_report(conn)
    res = runs.fix_trial_sessions(conn, apply=a.apply, run_ids=ids, by=a.by)
    after = runs.trial_collision_report(conn)
    _out({"result": res, "trial_runs_before": before, "trial_runs_after": after})
    return 0


def cmd_collect(a) -> int:
    conn = db.connect()
    db.migrate(conn)
    logutil.setup()
    res = collect.collect_run(conn, a.run_id, a.platform, a.client_id, a.max, by=a.by)
    _out(res)
    return 0


def cmd_summary(a) -> int:
    conn = db.connect()
    rows = collect.summary_rows(conn, a.run_id)
    run = conn.execute("SELECT r.*, p.version FROM run r JOIN prompt_set p ON p.id = r.prompt_set_id WHERE r.id = ?",
                       (a.run_id,)).fetchone()
    if a.csv:
        w = csv.DictWriter(sys.stdout, fieldnames=list(rows[0].keys()) if rows else ["无记录"])
        w.writeheader()
        w.writerows(rows)
        return 0
    print(f"GM-001 当日汇总（{a.label}）  run {a.run_id}  {run['run_type']}  {run['run_date']}  题库 {run['version']}"
          f"  节点 {run['node_id']}  任务 {run['n_tasks']}")
    st = conn.execute("SELECT state, COUNT(*) n FROM task WHERE run_id = ? GROUP BY state", (a.run_id,)).fetchall()
    print("任务状态：" + "，".join(f"{r['state']} {r['n']}" for r in st))
    for r in rows:
        print("-" * 60)
        for k, v in r.items():
            print(f"  {k}：{v}")
    ok = [r for r in rows if r["状态"] in ("成功", "待人工核")]
    tasks_cancel = conn.execute("SELECT COUNT(*) FROM task WHERE run_id = ? AND state = '取消'", (a.run_id,)).fetchone()[0]
    fails = [r for r in rows if r["状态"] not in ("成功", "待人工核")]
    print(f"记录 {len(rows)} 条：成功 {sum(1 for r in rows if r['状态'] == '成功')}，待人工核 {sum(1 for r in rows if r['状态'] == '待人工核')}，"
          f"失败及其他 {len(fails)}；任务取消 {tasks_cancel}")
    # 主管 23:35 B：角标引用与搜索来源分开统计，不合成一个「引用率」
    for plat in sorted({r["平台"] for r in rows}):
        pr = [r for r in ok if r["平台"] == plat]
        print(f"{plat}：有效 {len(pr)} 条；提到客户 {sum(1 for r in pr if r['提到'] == 1)} 条")
        for kind in ("角标引用", "搜索来源"):
            n_has = sum(1 for r in pr if r[kind + "条数"])
            n_post = sum(1 for r in pr if kind in (r.get("引用知乎帖类别") or ""))
            print(f"    {kind}：带{kind}的 {n_has} 条，共 {sum(r[kind + '条数'] for r in pr)} 个链接；其中含我方知乎帖 {n_post} 条")
        n_text = sum(1 for r in pr if "正文提及" in (r.get("引用知乎帖类别") or ""))
        if n_text:
            print(f"    正文提及帖子（无链接）：{n_text} 条")
        ops = {}
        for r in pr:
            ops[r.get("运营主体") or ""] = ops.get(r.get("运营主体") or "", 0) + 1
        print("    运营主体：" + "，".join(f"{k or '（无）'} {v}" for k, v in sorted(ops.items())))
        print(f"    说错=1：{sum(1 for r in pr if r['说错'] == 1)} 条（电话或运营主体查出错；没查出错存空）")
        note = collect.platform_note(plat)
        if note:
            print(f"    口径说明：{note}")
    plats_task = {r[0] for r in conn.execute("SELECT DISTINCT platform FROM task WHERE run_id = ?", (a.run_id,))}
    for plat in sorted(plats_task - {r["平台"] for r in rows}):
        note = collect.platform_note(plat)
        if note:
            print(f"{plat}：{note}")
    cl = conn.execute("SELECT own_domains FROM client WHERE id = ?", (a.client_id,)).fetchone()
    if cl is not None and json.loads(cl["own_domains"] or "[]") == []:
        print("提示：自有域名待核实（own_domains 为空），引用判定只看配置里指定的知乎帖")
    from . import daily as _daily
    for plat, reason in _daily.skipped_platforms():
        print(f"{plat}：{reason}；不记失败、不记 0")
    print("（各类只给条数，N 小，不算比例区间）")
    for plat, c in collect.cost_estimate(conn, a.run_id).items():
        tok = f"{plat}：{c['n']} 条；输入 缓存命中 {c['hit']}、未命中 {c['miss']}；输出 {c['out']}（其中推理 {c['reasoning']}）；搜索 {c['searches']} 次"
        if c["yuan"] is None:
            money = "token 单价未核实，不估算"
        else:
            money = f"token 费 ≈ {c['yuan']:.6f} 元（单价{c['price']}）"
        if c["search_yuan"] is None:
            money += "；搜索费单价未核实"
        elif plat != "deepseek":
            money += f"；搜索费 ≈ {c['search_yuan']:.4f} 元"
        else:
            money += "；搜索工具调用本身不计费"
        print(tok + "；" + money)
    return 0


def cmd_daily(a) -> int:
    """每日自动采集（cron 每天 18:30 调用）。--dry-run：只打印计划、待调任务、日上限与估算，不调接口、不写库。"""
    from . import daily
    plan = daily.load_plan()
    day = a.date or config.now_iso()[:10]
    if a.dry_run:   # L2-9：dry-run 只读打开主库，库不存在不新建，也不建日志文件
        try:
            conn = db.connect(readonly=True)
        except FileNotFoundError as e:
            print(f"{e}；dry-run 不新建库"); return 2
        log = logging.getLogger("gm001")
    else:
        log = logutil.setup()
        conn = db.connect()
        db.migrate(conn)
    ps = conn.execute("SELECT id, version, sha256 FROM prompt_set WHERE version = ?", (plan["prompt_set_version"],)).fetchone()
    if ps is None or ps["sha256"] != plan["prompt_set_sha256"]:
        print("题库版本或 sha256 与计划不符，不跑"); return 2
    cl = conn.execute("SELECT rules FROM client WHERE id = ?", (plan["client_id"],)).fetchone()
    csha = ((json.loads(cl["rules"]) if cl else {}).get("source") or {}).get("sha256")
    if csha != plan["client_config_sha256"]:
        print(f"库内客户配置 sha256 {csha} 与计划 {plan['client_config_sha256']} 不符，不跑"); return 2
    bad = daily.validate_plan(plan)      # L2-3／L2-4：配置缺项的平台本次不跑（报错），其他平台照跑
    enabled = {k: v for k, v in plan["platforms"].items() if v.get("enabled") and k not in bad}
    print(f"GM-001 每日采集 {day}（{config.db_label()}）{'【dry-run：不调接口、不写库】' if a.dry_run else ''}")
    print(f"计划文件 {daily.plan_path()}；题库 {ps['version']} {ps['sha256'][:8]}；客户配置 {csha[:8]}")
    old = conn.execute("SELECT id FROM run WHERE prompt_set_id = ? AND run_date = ? AND run_type = 'daily_api'",
                       (ps["id"], day)).fetchone()
    if a.dry_run:
        have = {r[0]: r[1] for r in conn.execute(
            "SELECT platform, SUM(state = 'pending') FROM task WHERE run_id = ?  GROUP BY platform", (old["id"],))} if old else {}
        prows = conn.execute("SELECT qid, qtype, text FROM prompt WHERE prompt_set_id = ? ORDER BY qid", (ps["id"],)).fetchall()
        n_all = len(prows)
        fmap = daily.followup_map(ps["version"], plan)
        calls = {}
        for k, v in plan["platforms"].items():
            if k in bad:
                print(f"  {k}：配置错误，本次不跑（其他平台照跑）：" + "；".join(bad[k]))
                calls[k] = 0
                continue
            if not v.get("enabled"):
                print(f"  {k}：{v.get('skip_reason') or '未跑'}；本次 0 次，不调接口")
                calls[k] = 0
                continue
            spent = sum(daily.record_costs(conn, k, day, plan))
            nxt = daily.estimate_next(k, daily.record_costs(conn, k, day, plan), plan, config.now_iso())
            todo = int(have[k]) if k in have else n_all * int(v["repeats"])
            calls[k] = todo
            print(f"  {k}：模型 {v['model']}，重复 {v['repeats']}；当日批次{'已有，待调 pending ' + str(todo) if k in have else '将新建任务 ' + str(todo)}"
                  f"（全部都调：{todo} 次，含追问类，不取消）；"
                  f"日上限 {v['daily_cap_yuan']} 元，当日已花 {spent:.4f}，单笔估 {nxt:.4f}，"
                  f"按估算全跑约 {nxt * todo:.4f} 元")
        print("当日各家调用次数（原样）：" + "　".join(
            f"{k} {n}" + (("（配置错误）" if k in bad else "（" + (plan['platforms'][k].get('skip_reason') or '未跑') + "）") if not n else "")
            for k, n in sorted(calls.items(), key=lambda kv: kv[1] == 0)))      # 在跑的在前，停掉的在后
        # S2-2：撞号预检预演——当天 daily_api 每个任务将用的 record_uid，库里是否已被别的记录占用
        clash = daily.uid_precheck(conn, plan, day, ps["version"], [r["qid"] for r in prows], skip=bad)
        n_clash = sum(len(x) for x in clash.values())
        print(f"撞号预检：{day} 计划内 {sum(calls.values())} 个任务，record_uid 已被库里记录占用的 {n_clash} 个"
              + ("（按平台："+ "，".join(f"{k} {len(x)}" for k, x in clash.items()) + "；这些任务到点会不调接口、记「失败（record_uid 相撞，未调用）」）" if n_clash else "（0 个相撞）"))
        # S2-1：追问任务的位置和请求体结构（不含密钥；请求头只在内存）
        qtext = {r["qid"]: r["text"] for r in prows}
        for child, parent in fmap.items():
            print(f"追问设置：{child} 接 {parent}（计划配置 followups；题库 {ps['version']}）。同一会话：上文＝{parent} 题面（user）＋{parent} 本轮回答正文（assistant，运行时从库里取）；"
                  f"每一轮各开一个会话，第 n 次 {child} 接第 n 次 {parent}。")
            for k, v in plan["platforms"].items():
                if not v.get("enabled") or k in bad:
                    continue
                R = int(v["repeats"])
                order = [(r["qid"], rep) for r in prows for rep in range(1, R + 1)]
                pos = {x: i + 1 for i, x in enumerate(order)}
                print(f"  {k}：" + "；".join(
                    f"{child} 第{rep}次 排第 {pos[(child, rep)]} 个，接 {parent} 第{rep}次（排第 {pos[(parent, rep)]} 个，在它之前）" for rep in range(1, R + 1)))
            from . import collect as _c
            for k, v in plan["platforms"].items():
                if not v.get("enabled") or k in bad:
                    continue
                ad = _c.adapter(k)
                hist = [{"role": "user", "content": qtext[parent]},
                        {"role": "assistant", "content": f"<{parent} 回答原文，运行时从库里取>"}]
                body = ad["build"](qtext[child], hist)
                print(f"  {k} 请求：POST {ad['url']}；请求头：只有 Authorization（值只在内存，不显示、不记录）；请求体：")
                print("    " + json.dumps(body, ensure_ascii=False))
        conn.close()
        print("dry-run 结束：未调任何接口，未写库")
        return 3 if bad else 0
    from . import runs as _runs
    r = _runs.ensure_daily(conn, ps["id"], day, {k: v["repeats"] for k, v in enabled.items()})
    log.info("每日计划 %s", json.dumps(r, ensure_ascii=False))
    print(f"批次 run {r['run_id']}（{'已有' if r['existed'] else '新建'}）；新增任务 {r['added']}")
    collect.reap_stale(conn)
    for k, v in enabled.items():
        n_pending = conn.execute("SELECT COUNT(*) FROM task WHERE run_id = ? AND platform = ? AND state = 'pending'",
                                 (r["run_id"], k)).fetchone()[0]
        if not n_pending:
            print(f"  {k}：无待调任务"); continue
        g = daily.CapGuard(conn, k, v["daily_cap_yuan"], plan, day)
        try:
            out = collect.collect_run(conn, r["run_id"], k, plan["client_id"], n_pending, by="daily", cap_guard=g)
        except Exception as e:   # 一家整体出错不影响其他家
            log.error("每日采集 %s 整体异常：%s", k, secrets_env.redact(f"{type(e).__name__}: {e}"))
            print(f"  {k}：整体异常（见日志）"); continue
        print(f"  {k}：处理 {len(out)} 项；当日累计 ≈ {g.spent:.4f} 元 / 上限 {v['daily_cap_yuan']}")
    rep = daily.run_report(conn, r["run_id"], plan)
    d = config.home() / "reports"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"daily-{day}-run{r['run_id']}-{config.now_iso()[11:19].replace(':', '')}.txt"
    p.write_text(rep, encoding="utf-8")
    print(rep + f"日报：{p}")
    for k, e in bad.items():
        print(f"配置错误，{k} 本次未跑：" + "；".join(e))
        log.error("每日采集 %s 配置错误未跑：%s", k, "；".join(e))
    return 3 if bad else 0


def cmd_weekly(a) -> int:
    from . import daily
    conn = db.connect()
    end = a.end or config.now_iso()[:10]
    rep = daily.weekly_report(conn, end)
    d = config.home() / "reports"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"weekly-{end}.txt"
    p.write_text(rep, encoding="utf-8")
    print(rep + f"周报：{p}")
    return 0


def cmd_rejudge(a) -> int:
    conn = db.connect()
    db.migrate(conn)
    res = collect.rejudge_run(conn, a.run_id, a.client_id, by=a.by)
    logutil.setup().info("重判 run %s：%s 条", a.run_id, len(res))
    _out(res)
    return 0


_MODELS_URL = {"kimi": "https://api.moonshot.cn/v1/models"}


def cmd_list_models(a) -> int:
    """主管 23:35：记录 Kimi 完整模型 id 列表。只打印 HTTP 状态和 id，不打印其他字段；请求头只在内存。"""
    import urllib.error
    import urllib.request
    from .collectors import base
    headers = secrets_env.auth_headers(a.platform)
    req = urllib.request.Request(_MODELS_URL[a.platform], method="GET", headers=headers)
    del headers
    try:
        with base.OPENER.open(req, timeout=60) as resp:
            st, body = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code}（错误体不显示）")
        return 2
    ids = sorted(str(m.get("id")) for m in (json.loads(body).get("data") or []))
    print(f"HTTP {st}；共 {len(ids)} 个模型 id：")
    for i in ids:
        print(f"  {i}")
    return 0


def _excluded(name: str) -> bool:
    """按文件名只排除 .env（主管后来裁定：不再排除 .env.bak*，~/secrets-bak 不碰、不扫）。"""
    return name == ".env"


def cmd_scan_secrets(a) -> int:
    """用已加载进环境变量的真实密钥值扫文件（明文、.gz、SQLite 及其 -wal），只输出文件名和命中数，不输出任何内容。
    密钥值只来自 scripts/gm001.sh 加载的 GM001_ENV_FILE；本命令不打开 .env。"""
    import gzip
    import os
    from pathlib import Path
    vals = [v.encode("utf-8") for v in secrets_env.secret_values()]
    if not vals:
        print("没有已加载的密钥值，无法做真值扫描（请经 scripts/gm001.sh 启动并设 GM001_ENV_FILE）", file=sys.stderr)
        return 3
    scanned, excluded, hits = 0, [], []
    for root in a.paths:
        for dp, dns, fns in os.walk(root):
            for fn in sorted(fns):
                p = Path(dp) / fn
                if _excluded(fn):
                    excluded.append(str(p))
                    continue
                if p.is_symlink() or not p.is_file():
                    continue
                try:
                    b = p.read_bytes()
                    if fn.endswith(".gz"):
                        try:
                            b = b + gzip.decompress(b)
                        except OSError:
                            pass
                except OSError:
                    continue
                scanned += 1
                if any(v in b for v in vals):
                    hits.append(str(p))
    print(f"密钥真值扫描：已加载 {len(vals)} 个密钥值（不显示）；扫描文件 {scanned} 个；命中 {len(hits)} 个")
    print("按文件名排除（未打开）：" + ("、".join(excluded) if excluded else "无"))
    for h in hits:
        print("命中文件：" + h)
    return 1 if hits else 0


def cmd_version(a) -> int:
    _out({"version": VERSION, "schema_version": SCHEMA_VERSION, "design_md5": DESIGN_MD5})
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="gm001", description="GM-001 GEO 监控平台（P1 底座）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate", help="建库／迁移（可重复执行）").set_defaults(f=cmd_migrate)
    p = sub.add_parser("import-prompts", help="导入冻结题库（重算 sha256，不符即拒）")
    p.add_argument("--path", required=True)
    p.add_argument("--expect-sha256")
    p.add_argument("--by", default="cli")
    p.set_defaults(f=cmd_import)
    p = sub.add_parser("import-clients", help="从 config/clients.json 导入客户（N-S2）")
    p.add_argument("--path", help="缺省 ~/gm001/config/clients.json")
    p.add_argument("--by", default="cli")
    p.set_defaults(f=cmd_import_clients)
    p = sub.add_parser("import-sample", help="E-EN2 样本专用导入通道（N-S3）")
    p.add_argument("--path", required=True)
    p.add_argument("--by", default="cli")
    p.set_defaults(f=cmd_import_sample)
    sub.add_parser("check-env", help="列出各平台密钥变量名与是否已设置（不显示值）").set_defaults(f=cmd_check_env)
    p = sub.add_parser("import-geo-client", help="导入 GEO 组客户配置.json（可带竞品词表.md），记 sha256")
    p.add_argument("--path", required=True)
    p.add_argument("--competitors")
    p.add_argument("--by", default="cli")
    p.set_defaults(f=cmd_import_geo_client)
    p = sub.add_parser("import-geo-prompts", help="导入 GEO 组「#### A01」格式题库（冻结版须给 --expect-sha256；不给则只收草稿）")
    p.add_argument("--path", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--expect-sha256", help="冻结版必填：文件 sha256 全值，不符即拒")
    p.add_argument("--by", default="cli")
    p.set_defaults(f=cmd_import_draft)
    p = sub.add_parser("expand-run", help="按题库展开当日 daily_api 任务，或 --run-type trial 试跑（可用 --qids/--repeats 限量）")
    p.add_argument("--prompt-set-id", type=int, required=True)
    p.add_argument("--platforms", default="deepseek")
    p.add_argument("--date", help="缺省为今天（上海时间）")
    p.add_argument("--qids", help="只展开这些题号，逗号分隔（试跑限量）")
    p.add_argument("--repeats", type=int, help="每题跑几次（试跑限量）；缺省用题库 repeat_default")
    p.add_argument("--run-type", default="daily_api", choices=["daily_api", "trial"],
                   help="trial＝试跑：每次新建批次，不占 daily_api 名额")
    p.add_argument("--by", default="cli")
    p.set_defaults(f=cmd_expand)
    p = sub.add_parser("cancel-tasks", help="把 run 里某平台的 pending 任务改为「取消」并写原因（不删除）")
    p.add_argument("--run-id", type=int, required=True)
    p.add_argument("--platform", required=True)
    p.add_argument("--qids", help="只取消这些题号，逗号分隔；缺省为该平台全部 pending")
    p.add_argument("--reason", required=True)
    p.add_argument("--by", default="cli")
    p.set_defaults(f=cmd_cancel_tasks)
    p = sub.add_parser("set-run-type", help="把已有批次改标为 trial（试跑）")
    p.add_argument("--run-id", type=int, required=True)
    p.add_argument("--run-type", required=True, choices=["trial"])
    p.add_argument("--reason", required=True)
    p.add_argument("--by", default="cli")
    p.set_defaults(f=cmd_set_run_type)
    p = sub.add_parser("backup-db", help="在线备份主库到 --out（不覆盖已有文件），输出 sha256 和行数")
    p.add_argument("--out", required=True)
    p.set_defaults(f=cmd_backup_db)
    p = sub.add_parser("fix-trial-sessions", help="trial 批次 API 记录补 session_no=trial-run<id> 并重算 record_uid（默认只看；--apply 才改）")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--run-ids", help="只处理这些批次，逗号分隔；缺省全部 trial 批次")
    p.add_argument("--by", default="cli")
    p.set_defaults(f=cmd_fix_trial_sessions)
    p = sub.add_parser("collect", help="手动采集：处理 run 里最多 --max 个 pending 任务后即停")
    p.add_argument("--run-id", type=int, required=True)
    p.add_argument("--platform", default="deepseek")
    p.add_argument("--client-id", type=int, default=1)
    p.add_argument("--max", type=int, default=3)
    p.add_argument("--by", default="cli")
    p.set_defaults(f=cmd_collect)
    p = sub.add_parser("summary", help="当日汇总（文本或 CSV）")
    p.add_argument("--run-id", type=int, required=True)
    p.add_argument("--csv", action="store_true")
    p.add_argument("--label", default=config.db_label())
    p.add_argument("--client-id", type=int, default=1)
    p.set_defaults(f=cmd_summary)
    p = sub.add_parser("daily", help="每日自动采集（按 config/daily-plan.json；cron 18:30 调用）")
    p.add_argument("--date", help="缺省为今天（上海时间）")
    p.add_argument("--dry-run", action="store_true", help="只打印计划和估算，不调接口、不写库")
    p.set_defaults(f=cmd_daily)
    p = sub.add_parser("weekly", help="按周汇总（截止日往前 7 天的 daily_api 批次），写到 reports/")
    p.add_argument("--end", help="截止日，缺省今天")
    p.set_defaults(f=cmd_weekly)
    p = sub.add_parser("rejudge", help="按库里当前客户配置，从落盘原文重判某批次（不调 API）")
    p.add_argument("--run-id", type=int, required=True)
    p.add_argument("--client-id", type=int, required=True)
    p.add_argument("--by", default="cli")
    p.set_defaults(f=cmd_rejudge)
    p = sub.add_parser("list-models", help="列某平台的模型 id（GET /v1/models，只调一次，不重试；只打印 id）")
    p.add_argument("--platform", required=True, choices=["kimi"])
    p.set_defaults(f=cmd_list_models)
    p = sub.add_parser("scan-secrets", help="用已加载的密钥真值扫目录，只报文件名（只排除 .env）")
    p.add_argument("paths", nargs="+")
    p.set_defaults(f=cmd_scan_secrets)
    sub.add_parser("version").set_defaults(f=cmd_version)
    a = ap.parse_args(argv)
    try:
        return a.f(a)
    except GMError as e:
        print(json.dumps(e.to_dict(), ensure_ascii=False), file=sys.stderr)
        return 2
