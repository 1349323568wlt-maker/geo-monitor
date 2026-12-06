"""客户配置与名称匹配（主管 2026-12-05 22:10 裁定 N-S2）。

同 02 第 7.3.1 节（第 3 轮修改 22:17 版）。
- client 表：id、name*、aliases（JSON，每项 {"text": 别名, "weak": true/false}）、own_domains*（JSON，域名一级，可多个）、prompt_set_id。
- 本期不做接口，从 ~/gm001/config/clients.json 导入（路径可用 GM001_CLIENTS_FILE 覆盖）；改动记审计日志。
- 匹配：全角先转半角，不区分大小写；含拉丁字母的名称或别名按整词匹配（前后不得紧邻字母、数字或下划线）；
  纯汉字按子串。命中客户名或强别名 → 提到；只命中弱别名 → 「待人工核」。
  弱别名＝单字或通用词，强／弱由配置里的 weak 标记决定，程序不猜。
- citation.category = 自有：引用链接的域名一级在 own_domains 里。

clients.json 格式：
{"clients": [{"name": "客户全称", "aliases": [{"text": "简称", "weak": false}, {"text": "装饰", "weak": true}],
              "own_domains": ["example.com"], "prompt_set_version": "v1.1"}]}
（也接受主管裁定原话的写法 {"alias": "简称", "strength": "strong|weak"}，导入时统一存成上面的格式。）
"""

import json
import os
import re
from pathlib import Path

from . import config, db
from .domains import domain1
from .errors import err


def clients_file() -> Path:
    return Path(os.environ.get("GM001_CLIENTS_FILE", str(config.REPO_ROOT / "config" / "clients.json")))


def to_halfwidth(s: str) -> str:
    out = []
    for ch in s:
        o = ord(ch)
        if 0xFF01 <= o <= 0xFF5E:
            out.append(chr(o - 0xFEE0))
        elif o == 0x3000:
            out.append(" ")
        else:
            out.append(ch)
    return "".join(out)


def norm(s: str) -> str:
    return to_halfwidth(s or "").casefold()


_WORDCH = re.compile(r"[0-9a-z_]")
_HAS_LATIN = re.compile(r"[a-z]")


def term_in(term: str, text: str) -> bool:
    """text 应已 norm()。含拉丁字母的 term 按整词：前后都不得紧邻字母、数字或下划线；纯汉字按子串。"""
    t = norm(term)
    if not t:
        return False
    if not _HAS_LATIN.search(t):
        return t in text
    start = 0
    while True:
        i = text.find(t, start)
        if i < 0:
            return False
        j = i + len(t)
        ok_left = i == 0 or not _WORDCH.match(text[i - 1])
        ok_right = j == len(text) or not _WORDCH.match(text[j])
        if ok_left and ok_right:
            return True
        start = i + 1


def _validate(c: dict) -> dict:
    name = (c.get("name") or "").strip()
    if not name:
        raise err("E_PARSE", 422, "客户缺 name")
    doms = c.get("own_domains") or []
    if not isinstance(doms, list) or not doms:
        raise err("E_PARSE", 422, f"客户 {name} 缺 own_domains（必填，至少 1 个）")
    clean = []
    for d in doms:
        d1 = domain1(str(d)).value
        if d1 is None or d1 != str(d).strip().lower():
            raise err("E_PARSE", 422, f"own_domains 须为一级域名：{d}（按 02 7.2.1 切分应为 {d1}）")
        clean.append(d1)
    aliases = []
    for a in c.get("aliases") or []:
        if isinstance(a, dict) and isinstance(a.get("text"), str) and isinstance(a.get("weak"), bool) and a["text"].strip():
            aliases.append({"text": a["text"].strip(), "weak": a["weak"]})
        elif isinstance(a, dict) and isinstance(a.get("alias"), str) and a.get("strength") in ("strong", "weak") \
                and a["alias"].strip():
            aliases.append({"text": a["alias"].strip(), "weak": a["strength"] == "weak"})
        else:
            raise err("E_PARSE", 422, f"客户 {name} 的别名格式不对：{a}（须为 {{text, weak: true|false}}）")
    return {"name": name, "aliases": aliases, "own_domains": sorted(set(clean)),
            "prompt_set_version": c.get("prompt_set_version"), "prompt_set_id": c.get("prompt_set_id")}


def import_clients(conn, path=None, by: str = "cli") -> list[dict]:
    p = Path(path) if path else clients_file()
    if not p.exists():
        raise err("E_NO_DATA", 404, f"客户配置文件不存在：{p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise err("E_PARSE", 422, "clients.json 不是合法 JSON", str(e))
    items = [_validate(c) for c in data.get("clients", [])]
    if not items:
        raise err("E_PARSE", 422, "clients.json 里没有客户")
    out = []
    with conn:
        for c in items:
            psid = c["prompt_set_id"]
            if psid is None and c["prompt_set_version"]:
                row = conn.execute("SELECT id FROM prompt_set WHERE version = ?", (c["prompt_set_version"],)).fetchone()
                if row is None:
                    raise err("E_NO_PROMPT_SET", 404, f"题库版本未导入：{c['prompt_set_version']}")
                psid = row["id"]
            conn.execute(
                "INSERT INTO client (name, aliases, own_domains, prompt_set_id) VALUES (?,?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET aliases=excluded.aliases, own_domains=excluded.own_domains, "
                "prompt_set_id=excluded.prompt_set_id",
                (c["name"], json.dumps(c["aliases"], ensure_ascii=False), json.dumps(c["own_domains"]), psid),
            )
            cid = conn.execute("SELECT id FROM client WHERE name = ?", (c["name"],)).fetchone()["id"]
            out.append({"client_id": cid, "name": c["name"], "n_aliases": len(c["aliases"]),
                        "own_domains": c["own_domains"], "prompt_set_id": psid})
        db.audit(conn, by, "改配置", str(p), f"导入客户 {len(out)} 个")
    return out


def load(conn, client_id: int) -> dict:
    r = conn.execute("SELECT * FROM client WHERE id = ?", (client_id,)).fetchone()
    if r is None:
        raise err("E_NO_DATA", 404, "客户不存在", client_id)
    return {"id": r["id"], "name": r["name"], "aliases": json.loads(r["aliases"]),
            "own_domains": json.loads(r["own_domains"]), "prompt_set_id": r["prompt_set_id"],
            "rules": json.loads(r["rules"] or "{}")}


def match_mention(text: str, client: dict) -> dict:
    """返回 mentioned、strong_hits、weak_hits、needs_review（只命中弱别名）。客户全称视为强别名。"""
    t = norm(text)
    strong = [client["name"]] + [a["text"] for a in client["aliases"] if not a["weak"]]
    weak = [a["text"] for a in client["aliases"] if a["weak"]]
    sh = [x for x in strong if term_in(x, t)]
    wh = [x for x in weak if term_in(x, t)]
    return {"mentioned": bool(sh or wh), "strong_hits": sh, "weak_hits": wh, "needs_review": bool(wh and not sh)}


def is_own(url_or_domain: str, client: dict) -> bool:
    d = domain1(url_or_domain).value
    return d is not None and d in client["own_domains"]


def category_if_own(url: str, client: dict) -> str | None:
    """引用一级域名在 own_domains 里 → 「自有」；否则返回 None，交给其他分类规则（P2）。"""
    return "自有" if is_own(url, client) else None
