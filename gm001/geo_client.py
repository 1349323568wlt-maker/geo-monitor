"""Load a client fact file (JSON), a competitor word list, and a question-bank file, then judge an answer.

Matching rules are driven by the client config, not by hard-coded names:
- Aliases: strength 强/strong → strong; 弱/weak → weak; other values are skipped (recorded in skipped_aliases).
- Mention: a formal name or strong alias counts as a mention. A weak alias alone does not.
  A weak alias in the same paragraph as the configured region_word counts as a mention but is flagged for human review.
- Citation of "our post": yes if a URL, post id, or the exact title appears; uncertain if the answer only names the host site (for example Zhihu) or cites another page on that host; otherwise no.
- Phone: only the number in phone.correct is accepted; any other number is an error. The judge reports presence/absence, and does not copy other numbers into reports.
- Operator (legal entity): names listed as incorrect count as errors; names listed as pending are flagged for review.
"""

import hashlib
import json
import re
from pathlib import Path

from . import clients, config, db
from .errors import err


def sha256_file(p) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def load_client_config(path) -> dict:
    p = Path(path)
    try:
        j = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise err("E_PARSE", 422, f"客户配置读不了：{type(e).__name__}")
    fn = j.get("formal_name") or {}
    name = (fn.get("value") if isinstance(fn, dict) else fn) or ""
    if not name.strip():
        raise err("E_PARSE", 422, "客户配置缺 formal_name.value")
    aliases, skipped = [], []
    for a in j.get("aliases") or []:
        t = (a.get("name") or a.get("text") or "").strip()
        s = a.get("strength")
        if not t:
            continue
        if s in ("强", "strong") or a.get("weak") is False:
            aliases.append({"text": t, "weak": False})
        elif s in ("弱", "weak") or a.get("weak") is True:
            aliases.append({"text": t, "weak": True})
        else:
            skipped.append({"text": t, "strength": s})
    op = j.get("operator") or {}
    wrong_ops, pending_ops = [], []
    ok_ops = []
    for v in op.get("incorrect_or_variant_forms") or []:
        jd = str(v.get("judgment") or "")
        # 23:18 版起有 judgment 字段：含「不计错」→ 待核实；以「对」开头（v1.1「对（省略地域前缀）」）→ 不计错；其余 → 错
        target = pending_ops if "不计错" in jd else (ok_ops if jd.startswith("对") else wrong_ops)
        for t in [v.get("name")] + list(v.get("also") or []):
            if t and t.strip():
                target.append(t.strip())
    wrong_ops, pending_ops, ok_ops = (list(dict.fromkeys(x)) for x in (wrong_ops, pending_ops, ok_ops))
    match = op.get("match") if isinstance(op.get("match"), dict) else None
    post = j.get("our_post") or {}
    ph = j.get("phone") or {}
    web = j.get("official_website") or {}
    own = []
    if web.get("status") == "已核实" and web.get("value"):
        from .domains import domain1
        d = domain1(web["value"]).value
        if d:
            own.append(d)
    alias_rule = j.get("alias_rule") if isinstance(j.get("alias_rule"), dict) else {}
    region_word = (alias_rule.get("region_word") or j.get("region_word") or "").strip()
    regional_prefix = ""
    if match and match.get("regional_prefix"):
        regional_prefix = str(match.get("regional_prefix") or "")
    elif j.get("regional_prefix"):
        regional_prefix = str(j.get("regional_prefix") or "")
    return {
        "name": name.strip(), "aliases": aliases, "own_domains": own,
        "rules": {
            "mode": "geo-client-config",
            "title": j.get("title"),
            "skipped_aliases": skipped,
            "region_word": region_word,
            "regional_prefix": regional_prefix,
            "operator_correct": op.get("correct_name"),
            "operator_wrong": wrong_ops,
            "operator_pending": pending_ops,
            "operator_ok_variants": ok_ops,
            "operator_rule": op.get("judgment_rule"),
            # If operator.match is present, judge by exact full-string match in judgment_order; do not use the older «strip regional prefix then compare» path.
            "operator_match": _load_match(match) if match else None,
            "config_version": j.get("version") or (j.get("title") or "").rsplit(" ", 1)[-1],
            "phone_correct": ph.get("correct"),
            "post": {"url": post.get("url"), "post_id": str(post.get("post_id") or ""), "title": post.get("title"),
                     "platform": post.get("platform")},
            "official_website_status": web.get("status"),
        },
    }


def _load_match(m: dict) -> dict:
    """operator.match → 有序的整串全等表。顺序固定：correct_exact → correct_omit_prefix_exact → pending_former_exact；
    其余写法判错。判定词取配置里的值（如「对」「对（省略地域前缀）」「待核实，不计错」）。"""
    order = []
    for key, kind in (("correct_exact", "对"), ("correct_omit_prefix_exact", "对省前缀"),
                      ("pending_former_exact", "待核实")):
        tab = m.get(key) or {}
        if isinstance(tab, list):
            tab = {x: kind for x in tab}
        order.append({"key": key, "kind": kind, "names": {str(k).strip(): str(v) for k, v in tab.items() if str(k).strip()}})
    return {"regional_prefix": m.get("regional_prefix") or "", "order": order,
            "judgment_order": m.get("judgment_order") or []}


def import_client_config(conn, path, competitors_path=None, by="cli") -> dict:
    c = load_client_config(path)
    sha = sha256_file(path)
    c["rules"]["source"] = {"file": Path(path).name, "sha256": sha}
    if competitors_path:
        tab = load_competitor_table(competitors_path)
        c["rules"]["competitors"] = [x["name"] for x in tab["verified"]]
        c["rules"]["competitor_table"] = tab
        c["rules"]["competitors_source"] = {"file": Path(competitors_path).name, "sha256": sha256_file(competitors_path)}
    with conn:
        conn.execute(
            "INSERT INTO client (name, aliases, own_domains, prompt_set_id, rules) VALUES (?,?,?,NULL,?) "
            "ON CONFLICT(name) DO UPDATE SET aliases=excluded.aliases, own_domains=excluded.own_domains, rules=excluded.rules",
            (c["name"], json.dumps(c["aliases"], ensure_ascii=False), json.dumps(c["own_domains"]),
             json.dumps(c["rules"], ensure_ascii=False)))
        cid = conn.execute("SELECT id FROM client WHERE name = ?", (c["name"],)).fetchone()[0]
        db.audit(conn, by, "改配置", str(path), f"导入 GEO 客户配置 {c['name']} sha256={sha}")
    return {"client_id": cid, "name": c["name"], "n_strong": sum(1 for a in c["aliases"] if not a["weak"]),
            "n_weak": sum(1 for a in c["aliases"] if a["weak"]), "skipped_aliases": c["rules"]["skipped_aliases"],
            "own_domains": c["own_domains"], "sha256": sha,
            "n_competitors": len(c["rules"].get("competitors") or []),
            "n_competitor_shorts": sum(len(x["shorts"]) for x in (c["rules"].get("competitor_table") or {}).get("verified", [])),
            "n_competitor_pending": len((c["rules"].get("competitor_table") or {}).get("pending", [])),
            "operator_wrong": c["rules"]["operator_wrong"], "operator_pending": c["rules"]["operator_pending"],
            "competitors_sha256": (c["rules"].get("competitors_source") or {}).get("sha256")}


def load_competitor_table(path) -> dict:
    """竞品词表.md：第 1 表（已核实）按表头找「名称」「级别」「别名／简称」列（多出来的列忽略）；
    「别名／简称」里写「简称匹配：X（…」的，X 作为该家的简称；第 2 表（待核实，仅见 AI 回答）只取名称。"""
    verified, pending = [], []
    sec, cols = None, None
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            sec = "1" if line.startswith("## 1.") else ("2" if line.startswith("## 2.") else None)
            cols = None
            continue
        if sec is None or not line.startswith("|"):
            continue
        cells = [x.strip() for x in line.strip().strip("|").split("|")]
        if cols is None:
            cols = {}
            for i, h in enumerate(cells):
                if h.startswith("名称"):
                    cols["name"] = i
                elif h == "级别":
                    cols["level"] = i
                elif h.startswith("别名"):
                    cols["alias"] = i
            continue
        if set(cells[0]) <= set("-: ") or "name" not in cols or cols["name"] >= len(cells):
            continue
        name = cells[cols["name"]]
        if not name:
            continue
        if sec == "2":
            pending.append(name)
            continue
        al = cells[cols["alias"]] if "alias" in cols and cols["alias"] < len(cells) else ""
        shorts = [m.strip() for m in re.findall(r"简称匹配[:：]\s*([^（(；;，,]+)", al)]
        level = cells[cols["level"]] if "level" in cols and cols["level"] < len(cells) else ""
        verified.append({"name": name, "level": level, "shorts": shorts})
    return {"verified": verified, "pending": pending}


def load_competitors(path) -> list[str]:
    return [c["name"] for c in load_competitor_table(path)["verified"]]


# 复核 L-2：先全角转半角；区号可被括号包住；区号与号码之间允许多个空格／连字符
_PHONE = re.compile(r"(?<!\d)(?:\(?0\d{2,3}\)?[\s\-—–]*\d{7,8}|1[3-9]\d{9}|400[\s\-]*\d{3}[\s\-]*\d{4})(?!\d)")


def _half(s: str) -> str:
    """全角数字、括号、连字符转半角。"""
    return s.translate({**{0xFF10 + i: 0x30 + i for i in range(10)}, 0xFF08: 0x28, 0xFF09: 0x29, 0xFF0D: 0x2D})
_PARA = re.compile(r"\n\s*\n")


def judge(text: str, cite_urls: list[str], client: dict, competitors: list[str] | None = None) -> dict:
    r = client["rules"]
    t = clients.norm(text)
    strong = [client["name"]] + [a["text"] for a in client["aliases"] if not a["weak"]]
    weak = [a["text"] for a in client["aliases"] if a["weak"]]
    sh = [x for x in strong if clients.term_in(x, t)]
    wh = [x for x in weak if clients.term_in(x, t)]
    review = []
    if sh:
        mention = 1
    elif wh:
        region = clients.norm(r.get("region_word") or "")
        paras = [p for p in _PARA.split(t) if any(clients.term_in(w, p) for w in wh)]
        if region and any(region in p for p in paras):
            mention = 1
            review.append(f"只命中弱别名，靠「{r.get('region_word') or ''}」同段判提到")
        else:
            mention = 0
    else:
        mention = 0
    # 引用我方知乎帖
    post = r.get("post") or {}
    pid, purl, ptitle = post.get("post_id") or "", (post.get("url") or "").lower(), post.get("title") or ""
    # 主管 23:35 B：引用分两类——角标引用（正文带的）和搜索来源（搜索命中的全部来源）；帖子两类都算，但标明是哪一类
    cites = [c if isinstance(c, dict) else {"url": c, "kind": "角标引用"} for c in cite_urls]
    urls = [(c["url"] or "").lower() for c in cites]

    def hit(s):
        return bool((pid and pid in s) or (purl and purl in s) or (ptitle and clients.norm(ptitle) in clients.norm(s)))
    post_kinds = []
    for c, u in zip(cites, urls):
        if hit(u) and c.get("kind") not in post_kinds:
            post_kinds.append(c.get("kind"))
    if hit(text):
        post_kinds.append("正文提及（无链接）")
    if post_kinds:
        cite = "是"
    elif any("zhihu.com" in u for u in urls) or "知乎" in text:
        cite = "不确定"
        review.append("只泛提知乎或引用了知乎其他页，对不到本帖")
    else:
        cite = "否"
    # 电话
    std = _digits(r.get("phone_correct") or "")
    nums = {_digits(m) for m in _PHONE.findall(_half(text))}
    phone_std = bool(std) and std in nums
    phone_other = any(n != std for n in nums)
    # 运营主体（23:18 版口径）：只认现用名；列为「待核实，不计错」的写法记待核实；其他写法一律说错
    op = operator_check(text, r)
    op_wrong = op["wrong"]
    # 竞品：全称或「简称匹配」的简称出现即记该家；待核实名称另列
    tab = r.get("competitor_table")
    comp, comp_pending = [], []
    if tab:
        for c in tab.get("verified", []):
            if any(clients.norm(x) in t for x in [c["name"]] + list(c.get("shorts") or [])):
                comp.append(c["name"])
        comp_pending = [x for x in tab.get("pending", []) if clients.norm(x) in t]
    else:
        comp = [c for c in (competitors or []) if clients.norm(c) in t]
    wrong = 1 if (phone_other or op_wrong) else None   # 只自动查电话和运营主体；没查出错不等于全对，存空
    return {"mention": mention, "strong_hits": sh, "weak_hits": wh, "cite_post": cite, "cite_post_kinds": post_kinds,
            "operator_ok_omit_prefix": op.get("ok_omit_prefix") or [],
            "cited_own_domain": {"是": 1, "否": 0}.get(cite), "phone": "有标准号码" if phone_std else "无标准号码",
            "phone_other": "含其他号码" if phone_other else "不含其他号码", "operator_wrong_forms": op_wrong,
            "operator": op["verdict"], "operator_pending_forms": op["pending"],
            "wrong": wrong, "competitors": comp, "competitors_pending": comp_pending, "review": review}


_OP_STOP = "\\s，。；、,;：:（()）「」“”\"'《》【】\\[\\]|*`"


def operator_check(text: str, r: dict) -> dict:
    """Return verdict：未提运营主体／正确／待核实／说错；wrong and pending are matched strings (excluding the correct name).
    ① Look up incorrect and pending forms listed in the config. ② From the configured regional_prefix and the correct name, derive a short core token, collect 「…公司」 spans, and compare them with the correct and pending names (the configured regional_prefix is ignored when comparing). Anything else is an error."""
    if r.get("operator_match"):
        return _operator_match(clients.norm(text), r)
    t = clients.norm(text)
    correct = r.get("operator_correct") or ""
    pend = [clients.norm(x) for x in r.get("operator_pending") or []]
    wrong = [x for x in (r.get("operator_wrong") or []) if clients.norm(x) in t]
    pending = [x for x in (r.get("operator_pending") or []) if clients.norm(x) in t]
    has_correct = bool(correct) and clients.norm(correct) in t
    prefix = clients.norm(r.get("regional_prefix") or "")
    correct_n = clients.norm(correct) if correct else ""
    core = (correct_n[len(prefix):] if prefix and correct_n.startswith(prefix) else correct_n)[:3]
    if core:
        def _strip_prefix(s: str) -> str:
            if prefix and s.startswith(prefix):
                return s[len(prefix):]
            return s
        pre = f"(?:{re.escape(prefix)})?" if prefix else ""
        for m in re.finditer(rf"{pre}{re.escape(core)}[^{_OP_STOP}]{{0,20}}?(?:有限公司|公司)", t):
            s = m.group(0)
            if _strip_prefix(s) == _strip_prefix(correct_n):
                continue
            if any(_strip_prefix(s) == _strip_prefix(p) for p in pend):
                if s not in pending:
                    pending.append(s)
                continue
            if not any(clients.norm(w) == s or clients.norm(w) in s or s in clients.norm(w) for w in wrong):
                wrong.append(s)
    # A substring of the correct name is not an error after the regional prefix is stripped; pending forms are the only other exception.
    if wrong:
        verdict = "说错"
    elif pending:
        verdict = "待核实"
    elif has_correct:
        verdict = "正确"
    else:
        verdict = "未提运营主体"
    return {"verdict": verdict, "wrong": wrong, "pending": pending}


# ---------- 草稿题库 ----------
_QTYPE = {"追问": "追问类"}


def import_draft_prompts(conn, path, version: str, by="cli", expect_sha256: str | None = None) -> dict:
    """导入未冻结的草稿题库（只用于试跑，版本名带「草稿」）。题号、原文、问题类型逐字取自文件；
    prompt_set.sha256 存整个文件的 sha256（草稿没有冻结块）。同版本同 sha 重复导入幂等；同版本不同 sha 拒绝（要改请换版本名）。"""
    p = Path(path)
    raw = p.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    if expect_sha256 is not None:
        if sha != expect_sha256.strip().lower():
            raise err("E_SHA_MISMATCH", 409, f"题库文件 sha256 与期望值不符（实际 {sha}）")
    elif "草稿" not in version:
        raise err("E_BAD_ENUM", 422, "未给期望 sha256 时只能导入草稿题库（版本名须含「草稿」）")
    old = conn.execute("SELECT id, sha256 FROM prompt_set WHERE version = ?", (version,)).fetchone()
    if old:
        if old["sha256"] != sha:
            raise err("E_PROMPT_SET_EXISTS", 409, f"{version} 已用另一份文件导入过；题库改了请换版本名（如 {version}-2）")
        return {"prompt_set_id": old["id"], "version": version, "sha256": sha, "idempotent": True}
    items, cur = [], None
    for line in raw.decode("utf-8").splitlines():
        m = re.match(r"^####\s+([AQ]\d+)\s*$", line)
        if m:
            cur = {"qid": m.group(1)}
            items.append(cur)
            continue
        if cur is None:
            continue
        m = re.match(r"^-\s*(原文|问题类型)：(.*)$", line)
        if m:
            cur[m.group(1)] = m.group(2).strip()
    prompts = []
    for it in items:
        if not it.get("原文") or not it.get("问题类型"):
            raise err("E_PARSE", 422, f"{it['qid']} 缺原文或问题类型")
        raw_t = it["问题类型"]
        qt = "追问类" if raw_t.startswith("追问") else _QTYPE.get(raw_t, raw_t)  # 「追问（价格）」→ 追问类
        prompts.append((it["qid"], qt, it["原文"]))
    if not prompts:
        raise err("E_PARSE", 422, "草稿里没有找到题目（#### Qn）")
    with conn:
        cur = conn.execute("INSERT INTO prompt_set (version, sha256, source_path, imported_at, imported_by) VALUES (?,?,?,?,?)",
                           (version, sha, str(p), config.now_iso(), by))
        psid = cur.lastrowid
        for qid, qt, text in prompts:
            conn.execute("INSERT INTO prompt (prompt_set_id, qid, qtype, text, repeat_default, note) VALUES (?,?,?,?,1,?)",
                         (psid, qid, qt, text, "冻结版（sha256 已核）" if expect_sha256 else "草稿题库，未冻结"))
        db.audit(conn, by, "导入题库", str(p), f"{version} {len(prompts)} 题 sha256={sha}")
    return {"prompt_set_id": psid, "version": version, "sha256": sha, "n_prompts": len(prompts),
            "qids": [x[0] for x in prompts], "idempotent": False}


def _operator_match(t: str, r: dict) -> dict:
    """客户配置 v1.1 operator.match 口径（GEO 组 23:37；主管转 23:39）：
    从回答里抓出所有「[地域前缀]＋核心字号＋…公司」写法，每个写法按配置顺序做**整串全等**：
      1 correct_exact → 对；2 correct_omit_prefix_exact → 对（省略地域前缀）；3 pending_former_exact → 待核实；
      4 其余（字号、行业、组织形式任一不同）→ 错。
    不先去掉前缀再比（否则全称会被误判成省略前缀）。配置里另列的错误写法逐字出现也记错。
    整条回答：有错 → 说错；否则有待核实 → 待核实；否则有全称 → 对；否则有省前缀写法 → 对（省略地域前缀）；都没有 → 未提运营主体。"""
    m = r["operator_match"]
    order = m["order"]
    names_by = {o["kind"]: {clients.norm(k): v for k, v in o["names"].items()} for o in order}
    prefix = clients.norm(m.get("regional_prefix") or "")
    # 核心字号：取省前缀写法（或全称去掉配置里的地域前缀）的前 3 字，只用于在回答里抓候选写法，不用于判定
    base = next(iter(names_by.get("对省前缀") or {}), "") or next(iter(names_by.get("对") or {}), "")
    if prefix and base.startswith(prefix):
        base = base[len(prefix):]
    core = base[:3]
    found = {"对": [], "对省前缀": [], "待核实": [], "错": []}
    labels = {}
    if core:
        pre = f"(?:{re.escape(prefix)}(?:自治区)?)?" if prefix else ""
        for mm in re.finditer(rf"{pre}{re.escape(core)}[^{_OP_STOP}]{{0,20}}?(?:有限公司|公司)", t):
            cand = mm.group(0)
            kind = "错"
            for o in order:                      # 顺序不能换
                if cand in names_by[o["kind"]]:
                    kind = o["kind"]
                    labels[kind] = names_by[o["kind"]][cand]
                    break
            if cand not in found[kind]:
                found[kind].append(cand)
    known = set().union(*[set(v) for v in names_by.values()])
    for w in r.get("operator_wrong") or []:     # 配置列出的错误写法（含括号并列等抓不到的写法）
        nw = clients.norm(w)
        if nw in t and nw not in known and not any(nw in x or x in nw for x in found["错"]):
            found["错"].append(w)
    if found["错"]:
        verdict = "说错"
    elif found["待核实"]:
        verdict = "待核实"
    elif found["对"]:
        verdict = labels.get("对") or "对"
    elif found["对省前缀"]:
        verdict = labels.get("对省前缀") or "对（省略地域前缀）"
    else:
        verdict = "未提运营主体"
    return {"verdict": verdict, "wrong": found["错"], "pending": found["待核实"],
            "ok_full": found["对"], "ok_omit_prefix": found["对省前缀"]}
