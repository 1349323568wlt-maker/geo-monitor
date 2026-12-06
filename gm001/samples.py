"""E-EN2 样本导入通道（主管 2026-12-05 22:10 裁定 N-S3）。

- 先建一份样本专用 prompt_set（版本号 E-EN2-sample，sha256 为整个 CSV 文件的 sha256），题号照样本原样建，题型记「样本」。
- 每行一条 answer，is_sample=1；样本里没有的必填项填「样本未记录」，不走「待补」规则。
- 端「网页端」→ source_path=web（「App 端」→ app）；平台「千问」→ qianwen。
- 提到／引用／说错以样本的人工标注列为准（验收的是三率怎么算，不是解析器）。
- 是→1、否→0；失败行三格为空（不记 0）、failed=1，原因取「AI原话或失败原因」；登录墙／验证码／限制类记「失败·被拦」，其余「失败·无回答」。
"""

import csv
import hashlib
import io
from pathlib import Path

from . import config, db, records
from .errors import err
from .prompts import check_path

SAMPLE_VERSION = "E-EN2-sample"
HEADER = ["记录号", "日期时间", "平台", "端", "问题编号", "问题", "第几次", "AI原话或失败原因",
          "是否提到客户", "是否引用客户网站", "是否说错", "失败"]
CHANNEL_TO_SOURCE = {"网页端": "web", "App端": "app", "App 端": "app", "APP端": "app"}
BLOCKED_WORDS = ("登录墙", "验证码", "限制", "被拦", "风控")


def _rows(raw: bytes) -> list[dict]:
    text = raw.decode("utf-8-sig")
    rd = csv.reader(io.StringIO(text))
    header = next(rd, None)
    if header != HEADER:
        raise err("E_PARSE", 422, "E-EN2 表头不是约定的 12 列（顺序也要一致）", header)
    rows = []
    for i, cells in enumerate(rd, start=2):
        if not any(c.strip() for c in cells):
            continue
        if len(cells) != 12:
            raise err("E_PARSE", 422, f"第 {i} 行不是 12 列", len(cells))
        rows.append(dict(zip(HEADER, cells)))
    return rows


def _ensure_prompt_set(conn, rows, sha, path, by) -> int:
    old = conn.execute("SELECT id, sha256 FROM prompt_set WHERE version = ?", (SAMPLE_VERSION,)).fetchone()
    if old:
        if old["sha256"] != sha:
            raise err("E_VERSION_EXISTS", 409, "样本题库已导入且文件哈希不同，拒绝", {"version": SAMPLE_VERSION})
        return old["id"]
    qs = {}
    for r in rows:
        q = r["问题编号"].strip()
        if q in qs and qs[q] != r["问题"]:
            raise err("E_PARSE", 422, f"同一题号 {q} 出现不同题面")
        qs[q] = r["问题"]
    cur = conn.execute(
        "INSERT INTO prompt_set (version, sha256, source_path, imported_at, imported_by) VALUES (?,?,?,?,?)",
        (SAMPLE_VERSION, sha, str(path), config.now_iso(), by),
    )
    psid = cur.lastrowid
    conn.executemany(
        "INSERT INTO prompt (prompt_set_id, qid, qtype, text, repeat_default, note) VALUES (?,?,?,?,?,?)",
        [(psid, q, "样本", t, 3, "E-EN2 样本专用，题号照样本原样") for q, t in sorted(qs.items())],
    )
    return psid


def import_e_en2(conn, path, by: str = "cli") -> dict:
    p = check_path(Path(path))
    raw = p.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    rows = _rows(raw)
    with conn:
        psid = _ensure_prompt_set(conn, rows, sha, p, by)
    res = {"prompt_set_id": psid, "version": SAMPLE_VERSION, "file_sha256": sha, "n_rows": len(rows),
           "inserted": 0, "duplicate": 0, "status": {}}
    for r in rows:
        failed = r["失败"].strip() == "失败"
        src = CHANNEL_TO_SOURCE.get(r["端"].strip())
        if src is None:
            raise err("E_BAD_ENUM", 422, f"未知的端：{r['端']}")
        rec = {
            "record_no": r["记录号"], "asked_at": r["日期时间"].strip().replace(" ", "T") + "+08:00",
            "platform": r["平台"], "channel": r["端"], "qid": r["问题编号"], "question": r["问题"],
            "repeat_seq": r["第几次"], "answer_text": r["AI原话或失败原因"],
            "prompt_set_id": psid, "source_path": src, "parser_version": "sample-manual", "session_no": "",
        }
        if failed:
            reason = r["AI原话或失败原因"]
            # 02 4.3：3 条失败原因都是验证码或登录墙 → 失败·被拦；其他原因按 7.1 记失败·无回答
            rec["status"] = "失败·被拦" if any(w in reason for w in BLOCKED_WORDS) else "失败·无回答"
            rec["fail_reason"] = reason
        else:
            for col, key in (("是否提到客户", "mention"), ("是否引用客户网站", "cited_own_domain"), ("是否说错", "wrong")):
                v = r[col].strip()
                if v not in ("是", "否"):
                    raise err("E_BAD_ENUM", 422, f"{r['记录号']} 的「{col}」不是 是/否：{v}")
                rec[key] = v
            rec["status"] = "成功"
        out = records.submit_record(conn, rec, via="sample")
        res["duplicate" if out["duplicate"] else "inserted"] += 1
        res["status"][out["status"]] = res["status"].get(out["status"], 0) + 1
    with conn:
        db.audit(conn, by, "导入题库", str(p), f"{SAMPLE_VERSION} {sha} {len(rows)}行")
    return res
