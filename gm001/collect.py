"""API 采集流程（02 第 5.1 节）：取 pending 任务 → 调平台 → 原文落盘并记 sha256 → 解析 → 写库。

- 手动触发，一次只处理 max_tasks 个任务，跑完即停，不循环。
- 每个 task 只存最终一条记录（N-S1）；中间失败只进应用日志。
- 原文：GM001_HOME/evidence/<日期>/<平台>-<题号>-<次>-<序号>.json（02：证据/<日期>/<平台>-<题号>-<次>-<序号>），
  只增不改：同名已存在就序号加 1，绝不覆盖。请求体另存 …-<序号>.request.json（无请求头）。
- 落盘前检查内容不含密钥值（含即拒写）。
"""

import hashlib
import json
import logging
import re
from pathlib import Path

from . import clients, config, platforms, records, secrets_env
from .collectors import base
from .collectors import deepseek as ds
from .collectors import responses_api as ra
from .domains import domain1
from .errors import err

PARSER_VERSION = "p2-ds-1"
CIRCUIT_4XX = 3   # 主管 00:16：同一家连续 3 次 HTTP 4xx 即停该平台当天剩余题目
HUNYUAN_OFFLINE_NOTE = "未联网，口径与其他三家不同"
_NEG = re.compile(r"(不推荐|不建议|并非|不是|没有|(?<!尚)未(?!来|必)|不在|已关闭|停业|倒闭|闭店)")  # L-3：「未来」「未必」「尚未」不算
_SENT = re.compile(r"[^。！？!?\n]+")

log = logging.getLogger("gm001")

def is_http_4xx(status, reason: str | None = None) -> bool:
    if isinstance(status, int) and 400 <= status < 500:
        return True
    return bool(reason and re.search(r"HTTP 4\d\d", reason))


def trailing_4xx(conn, run_id: int, platform: str) -> int:
    """本批次该平台已入库记录末尾连续 4xx 的条数（用于跨多次 collect 累计熔断）。"""
    rows = conn.execute("SELECT status, fail_reason FROM answer WHERE run_id = ? AND platform = ? ORDER BY id",
                        (run_id, platform)).fetchall()
    n = 0
    for r in rows:
        if (r["status"] or "").startswith("失败") and is_http_4xx(None, r["fail_reason"]):
            n += 1
        else:
            n = 0
    return n


def fail_remaining(conn, run_id: int, platform: str, reason: str) -> tuple[int, int]:
    """把该平台本批次剩余 pending 记失败，不调接口、不写回答记录。
    daily_api：追问类也记失败（S2-1：追问现在会真的发，停机时不能悄悄取消）；trial：追问类仍记取消。"""
    rows = conn.execute(
        "SELECT t.id, p.qtype, r.run_type FROM task t JOIN run r ON r.id = t.run_id "
        "JOIN prompt p ON p.prompt_set_id = r.prompt_set_id AND p.qid = t.qid "
        "WHERE t.run_id = ? AND t.platform = ? AND t.state = 'pending'",
        (run_id, platform)).fetchall()
    n_fail = n_cancel = 0
    why_c = "追问类需要同一会话上文；本平台该批次已停（" + reason.split("：", 1)[0] + "），试跑批次追问记取消"
    with conn:
        for r in rows:
            if r["qtype"] == "追问类" and r["run_type"] == "trial":
                conn.execute("UPDATE task SET state = '取消', cancel_reason = ? WHERE id = ? AND state = 'pending'",
                             (why_c, r["id"]))
                n_cancel += 1
            else:
                conn.execute("UPDATE task SET state = '失败', last_error = ? WHERE id = ? AND state = 'pending'",
                             (reason, r["id"]))
                n_fail += 1
    return n_fail, n_cancel


def followup_context(conn, run, task, ps_version: str) -> tuple[list | None, int | None, str | None]:
    """S2-1：追问类任务的同会话上文。返回 (history, 上文任务 id, 说不通的原因)。
    上文＝同批次、同平台、同「第几次」的上文题任务；history＝[上文题面(user)，上文回答正文(assistant)]。
    只放回答正文，不放思维链。上文任务没有可用回答（失败／未跑）→ history=None 并给原因，追问不发。"""
    from . import daily
    parent_qid = daily.followup_map(ps_version).get(task["qid"])
    if not parent_qid:
        return None, None, f"追问类题 {task['qid']} 在计划配置 followups 里没有写接哪一题，不知道上文，不发"
    par = conn.execute("SELECT * FROM task WHERE run_id = ? AND platform = ? AND qid = ? AND repeat_seq = ?",
                       (run["id"], task["platform"], parent_qid, task["repeat_seq"])).fetchone()
    if par is None:
        return None, None, f"批次里没有上文题 {parent_qid} 第{task['repeat_seq']}次的任务，不发"
    ans = conn.execute("SELECT answer_text, status FROM answer WHERE task_id = ?", (par["id"],)).fetchone()
    if ans is None or ans["status"] not in ("成功", "待人工核") or not (ans["answer_text"] or "").strip():
        st = ans["status"] if ans else f"任务{par['state']}"
        return None, par["id"], f"上文题 {parent_qid} 第{task['repeat_seq']}次没有可用回答（{st}），追问不发"
    q = conn.execute("SELECT text FROM prompt WHERE prompt_set_id = ? AND qid = ?", (run["prompt_set_id"], parent_qid)).fetchone()
    return ([{"role": "user", "content": q["text"]}, {"role": "assistant", "content": ans["answer_text"]}],
            par["id"], None)


def platform_note(platform: str) -> str:
    """汇总／日报用的平台口径说明。看板尚未交付，文案与这里保持一致。"""
    return HUNYUAN_OFFLINE_NOTE if platforms.code_of(platform) == "hunyuan" else ""




def _write_once(dirpath: Path, stem: str, data: bytes, suffix: str = ".json") -> tuple[Path, str]:
    if secrets_env.contains_secret(data.decode("utf-8", "replace")):
        raise err("E_FORBIDDEN_CONTENT", 422, "待落盘内容含密钥值，拒写（值已隐去）")
    dirpath.mkdir(parents=True, exist_ok=True)
    n = 1
    while True:
        p = dirpath / f"{stem}-{n}{suffix}"
        try:
            with open(p, "xb") as f:  # x：已存在就失败，绝不覆盖
                f.write(data)
            return p, hashlib.sha256(data).hexdigest()
        except FileExistsError:
            n += 1


def citation_rank(domains: list[str | None], own: list[str]) -> int | None:
    """N-L4：先按 domain1 去重（保留首次出现顺序），再取客户自有域名的最前名次（1 起）。"""
    seen = []
    for d in domains:
        if d and d not in seen:
            seen.append(d)
    for i, d in enumerate(seen, 1):
        if d in own:
            return i
    return None


def analyse(parsed: dict, client: dict) -> dict:
    """由解析结果算提到、引用、名次和待人工核原因（02 第 7.1 节）。
    客户来自 GEO 组客户配置（rules.mode=geo-client-config）时，提到／引用／电话／运营主体按该配置判（geo_client.judge）；
    否则按 02 通用规则，说错（wrong）不自动判，存空。"""
    if (client.get("rules") or {}).get("mode") == "geo-client-config":
        return _analyse_geo(parsed, client)
    text = parsed["text"]
    m = clients.match_mention(text, client)
    review = []
    if m["needs_review"]:
        review.append("只命中弱别名")
    if m["mentioned"]:
        hits = m["strong_hits"] + m["weak_hits"]
        for s in _SENT.findall(clients.norm(text)):
            if any(clients.term_in(h, s) for h in hits) and _NEG.search(s):
                review.append("提到客户的句子里有否定词")
                break
    cits = []
    for i, c in enumerate(parsed["citations"], 1):
        d = domain1(c["url"])
        if d.value is None or d.needs_review:
            review.append(f"引用 {i} 的域名无法解析")
        cits.append({"seq": i, "url": c["url"], "title": c.get("title"), "domain1": d.value or "",
                     "category": "自有" if d.value and d.value in client["own_domains"] else None,
                     "unknown_suffix": d.unknown_suffix, "kind": c.get("kind") or "角标引用"})
    rank = citation_rank([c["domain1"] for c in cits if c["kind"] == "角标引用"], client["own_domains"])
    if parsed["finish_reason"] == "length":
        review.append("回答被截断（finish_reason=length）")
    return {"mention": 1 if m["mentioned"] else 0, "strong_hits": m["strong_hits"], "weak_hits": m["weak_hits"],
            "cited_own_domain": 1 if rank else 0, "citation_rank": str(rank) if rank else None,
            "citations": cits, "review": review}


def stale_minutes() -> int:
    """「进行中」超过多少分钟算卡死。单题最坏耗时≈超时 600 秒×3 次＋等待 30＋120 秒≈33 分钟，缺省取 60。"""
    import os
    return int(os.environ.get("GM001_STALE_MINUTES") or 60)


def reap_stale(conn, run_id: int | None = None) -> int:
    """S-1：每次运行开始时，把超时仍停在「进行中」的任务改为失败，原因写 stale。
    started_at 为空的（迁移 4 之前留下的）一律视为超时。返回改动条数。"""
    from datetime import datetime, timedelta
    cut = (datetime.now(config.TZ) - timedelta(minutes=stale_minutes())).isoformat(timespec="seconds")
    q = "SELECT id, started_at FROM task WHERE state = '进行中'" + (" AND run_id = ?" if run_id else "")
    rows = conn.execute(q, (run_id,) if run_id else ()).fetchall()
    n = 0
    with conn:
        for r in rows:
            if r["started_at"] is None or r["started_at"] < cut:
                conn.execute("UPDATE task SET state = '失败', last_error = ? WHERE id = ? AND state = '进行中'",
                             (f"stale：进行中超过 {stale_minutes()} 分钟未结束（开始于 {r['started_at'] or '未知'}）", r["id"]))
                n += 1
    if n:
        log.warning("把 %s 个卡在「进行中」的任务改为失败（stale）", n)
    return n


def collect_run(conn, run_id: int, platform: str = "deepseek", client_id: int = 1, max_tasks: int = 3,
                caller=None, by: str = "cli", cap_guard=None) -> list[dict]:
    """处理 run 里该平台最多 max_tasks 个 pending 任务。caller(question)->(payload, CallResult) 供测试注入。"""
    platform = platforms.code_of(platform)
    ad = adapter(platform)
    caller = caller or ad["call"]
    client = clients.load(conn, client_id)
    run = conn.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()
    if run is None:
        raise err("E_NO_TASK", 404, "run 不存在", run_id)
    ps = conn.execute("SELECT version FROM prompt_set WHERE id = ?", (run["prompt_set_id"],)).fetchone()
    reap_stale(conn, run_id)
    tasks = conn.execute(
        "SELECT t.*, p.text AS question, p.qtype FROM task t JOIN prompt p ON p.prompt_set_id = ? AND p.qid = t.qid "
        "WHERE t.run_id = ? AND t.platform = ? AND t.state = 'pending' ORDER BY t.qid, t.repeat_seq LIMIT ?",
        (run["prompt_set_id"], run_id, platform, max_tasks)).fetchall()
    out = []
    consec_4xx = trailing_4xx(conn, run_id, platform)
    if consec_4xx >= CIRCUIT_4XX:
        why = f"失败（连续4xx熔断）：本平台已连续 {consec_4xx} 次 HTTP 4xx，当天停止该平台剩余题目"
        n_fail, n_cancel = fail_remaining(conn, run_id, platform, why)
        log.warning("%s run %s：%s（失败 %s，取消追问 %s）", platform, run_id, why, n_fail, n_cancel)
        return [{"platform": platform, "circuit_stop": why, "n_tasks": n_fail, "n_cancel": n_cancel}]
    for t in tasks:
        history, parent_id = None, None
        if t["qtype"] == "追问类":   # S2-1：同一会话接在上文题回答之后发；上文不可用才不发（daily_api 记失败，trial 记取消）
            history, parent_id, why_f = followup_context(conn, run, t, ps["version"])
            if why_f is not None:
                with conn:
                    if run["run_type"] == "trial":
                        conn.execute("UPDATE task SET state = '取消', cancel_reason = ?, followup_of = ? WHERE id = ? AND state = 'pending'",
                                     ("追问类" + why_f, parent_id, t["id"]))
                        tag = "任务记取消"
                    else:
                        conn.execute("UPDATE task SET state = '失败', last_error = ?, followup_of = ? WHERE id = ? AND state = 'pending'",
                                     ("失败（追问上文缺失）：" + why_f, parent_id, t["id"]))
                        tag = "任务记失败"
                out.append({"task_id": t["id"], "qid": t["qid"], "skipped": "追问类：" + why_f + "，" + tag})
                continue
        if cap_guard is not None:   # 日上限：下一笔会超就停这一家，剩余任务记失败（日上限），不写 0
            ok_cap, why_cap = cap_guard.allow()
            if not ok_cap:
                n_fail, n_cancel = fail_remaining(conn, run_id, platform, why_cap)
                log.warning("%s run %s：%s（失败 %s，取消追问 %s）", platform, run_id, why_cap, n_fail, n_cancel)
                out.append({"platform": platform, "cap_stop": why_cap, "n_tasks": n_fail, "n_cancel": n_cancel})
                break
        conn.execute("UPDATE task SET state = '进行中', started_at = ?, followup_of = ? WHERE id = ? AND state = 'pending'",
                     (config.now_iso(), parent_id, t["id"]))
        conn.commit()
        parsed = None
        try:
            asked_at = config.now_iso()
            # S2-2(b)：先预算这条记录将要用的 record_uid；库里已有同号但属于别的任务的记录，就不调接口（不花钱），任务记失败。
            uid_pre = records.planned_uid(run, t, ps["version"], asked_at[:10])
            clash = records.uid_conflict(conn, uid_pre, t["id"])
            if clash is not None:
                why_c = (f"失败（record_uid 相撞，未调用）：{asked_at[:10]} {platform} {t['qid']} 第{t['repeat_seq']}次的 record_uid "
                         f"{uid_pre[:12]}… 已被库里记录 answer#{clash['id']}（run {clash['run_id']}，task {clash['task_id']}）占用，未发请求")
                with conn:
                    conn.execute("UPDATE task SET state = '失败', last_error = ? WHERE id = ? AND state = '进行中'", (why_c, t["id"]))
                log.warning("采集 task=%s %s %s 第%s次：%s", t["id"], platform, t["qid"], t["repeat_seq"], why_c)
                out.append({"task_id": t["id"], "qid": t["qid"], "repeat_seq": t["repeat_seq"], "status": "任务失败（record_uid 相撞，未调用）",
                            "reason": why_c})
                continue
            payload, res = caller(t["question"], history=history) if history else caller(t["question"])
            log.info("采集 task=%s %s %s 第%s次：尝试%s次 %s 用时%sms", t["id"], platform, t["qid"], t["repeat_seq"],
                     res.attempts, res.attempt_log, res.elapsed_ms)
            day = asked_at[:10]
            evdir = config.home() / "evidence" / day
            stem = f"{platform}-{t['qid']}-{t['repeat_seq']}"
            _write_once(evdir, stem, json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8"), ".request.json")
            if (not res.ok) and getattr(res, "error_body", None):
                cleaned = base.redact_error_body(res.error_body)
                ep, esha = _write_once(evdir, stem, cleaned, ".error.json")
                item_err = {"error_evidence": str(ep), "error_sha256": esha}
            else:
                item_err = {}
            rec = {"task_id": t["id"], "run_id": run_id, "platform": platform, "qid": t["qid"],
                   "repeat_seq": t["repeat_seq"], "question": t["question"], "asked_at": asked_at, "channel": "API",
                   "source_path": "api", "logged_in": "不适用", "account_history": "不适用",
                   "city_egress": config.city_egress(), "model": ad["model"], "web_on": ad.get("web_on", "开"),
                   "parser_version": PARSER_VERSION, "operator": by, "attempts": res.attempts,
                   "prompt_set_version": ps["version"],
                   "session_no": f"trial-run{run_id}" if run["run_type"] == "trial" else None}
            item = {"task_id": t["id"], "qid": t["qid"], "repeat_seq": t["repeat_seq"], "attempts": res.attempts,
                    "http_status": res.http_status, **item_err}
            ev = None
            if not res.ok:
                rec.update(status="失败·接口错", fail_reason=f"{res.error_kind}（HTTP {res.http_status}{('，错误码 ' + res.error_code) if getattr(res, 'error_code', None) else ''}），共尝试 {res.attempts} 次")
            else:
                path, sha = _write_once(evdir, stem, res.body)
                ev = (path, sha, len(res.body))
                item.update(evidence=str(path), sha256=sha)
                try:
                    parsed = ad["parse"](res.body)
                except (ValueError, KeyError, TypeError, AttributeError) as e:
                    parsed = None
                    rec.update(status="解析失败", fail_reason=f"响应解析失败：{type(e).__name__}")
                if parsed is not None:
                    rec["model"] = parsed["model"] or ad["model"]
                    item.update(usage=parsed["usage"], finish_reason=parsed["finish_reason"],
                                n_search_calls=parsed["n_search_calls"], n_sources=parsed["n_sources"])
                    if parsed["error"]:
                        rec.update(status="失败·接口错", fail_reason=f"HTTP 200 但响应体带 error（{parsed['error']}），生成中途失败")
                    elif not parsed["text"].strip() or parsed["finish_reason"] == "content_filter":
                        rec.update(status="失败·无回答",
                                   fail_reason=f"回答为空或被过滤（finish_reason={parsed['finish_reason']}）")
                    else:
                        a = analyse(parsed, client)
                        rec.update(answer_text=parsed["text"], mention=a["mention"],
                                   cited_own_domain=a["cited_own_domain"], citation_rank=a["citation_rank"],
                                   wrong=a.get("wrong"),
                                   judge=json.dumps(a["judge"], ensure_ascii=False) if a.get("judge") else None)
                        if a["review"]:
                            rec.update(status="待人工核", fail_reason="；".join(a["review"]))
                        item.update(mention=a["mention"], cited_own_domain=a["cited_own_domain"],
                                    citation_rank=a["citation_rank"], n_citations=len(a["citations"]),
                                    review=a["review"], wrong=a.get("wrong"), judge=a.get("judge"))
                        rec["_cits"] = a["citations"]
            cits = rec.pop("_cits", [])
            r = records.submit_record(conn, rec, via="api")
            uid = r["record_uid"]
            with conn:
                for c in cits:
                    conn.execute("INSERT INTO citation (record_uid, seq, url, domain1, title, category, kind) VALUES (?,?,?,?,?,?,?)",
                                 (uid, c["seq"], c["url"], c["domain1"], c["title"], c["category"], c["kind"]))
                if ev:
                    cur = conn.execute("INSERT INTO evidence_file (record_uid, kind, path, sha256, bytes, uploaded_by, uploaded_at) "
                                       "VALUES (?, 'response_json', ?, ?, ?, ?, ?)",
                                       (uid, str(ev[0]), ev[1], ev[2], by, config.now_iso()))
                    conn.execute("UPDATE answer SET evidence_id = ? WHERE record_uid = ?", (cur.lastrowid, uid))
            item.update(record_uid=uid, status=r["status"], warnings=r["warnings"])
            if cap_guard is not None and parsed is not None:
                from . import daily
                cap_guard.add(daily.call_cost(platform, ad["norm"](parsed["usage"]), parsed["n_search_calls"], asked_at,
                                              cap_guard.plan))
            out.append(item)
            if (not res.ok) and is_http_4xx(res.http_status):
                consec_4xx += 1
                if consec_4xx >= CIRCUIT_4XX:
                    why = (f"失败（连续4xx熔断）：本平台连续 {consec_4xx} 次 HTTP 4xx"
                           f"（末次 HTTP {res.http_status}），当天停止该平台剩余题目")
                    n_fail, n_cancel = fail_remaining(conn, run_id, platform, why)
                    log.warning("%s run %s：%s（失败 %s，取消追问 %s）", platform, run_id, why, n_fail, n_cancel)
                    out.append({"platform": platform, "circuit_stop": why, "n_tasks": n_fail, "n_cancel": n_cancel})
                    break
            else:
                consec_4xx = 0
        except Exception as e:   # S-1：任何异常都把任务记为失败并写原因（原因经脱敏，不含密钥值），然后继续下一题
            why = secrets_env.redact(f"采集异常 {type(e).__name__}：{e}")
            why = re.sub(r"(sk-|Bearer\s+)[A-Za-z0-9._\-]{6,}", r"\1***", why)[:300]
            try:
                conn.rollback()
            except Exception:
                pass
            with conn:
                conn.execute("UPDATE task SET state = '失败', last_error = ? WHERE id = ? AND state = '进行中'", (why, t["id"]))
            log.error("采集 task=%s %s %s 第%s次 异常，任务记失败：%s", t["id"], platform, t["qid"], t["repeat_seq"], why)
            out.append({"task_id": t["id"], "qid": t["qid"], "repeat_seq": t["repeat_seq"], "status": "任务失败（异常）",
                        "reason": why})
    return out


def _analyse_geo(parsed: dict, client: dict) -> dict:
    from . import geo_client
    j = geo_client.judge(parsed["text"], [{"url": c["url"], "kind": c.get("kind") or "角标引用"} for c in parsed["citations"]],
                         client, client["rules"].get("competitors"))
    review = list(j["review"])
    cits = []
    post = (client["rules"].get("post") or {})
    for i, c in enumerate(parsed["citations"], 1):
        d = domain1(c["url"])
        if d.value is None or d.needs_review:
            review.append(f"引用 {i} 的域名无法解析")
        is_post = bool(post.get("post_id") and post["post_id"] in c["url"])
        cits.append({"seq": i, "url": c["url"], "title": c.get("title"), "domain1": d.value or "",
                     "kind": c.get("kind") or "角标引用",
                     "category": "自有" if is_post or (d.value and d.value in client["own_domains"]) else None})
    # 名次：在帖子所在的那一类里，按 domain1 去重后的位置（角标引用优先）；两类不混排
    rank, rank_kind = None, None
    if j["cite_post"] == "是":
        for kind in ("角标引用", "搜索来源"):
            seen = []
            for c in (x for x in cits if x["kind"] == kind):
                if c["domain1"] and c["domain1"] not in seen:
                    seen.append(c["domain1"])
                if c["category"] == "自有":
                    rank, rank_kind = (seen.index(c["domain1"]) + 1 if c["domain1"] in seen else None), kind
                    break
            if rank_kind:
                break
    if j["mention"]:   # 复核 L-3：02 第 7.1 节②，客户名同句有否定词 → 待人工核（GEO 路径补上）
        hits = j["strong_hits"] + j["weak_hits"]
        for sent in _SENT.findall(clients.norm(parsed["text"])):
            if any(clients.term_in(h, sent) for h in hits) and _NEG.search(sent):
                review.append("提到客户的句子里有否定词")
                break
    if parsed["finish_reason"] == "length":
        review.append("回答被截断（finish_reason=length）")
    judge = {k: j[k] for k in ("cite_post", "cite_post_kinds", "phone", "phone_other", "operator", "operator_wrong_forms",
                               "operator_pending_forms", "operator_ok_omit_prefix", "competitors", "competitors_pending",
                               "strong_hits", "weak_hits")}
    judge["citation_source"] = parsed.get("citation_source", "annotations")
    judge["n_cite_annot"] = sum(1 for c in cits if c["kind"] == "角标引用")
    judge["n_cite_search"] = sum(1 for c in cits if c["kind"] == "搜索来源")
    judge["citation_rank_kind"] = rank_kind
    judge["client_config"] = {"version": client["rules"].get("config_version"),
                              "sha256": (client["rules"].get("source") or {}).get("sha256")}
    return {"mention": j["mention"], "strong_hits": j["strong_hits"], "weak_hits": j["weak_hits"],
            "cited_own_domain": j["cited_own_domain"], "citation_rank": str(rank) if rank else None,
            "citations": cits, "review": review, "wrong": j["wrong"], "judge": judge}


def rejudge_run(conn, run_id: int, client_id: int, by: str = "cli") -> list[dict]:
    """按当前库里的客户配置，从落盘原文重新解析并重判该批次的成功类记录（主管 23:39：试跑记录按 v1.1 规则重判）。
    原文 sha256 不一致的不重判。更新 answer 的提到／引用／说错／名次／judge／状态与原因，引用表按新口径（带类别）重写；
    每条改动写审计日志（旧判定 → 新判定）。不重新调用 API。"""
    client = clients.load(conn, client_id)
    rows = conn.execute("SELECT a.*, e.path AS ev_path, e.sha256 AS ev_sha FROM answer a JOIN evidence_file e "
                        "ON e.id = a.evidence_id WHERE a.run_id = ? AND a.failed = 0 ORDER BY a.id", (run_id,)).fetchall()
    out = []
    for a in rows:
        b = Path(a["ev_path"]).read_bytes()
        if hashlib.sha256(b).hexdigest() != a["ev_sha"]:
            out.append({"record_uid": a["record_uid"], "skipped": "原文 sha256 不一致，不重判"})
            continue
        parsed = adapter(a["platform"])["parse"](b)
        x = analyse(parsed, client)
        status = "待人工核" if x["review"] else "成功"
        reason = "；".join(x["review"]) if x["review"] else None
        oldj = json.loads(a["judge"]) if a["judge"] else {}
        newj = dict(x["judge"] or {})
        newj["rejudged"] = {"at": config.now_iso(), "from_operator": oldj.get("operator"), "from_wrong": a["wrong"]}
        with conn:
            conn.execute("UPDATE answer SET mention=?, cited_own_domain=?, wrong=?, citation_rank=?, judge=?, status=?, "
                         "fail_reason=? WHERE id = ?",
                         (x["mention"], x["cited_own_domain"], x.get("wrong"), x["citation_rank"],
                          json.dumps(newj, ensure_ascii=False), status, reason, a["id"]))
            conn.execute("DELETE FROM citation WHERE record_uid = ?", (a["record_uid"],))
            for c in x["citations"]:
                conn.execute("INSERT INTO citation (record_uid, seq, url, domain1, title, category, kind) VALUES (?,?,?,?,?,?,?)",
                             (a["record_uid"], c["seq"], c["url"], c["domain1"], c["title"], c["category"], c["kind"]))
            from . import db
            db.audit(conn, by, "改记录", a["record_uid"],
                     f"按客户配置 {newj.get('client_config')} 重判：运营主体 {oldj.get('operator')} → {newj.get('operator')}；"
                     f"说错 {a['wrong']} → {x.get('wrong')}；状态 {a['status']} → {status}")
        out.append({"platform": a["platform"], "qid": a["qid"], "repeat_seq": a["repeat_seq"],
                    "operator": f"{oldj.get('operator')} → {newj.get('operator')}",
                    "wrong": f"{a['wrong']} → {x.get('wrong')}", "status": f"{a['status']} → {status}",
                    "cite_post": newj.get("cite_post"), "n_annot": newj.get("n_cite_annot"),
                    "n_search": newj.get("n_cite_search")})
    return out


# ---------- 当日汇总（文本／CSV，不做网页）----------

def _usage_of(path: str, sha: str) -> tuple[dict, bool]:
    try:
        b = Path(path).read_bytes()
    except OSError:
        return {}, False
    ok = hashlib.sha256(b).hexdigest() == sha
    try:
        return (json.loads(b).get("usage") or {}), ok
    except ValueError:
        return {}, ok


def _judge_cols(js) -> dict:
    j = json.loads(js) if js else {}
    return {"引用知乎帖": j.get("cite_post", ""), "引用知乎帖类别": "、".join(j.get("cite_post_kinds") or []),
            "引用名次所在类别": j.get("citation_rank_kind") or "",
            "电话": j.get("phone", ""), "其他号码": j.get("phone_other", ""),
            "运营主体": j.get("operator", ""),
            "运营主体错写法": "、".join(j.get("operator_wrong_forms") or []),
            "运营主体待核实写法": "、".join(j.get("operator_pending_forms") or []),
            "运营主体省前缀写法": "、".join(j.get("operator_ok_omit_prefix") or []),
            "竞品（已核实，家数）": len(j.get("competitors") or []) if j else "",
            "竞品（待核实，个数）": len(j.get("competitors_pending") or []) if j else "",
            "引用取自": j.get("citation_source", ""),
            "判定所用客户配置": ((j.get("client_config") or {}).get("version") or "") +
                          (" " + (j.get("client_config") or {}).get("sha256", "")[:8] if (j.get("client_config") or {}).get("sha256") else ""),
            "是否重判": "是" if j.get("rejudged") else ""}


def summary_rows(conn, run_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT a.*, e.path AS ev_path, e.sha256 AS ev_sha FROM answer a LEFT JOIN evidence_file e ON e.id = a.evidence_id "
        "WHERE a.run_id = ? ORDER BY a.platform, a.qid, a.repeat_seq", (run_id,)).fetchall()
    out = []
    for a in rows:
        cits = conn.execute("SELECT domain1, kind FROM citation WHERE record_uid = ? ORDER BY seq", (a["record_uid"],)).fetchall()
        doms = {"角标引用": [], "搜索来源": []}
        for c in cits:
            k = c["kind"] or "角标引用"
            if c["domain1"] not in doms.setdefault(k, []):
                doms[k].append(c["domain1"])
        u, ok = _usage_of(a["ev_path"], a["ev_sha"]) if a["ev_path"] else ({}, None)
        n = adapter(a["platform"])["norm"](u) if u else {}
        out.append({
            "平台": a["platform"], "题号": a["qid"], "第几次": a["repeat_seq"], "状态": a["status"],
            "提到": "" if a["mention"] is None else a["mention"],
            "引用自有（任一类）": "" if a["cited_own_domain"] is None else a["cited_own_domain"],
            "引用名次": a["citation_rank"] or "", "说错": "" if a["wrong"] is None else a["wrong"],
            "角标引用条数": sum(1 for c in cits if (c["kind"] or "角标引用") == "角标引用"),
            "角标引用一级域名（去重，前 5）": " ".join(doms["角标引用"][:5]),
            "搜索来源条数": sum(1 for c in cits if c["kind"] == "搜索来源"),
            "搜索来源一级域名（去重，前 5）": " ".join(doms["搜索来源"][:5]),
            "输入tokens（缓存未命中）": n.get("miss", ""), "输入tokens（缓存命中）": n.get("hit", ""),
            "输出tokens": n.get("out", ""), "合计tokens": n.get("total", ""),
            "原文sha256校验": {True: "一致", False: "不一致", None: ""}[ok],
            "原因／备注": a["fail_reason"] or "",
            **_judge_cols(a["judge"]),
        })
    return out


# 单价不再写在代码里：见 config/daily-plan.json 的 prices（来源链接、核实时间在同一处），由 daily.call_cost 计算。


def adapter(platform: str) -> dict:
    if platform == "deepseek":
        return {"call": ds.call, "parse": ds.parse, "model": ds.MODEL, "norm": ds.norm_usage, "build": ds.build_request,
                "url": ds.URL}
    if platform == "hunyuan":
        from .collectors import chat_compat as cc
        pp = cc.params(platform)
        return {"call": cc.make_caller(platform), "parse": cc.parse, "model": pp["model"], "norm": cc.norm_usage,
                "web_on": "开" if pp["web_search"] else "关",
                "build": lambda q, h=None, _p=platform: cc.build_request(_p, q, h), "url": cc.PLATFORMS[platform]["url"]}
    if platform in ra.PLATFORMS:
        return {"call": ra.make_caller(platform), "parse": ra.parse, "model": ra.params(platform)["model"],
                "norm": ra.norm_usage, "build": lambda q, h=None, _p=platform: ra.build_request(_p, q, h),
                "url": ra.PLATFORMS[platform]["url"]}
    raise err("E_PLATFORM_DISABLED", 423, f"{platform} 未接采集器（本期：deepseek、kimi、dashscope、hunyuan）")


def is_peak(iso: str) -> bool:
    from datetime import datetime
    dt = datetime.fromisoformat(iso).astimezone(config.TZ)
    return dt.weekday() < 5 and (9 <= dt.hour < 12 or 14 <= dt.hour < 18)


def cost_estimate(conn, run_id: int) -> dict:
    """按平台分开累计 token 和花费（单价取 config/daily-plan.json，见 daily.call_cost）。"""
    from . import daily
    plan = daily.load_plan()
    out_all = {}
    rows = conn.execute("SELECT a.platform, a.asked_at, e.path, e.sha256 FROM answer a "
                        "JOIN evidence_file e ON e.id = a.evidence_id WHERE a.run_id = ? ORDER BY a.platform",
                        (run_id,)).fetchall()
    for r in rows:
        ad = adapter(r["platform"])
        pr = (plan.get("prices") or {}).get(r["platform"])
        tot = out_all.setdefault(r["platform"], {"n": 0, "hit": 0, "miss": 0, "out": 0, "reasoning": 0, "searches": 0,
                                                 "yuan": 0.0, "search_yuan": 0.0 if pr else None,
                                                 "price": f"官网价，核实于 {pr['verified']}" if pr else "未核实"})
        u, _ = _usage_of(r["path"], r["sha256"])
        n = ad["norm"](u)
        try:
            ns = ad["parse"](Path(r["path"]).read_bytes())["n_search_calls"]
        except Exception:
            ns = 0
        tot["n"] += 1
        tot["hit"] += n["hit"]; tot["miss"] += n["miss"]; tot["out"] += n["out"]
        tot["reasoning"] += n.get("reasoning", 0); tot["searches"] += ns
        if pr is None:
            tot["yuan"] = None
        elif tot["yuan"] is not None:
            tot["yuan"] += daily.call_cost(r["platform"], n, 0, r["asked_at"], plan)
            tot["search_yuan"] += ns * float(pr.get("search_per_call") or 0)
    for tot in out_all.values():
        if tot["yuan"] is not None:
            tot["yuan"] = round(tot["yuan"], 6)
        if tot["search_yuan"] is not None:
            tot["search_yuan"] = round(tot["search_yuan"], 6)
    return out_all
