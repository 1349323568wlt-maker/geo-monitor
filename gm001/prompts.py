"""冻结题库导入（02 第 4.1 节、8.1 第 1 项）。

sha256 算法（02 第 4.1 节，原话照做）：按行读文件，找整行（去掉首尾空白后）恰好等于
`<!-- BEGIN-FROZEN -->` 的一行和恰好等于 `<!-- END-FROZEN -->` 的一行（各必须恰好 1 行，
否则拒绝）；取两行之间的各行（不含标记行），每行末尾补一个 \\n（包括最后一行），
按顺序拼接，UTF-8 无 BOM，SHA-256，小写十六进制。
第 7 行反引号里也写了标记，不是独占一行，不算；不按「第一次出现」去切。
"""

import hashlib
import re
from pathlib import Path

from . import config, db
from .errors import err

BEGIN = "<!-- BEGIN-FROZEN -->"
END = "<!-- END-FROZEN -->"
QTYPES = ("名称直问", "品类问", "对比问", "事实核验问", "追问类")
ACCEPTED_VERSIONS = ("v1.1",)  # 任务书：只接受冻结题库 v1.1


def _lines(raw: bytes) -> list[str]:
    if raw.startswith(b"\xef\xbb\xbf"):
        raise err("E_PARSE", 422, "题库文件带 BOM，按约定须为 UTF-8 无 BOM")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise err("E_PARSE", 422, "题库文件不是合法 UTF-8", str(e))
    # 只按 \n 切行（与 sed 一致），不用 splitlines()，避免 \u2028 等字符被当成换行
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def frozen_block(lines: list[str]) -> list[str]:
    b = [i for i, l in enumerate(lines) if l.strip() == BEGIN]
    e = [i for i, l in enumerate(lines) if l.strip() == END]
    if len(b) != 1 or len(e) != 1 or b[0] >= e[0]:
        raise err(
            "E_MARKER_COUNT", 400, "标记行不是各恰好 1 行（或顺序不对）",
            {"begin_lines": [i + 1 for i in b], "end_lines": [i + 1 for i in e]},
        )
    return lines[b[0] + 1 : e[0]]


def frozen_sha256(lines: list[str]) -> str:
    block = frozen_block(lines)
    data = "".join(l + "\n" for l in block).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _header_value(lines: list[str], key: str) -> str | None:
    for l in lines:
        cells = [c.strip() for c in l.strip().strip("|").split("|")]
        if len(cells) >= 2 and cells[0] == key:
            return cells[1]
    return None


def declared_sha256(lines: list[str]) -> str | None:
    for l in lines:
        if l.startswith("| sha256"):
            m = re.search(r"`([0-9a-f]{64})`", l)
            if m:
                return m.group(1)
    return None


def _norm_qtype(t: str) -> str:
    if t in QTYPES:
        return t
    if t.startswith("追问"):  # 文件里写「追问-价格」「追问-对比」「追问-后续」，按分类对照均属追问类
        return "追问类"
    raise err("E_PARSE", 422, f"未知题型：{t}")


def parse_prompts(lines: list[str]) -> list[dict]:
    rows = []
    for l in frozen_block(lines):
        s = l.strip()
        if not s.startswith("|"):
            if s:
                raise err("E_PARSE", 422, "冻结区出现非表格行", s[:80])
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if cells[0] == "题号" or set(s) <= set("|-: "):
            continue
        if len(cells) != 7:
            raise err("E_PARSE", 422, f"题行列数不是 7：{len(cells)}", s[:80])
        qid, qtype, text, fact, rep, channel, note = cells
        if not re.fullmatch(r"Q\d{2}", qid):
            raise err("E_PARSE", 422, f"题号格式不对：{qid}")
        m = re.search(r"接在\s*(Q\d{2})\s*回答之后", note)
        rows.append({
            "qid": qid, "qtype": _norm_qtype(qtype), "text": text,
            "fact_ref": None if fact in ("", "—", "-") else fact,
            "repeat_default": int(rep), "channel": channel, "note": note,
            "follow_up_of": m.group(1) if m else None,
        })
    if not rows:
        raise err("E_PARSE", 422, "冻结区没有题")
    if len({r["qid"] for r in rows}) != len(rows):
        raise err("E_PARSE", 422, "题号重复")
    return rows


def check_path(path: Path) -> Path:
    p = path.resolve()
    for d in config.prompt_dirs():
        if p.is_relative_to(d):
            return p
    raise err("E_FORBIDDEN", 403, "题库路径不在白名单目录内", {"allowed": [str(d) for d in config.prompt_dirs()]})


def import_prompt_set(conn, path, expect_sha256: str | None = None, imported_by: str = "cli") -> dict:
    p = check_path(Path(path))
    lines = _lines(p.read_bytes())
    actual = frozen_sha256(lines)
    declared = declared_sha256(lines)
    version = _header_value(lines, "版本")
    status = _header_value(lines, "状态") or ""
    if declared is None:
        raise err("E_PARSE", 422, "文件头没有 sha256")
    if actual != declared or (expect_sha256 and actual != expect_sha256.lower()):
        raise err("E_HASH_MISMATCH", 400, "重算 sha256 与文件头（或指定值）不一致，拒绝导入",
                  {"actual": actual, "declared": declared, "expected": expect_sha256})
    if "冻结" not in status:
        raise err("E_PARSE", 422, "文件头状态不是冻结")
    if version not in ACCEPTED_VERSIONS:
        raise err("E_PARSE", 422, f"只接受冻结题库 {ACCEPTED_VERSIONS}，此文件版本为 {version}")
    prompts = parse_prompts(lines)
    m = re.search(r"(\d+)\s*题", _header_value(lines, "题数") or "")
    if m and int(m.group(1)) != len(prompts):
        raise err("E_PARSE", 422, f"文件头写 {m.group(1)} 题，实际解析 {len(prompts)} 题")

    old = conn.execute("SELECT id, sha256 FROM prompt_set WHERE version = ?", (version,)).fetchone()
    if old:
        if old["sha256"] != actual:
            raise err("E_VERSION_EXISTS", 409, "同版本已导入且哈希不同，拒绝", {"version": version})
        n = conn.execute("SELECT COUNT(*) FROM prompt WHERE prompt_set_id = ?", (old["id"],)).fetchone()[0]
        return {"prompt_set_id": old["id"], "version": version, "sha256": actual, "n_prompts": n, "idempotent": True}

    with conn:
        cur = conn.execute(
            "INSERT INTO prompt_set (version, sha256, source_path, imported_at, imported_by) VALUES (?,?,?,?,?)",
            (version, actual, str(p), config.now_iso(), imported_by),
        )
        psid = cur.lastrowid
        conn.executemany(
            "INSERT INTO prompt (prompt_set_id, qid, qtype, text, fact_ref, repeat_default, channel, note, follow_up_of)"
            " VALUES (:psid, :qid, :qtype, :text, :fact_ref, :repeat_default, :channel, :note, :follow_up_of)",
            [dict(r, psid=psid) for r in prompts],
        )
        db.audit(conn, imported_by, "导入题库", str(p), f"{version} {actual} {len(prompts)}题")
    return {"prompt_set_id": psid, "version": version, "sha256": actual, "n_prompts": len(prompts), "idempotent": False}
