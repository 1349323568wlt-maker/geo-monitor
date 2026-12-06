"""每日自动采集：计划、单价、日上限、日报、周报。

- 计划与单价都在 config/daily-plan.json（GM001_DAILY_PLAN 可另指），不写死在代码里。
- 花费：每笔按响应 usage × 计划里的官网单价，加搜索次数 × 每次搜索价，逐笔累计（按 asked_at 的上海日期算「当天」）。
- 日上限：每调一笔之前，若「当天已花 + 下一笔估计」会超过该家上限，这一家当天剩下的任务都不调，
  任务记「失败」，原因「失败（日上限）…」，不写 0；其他家照跑。下一笔估计＝当天该家单笔最高花费；当天还没有记录时按计划里的估算口径。
- 日报写到 GM001_HOME/reports/。
"""

import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path

from . import config


def plan_path() -> Path:
    return Path(os.environ.get("GM001_DAILY_PLAN") or (config.REPO_ROOT / "config" / "daily-plan.json"))


CAP_CODE = "daily_cap"   # 02 第 228、898 行：日上限失败原因代码；日报按它计数（旧前缀「失败（日上限）」仍认）


def is_cap_fail(last_error: str | None) -> bool:
    le = last_error or ""
    return le.startswith(CAP_CODE + "：") or le.startswith("失败（日上限）")


def skipped_platforms(plan: dict | None = None) -> list[tuple[str, str]]:
    """Platforms disabled in the plan: the report shows skip_reason; they are not counted as failures or as zeros."""
    plan = plan or load_plan()
    return [(k, v.get("skip_reason") or "未跑") for k, v in plan["platforms"].items() if not v.get("enabled")]


def load_plan() -> dict:
    return json.loads(plan_path().read_text(encoding="utf-8"))


def validate_plan(plan: dict) -> dict:
    """Validate the plan file at start. Returns {platform: [errors…]} for enabled platforms with problems.
    A platform with errors is skipped this run (with an error message); other platforms still run.
    Missing list prices are not treated as zero (that would prevent the daily cap from ever triggering)."""
    from . import collect
    from .collectors import responses_api as ra
    errs = {}
    for k, v in (plan.get("platforms") or {}).items():
        if not v.get("enabled"):
            continue
        e = []
        for f in ("model", "repeats", "daily_cap_yuan"):
            if v.get(f) in (None, ""):
                e.append(f"platforms.{k}.{f} 缺失")
        if v.get("repeats") not in (None, "") and not (isinstance(v["repeats"], int) and v["repeats"] >= 1):
            e.append("repeats 须为 ≥1 的整数")
        if v.get("daily_cap_yuan") not in (None, "") and not (isinstance(v["daily_cap_yuan"], (int, float)) and v["daily_cap_yuan"] > 0):
            e.append("daily_cap_yuan 须为 >0 的数字")
        pr = (plan.get("prices") or {}).get(k)
        if not pr:
            e.append(f"prices.{k} 单价缺失（没有单价，日上限不会触发）")
        else:
            for f in ("hit", "miss", "out"):
                if not isinstance(pr.get(f), (int, float)) or isinstance(pr.get(f), bool):
                    e.append(f"prices.{k}.{f} 缺失或不是数字")
            try:
                ad = collect.adapter(k)
            except Exception:
                ad = {}
            searching = (k in ra.PLATFORMS) or ad.get("web_on") == "开"
            sp = pr.get("search_per_call")
            if searching and k != "deepseek" and not (isinstance(sp, (int, float)) and sp > 0):
                e.append(f"prices.{k}.search_per_call 缺失或为 0，但该平台开着联网搜索，搜索费会少算")
        if e:
            errs[k] = e
    return errs


def uid_precheck(conn, plan: dict, day: str, ps_version: str, qids: list[str], skip=()) -> dict:
    """dry-run 用：按计划算当天 daily_api 每个任务将要用的 record_uid，看库里有没有已被别的记录占用（调用前撞号预检的预演）。
    返回 {平台: [(题号, 第几次), …]}（只列相撞的）。"""
    from . import platforms, records
    node = config.node_id()
    out = {}
    for k, v in plan["platforms"].items():
        if not v.get("enabled") or k in skip:
            continue
        hit = []
        for q in qids:
            for rep in range(1, int(v["repeats"]) + 1):
                uid = records.record_uid("api", platforms.code_of(k), ps_version, q, rep, day, node, "")
                if conn.execute("SELECT 1 FROM answer WHERE record_uid = ?", (uid,)).fetchone():
                    hit.append((q, rep))
        out[k] = hit
    return out


def followup_map(ps_version: str, plan: dict | None = None) -> dict:
    """追问类题接哪一题：{追问题号: 上文题号}，按题库版本取（复核 S2-1）。"""
    plan = plan or load_plan()
    return dict(((plan.get("followups") or {}).get(ps_version)) or {})


def _is_peak(asked_at: str, peak: dict) -> bool:
    dt = datetime.fromisoformat(asked_at).astimezone(config.TZ)
    return dt.weekday() in peak.get("weekdays", []) and any(a <= dt.hour < b for a, b in peak.get("hours", []))


def call_cost(platform: str, norm: dict, n_search: int, asked_at: str, plan: dict | None = None) -> float | None:
    """一笔的花费（元）。单价缺失返回 None。"""
    plan = plan or load_plan()
    p = (plan.get("prices") or {}).get(platform)
    if not p:
        return None
    q = p["peak"] if p.get("peak") and asked_at and _is_peak(asked_at, p["peak"]) else p
    tok = (norm.get("hit", 0) * q["hit"] + norm.get("miss", 0) * q["miss"] + norm.get("out", 0) * q["out"]) / 1e6
    return tok + n_search * float(p.get("search_per_call") or 0)


def record_costs(conn, platform: str, day: str, plan: dict | None = None) -> list[float]:
    """某平台某天（上海日期）每笔花费列表（只算有原文的记录）。"""
    from .collect import adapter, _usage_of, platform_note
    plan = plan or load_plan()
    rows = conn.execute("SELECT a.asked_at, e.path, e.sha256 FROM answer a JOIN evidence_file e ON e.id = a.evidence_id "
                        "WHERE a.platform = ? AND substr(a.asked_at, 1, 10) = ?", (platform, day)).fetchall()
    ad = adapter(platform)
    out = []
    for r in rows:
        u, _ = _usage_of(r["path"], r["sha256"])
        try:
            ns = ad["parse"](Path(r["path"]).read_bytes())["n_search_calls"]
        except Exception:
            ns = 0
        c = call_cost(platform, ad["norm"](u), ns, r["asked_at"], plan)
        if c is not None:
            out.append(c)
    return out


def estimate_next(platform: str, costs: list[float], plan: dict, asked_at: str) -> float:
    if costs:
        return max(costs)
    e = plan.get("estimate_per_call") or {}
    return call_cost(platform, {"hit": 0, "miss": e.get("input_tokens", 3000), "out": e.get("output_tokens", 1000)},
                     e.get("searches", 1), asked_at, plan) or 0.0


class CapGuard:
    """collect_run 在每笔调用前问 allow()；调用后 add(cost)。"""

    def __init__(self, conn, platform: str, cap: float, plan: dict | None = None, day: str | None = None):
        self.plan = plan or load_plan()
        self.platform, self.cap = platform, float(cap)
        self.day = day or config.now_iso()[:10]
        self.costs = record_costs(conn, platform, self.day, self.plan)

    @property
    def spent(self) -> float:
        return sum(self.costs)

    def allow(self) -> tuple[bool, str]:
        nxt = estimate_next(self.platform, self.costs, self.plan, config.now_iso())
        if self.spent + nxt > self.cap:
            return False, (f"{CAP_CODE}：失败（日上限）：{self.day} {self.platform} 已花 {self.spent:.4f} 元，下一笔估 {nxt:.4f} 元，"
                           f"会超过日上限 {self.cap:.2f} 元，当天剩余任务不调")
        return True, ""

    def add(self, cost: float | None) -> None:
        if cost is not None:
            self.costs.append(cost)


# ---------- 日报／周报 ----------

def _rows(conn, where: str, args: tuple):
    return conn.execute("SELECT a.*, e.path AS ev_path, e.sha256 AS ev_sha FROM answer a LEFT JOIN evidence_file e "
                        f"ON e.id = a.evidence_id WHERE {where}", args).fetchall()


def consistency(rows) -> dict:
    """同一题多次采样里「提到品牌」是否一致：按 (平台, 题号) 分组，只看「成功」记录（02 第 435 行：待人工核不进）；≥2 次才可比。"""
    groups = {}
    for r in rows:
        if r["status"] == "成功" and r["mention"] is not None:
            groups.setdefault((r["platform"], r["qid"]), []).append(r["mention"])
    out = {}
    for (p, q), ms in groups.items():
        d = out.setdefault(p, {"comparable": 0, "consistent": 0, "inconsistent_qids": []})
        if len(ms) >= 2:
            d["comparable"] += 1
            if len(set(ms)) == 1:
                d["consistent"] += 1
            else:
                d["inconsistent_qids"].append(f"{q}({''.join(str(m) for m in ms)})")
    return out


def _no_volatility(plat: str, plan: dict) -> bool:
    """每天只采 1 次的平台（本期 Kimi）不参与波动计算（02 第 437 行）。"""
    return int(((plan.get("platforms") or {}).get(plat) or {}).get("repeats") or 1) < 2


def week_volatility(rows, plan: dict) -> dict:
    """02 第 434–440 行：题日一致率＝众数占比；mention 为空、失败、待补、取消不计入 n；n＜2 标「有效次数不足」；
    平台周一致率＝有效题日一致率的算术平均；全题库周一致率＝所有参与平台的有效格子均值，另报各平台等权均值；波动率＝1−一致率。"""
    from collections import Counter
    cells = {}
    for r in rows:
        if r["status"] == "成功" and r["mention"] in (0, 1):
            cells.setdefault((r["platform"], r["qid"], (r["asked_at"] or "")[:10]), []).append(r["mention"])
    per = {}
    for (p, q, d), ms in sorted(cells.items()):
        e = per.setdefault(p, {"rates": [], "short": 0, "excluded": _no_volatility(p, plan)})
        if e["excluded"]:
            continue
        if len(ms) < 2:
            e["short"] += 1
        else:
            e["rates"].append(max(Counter(ms).values()) / len(ms))
    allr = [x for e in per.values() if not e["excluded"] for x in e["rates"]]
    plat_means = [sum(e["rates"]) / len(e["rates"]) for e in per.values() if not e["excluded"] and e["rates"]]
    return {"per": per,
            "overall": (sum(allr) / len(allr)) if allr else None,
            "overall_equal_weight": (sum(plat_means) / len(plat_means)) if plat_means else None}


def _vol_text(e: dict | None, plat: str, plan: dict) -> str:
    if _no_volatility(plat, plan):
        return "不参与波动计算（本期每天 1 次采样）"
    if not e or not e["rates"]:
        return "无有效样本" + (f"（有效次数不足的题日 {e['short']} 个）" if e and e["short"] else "")
    m = sum(e["rates"]) / len(e["rates"])
    return (f"周一致率 {m:.3f}（有效题日 {len(e['rates'])}），波动率 {1 - m:.3f}"
            + (f"；有效次数不足的题日 {e['short']} 个" if e["short"] else ""))


def run_report(conn, run_id: int, plan: dict | None = None) -> str:
    from .collect import adapter, _usage_of, platform_note
    plan = plan or load_plan()
    run = conn.execute("SELECT r.*, p.version FROM run r JOIN prompt_set p ON p.id = r.prompt_set_id WHERE r.id = ?",
                       (run_id,)).fetchone()
    lines = [f"GM-001 日报（{config.db_label()}） run {run_id} {run['run_type']} {run['run_date']} 题库 {run['version']} "
             f"节点 {run['node_id']}  生成于 {config.now_iso()}"]
    rows = _rows(conn, "a.run_id = ?", (run_id,))
    tasks = conn.execute("SELECT platform, state, last_error, cancel_reason FROM task WHERE run_id = ?", (run_id,)).fetchall()
    cons = consistency(rows)
    for plat in sorted({t["platform"] for t in tasks}):
        pt = [t for t in tasks if t["platform"] == plat]
        pr = [r for r in rows if r["platform"] == plat]
        cost, n_cost = 0.0, 0
        for r in pr:
            if not r["ev_path"]:
                continue
            u, _ = _usage_of(r["ev_path"], r["ev_sha"])
            try:
                ns = adapter(plat)["parse"](Path(r["ev_path"]).read_bytes())["n_search_calls"]
            except Exception:
                ns = 0
            c = call_cost(plat, adapter(plat)["norm"](u), ns, r["asked_at"], plan)
            if c is not None:
                cost += c
                n_cost += 1
        cap_fail = sum(1 for t in pt if t["state"] == "失败" and is_cap_fail(t["last_error"]))
        other_task_fail = sum(1 for t in pt if t["state"] == "失败") - cap_fail - sum(1 for r in pr if r["failed"])
        c = cons.get(plat, {"comparable": 0, "consistent": 0, "inconsistent_qids": []})
        lines.append(
            f"{plat}：任务 {len(pt)}（完成 {sum(1 for t in pt if t['state'] == '完成')}，失败 {sum(1 for t in pt if t['state'] == '失败')}，"
            f"取消 {sum(1 for t in pt if t['state'] == '取消')}，未跑 {sum(1 for t in pt if t['state'] == 'pending')}）；"
            f"记录 {len(pr)}：成功 {sum(1 for r in pr if r['status'] == '成功')}、待人工核 {sum(1 for r in pr if r['status'] == '待人工核')}、"
            f"失败 {sum(1 for r in pr if r['failed'])}；失败（日上限）{cap_fail}；无记录的任务失败（异常／stale）{max(other_task_fail, 0)}；"
            f"花费 ≈ {cost:.4f} 元（{n_cost} 笔，含搜索费）；"
            + ("提到品牌一致性：不参与波动计算（本期每天 1 次采样，不报 0）" if run["run_type"] == "daily_api" and _no_volatility(plat, plan) else
               f"提到品牌一致性：可比 {c['comparable']} 题，三次一致 {c['consistent']} 题"
               + (f"，不一致 {'、'.join(c['inconsistent_qids'])}" if c["inconsistent_qids"] else "")))
        note = platform_note(plat)
        if note:
            lines[-1] += f"；{note}"
        circuit = sum(1 for t in pt if t["state"] == "失败" and (t["last_error"] or "").startswith("失败（连续4xx熔断）"))
        if circuit:
            lines[-1] += f"；失败（连续4xx熔断）{circuit}"
    for plat, reason in skipped_platforms(plan):
        if plat not in {t["platform"] for t in tasks}:
            lines.append(f"{plat}：{reason}；不记失败、不记 0")
    return "\n".join(lines) + "\n"


def weekly_report(conn, end: str, plan: dict | None = None) -> str:
    """按周汇总：end 往前 7 天（含 end），只看 daily_api 批次。"""
    plan = plan or load_plan()
    d_end = date.fromisoformat(end)
    d0 = (d_end - timedelta(days=6)).isoformat()
    runs_ = conn.execute("SELECT id, run_date FROM run WHERE run_type = 'daily_api' AND run_date BETWEEN ? AND ? "
                         "ORDER BY run_date", (d0, end)).fetchall()
    lines = [f"GM-001 周报（{config.db_label()}） {d0} ～ {end}；daily_api 批次 {len(runs_)} 个：" +
             "、".join(f"{r['run_date']}(run {r['id']})" for r in runs_)]
    if not runs_:
        return lines[0] + "\n（无正式批次）\n"
    ids = tuple(r["id"] for r in runs_)
    q = ",".join("?" * len(ids))
    rows = _rows(conn, f"a.run_id IN ({q})", ids)
    tasks = conn.execute(f"SELECT platform, state, last_error FROM task WHERE run_id IN ({q})", ids).fetchall()
    vol = week_volatility(rows, plan)
    for plat in sorted({t["platform"] for t in tasks}):
        pr = [r for r in rows if r["platform"] == plat]
        ok = [r for r in pr if r["status"] in ("成功", "待人工核")]
        costs = 0.0
        for d in sorted({(r["asked_at"] or "")[:10] for r in pr}):
            costs += sum(record_costs_filtered(conn, plat, d, ids, plan))
        line = (f"{plat}：记录 {len(pr)}，有效 {len(ok)}，提到 {sum(1 for r in ok if r['mention'] == 1)}，"
                f"说错=1 {sum(1 for r in ok if r['wrong'] == 1)}，失败 {sum(1 for r in pr if r['failed'])}，"
                f"日上限失败 {sum(1 for t in tasks if t['platform'] == plat and is_cap_fail(t['last_error']))}，"
                f"花费 ≈ {costs:.4f} 元；提到品牌一致性：{_vol_text(vol['per'].get(plat), plat, plan)}")
        from .collect import platform_note
        if platform_note(plat):
            line += f"；{platform_note(plat)}"
        lines.append(line)
    if vol["overall"] is None:
        lines.append("全题库周一致率：无有效样本（Kimi 不参与；n＜2 的题日不算）；不报 0")
    else:
        lines.append(f"全题库周一致率 {vol['overall']:.3f}（波动率 {1 - vol['overall']:.3f}；所有参与平台的有效「平台×题×日」格子均值，不含 Kimi）；"
                     f"各平台周一致率等权平均 {vol['overall_equal_weight']:.3f}（波动率 {1 - vol['overall_equal_weight']:.3f}）")
    for plat, reason in skipped_platforms(plan):
        if plat not in {t["platform"] for t in tasks}:
            lines.append(f"{plat}：{reason}；不记失败、不记 0")
    return "\n".join(lines) + "\n"


def record_costs_filtered(conn, platform, day, run_ids, plan):
    from .collect import adapter, _usage_of
    q = ",".join("?" * len(run_ids))
    rows = conn.execute(f"SELECT a.asked_at, e.path, e.sha256 FROM answer a JOIN evidence_file e ON e.id = a.evidence_id "
                        f"WHERE a.platform = ? AND substr(a.asked_at, 1, 10) = ? AND a.run_id IN ({q})",
                        (platform, day, *run_ids)).fetchall()
    out = []
    for r in rows:
        u, _ = _usage_of(r["path"], r["sha256"])
        try:
            ns = adapter(platform)["parse"](Path(r["path"]).read_bytes())["n_search_calls"]
        except Exception:
            ns = 0
        c = call_cost(platform, adapter(platform)["norm"](u), ns, r["asked_at"], plan)
        if c is not None:
            out.append(c)
    return out
