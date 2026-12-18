"""旧切片归档（v1.19.0，R18-③，用户决策 2）。

背景：库里同时存在两套分类逻辑——旧的 dom/sub/theme/topic 切片（按文件夹与标题关键词聚类）
与新的 tax/col 切片（按规范门类与手动分类）。用户要求"彻底全量切换成新逻辑，旧综述从页面删除，
长期缓存保存在冻结信息里"。

做法（**不删数据**）：
  · `survey_slices_archive` 保存旧切片的完整行 + `archived_at`；
  · `survey_slices` 只留 kind ∈ {tax, col}；
  · 旧综述正文文件（`notes/surveys/<slug>.md`）原样保留，并导出清单 `docs/freeze/<tag>-legacy-surveys.tsv`
    （slug / kind / papers_cnt / 文件 sha256），作为冻结信息的一部分。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

LEGACY_KINDS = ("dom", "sub", "theme", "topic")

_DDL = """
CREATE TABLE IF NOT EXISTS survey_slices_archive (
  slug TEXT PRIMARY KEY, kind TEXT, domain TEXT, key TEXT, title TEXT,
  spec_hash TEXT, fingerprint TEXT, papers_cnt INTEGER, stale INTEGER,
  updated_at TEXT, archived_at TEXT);
"""


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.executescript(_DDL)


def archive_legacy(settings, *, apply: bool = True) -> dict:
    """把旧 kind 的切片从 `survey_slices` 搬到 `survey_slices_archive`。"""
    from labs_core import store
    conn = store.connect(settings)
    try:
        ensure_table(conn)
        rows = conn.execute(
            f"SELECT * FROM survey_slices WHERE kind IN ({','.join('?' * len(LEGACY_KINDS))})",
            LEGACY_KINDS).fetchall()
        moved = []
        for r in rows:
            d = dict(r)
            conn.execute(
                "INSERT OR REPLACE INTO survey_slices_archive(slug,kind,domain,key,title,"
                "spec_hash,fingerprint,papers_cnt,stale,updated_at,archived_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (d.get("slug"), d.get("kind"), d.get("domain"), d.get("key"), d.get("title"),
                 d.get("spec_hash"), d.get("fingerprint"), int(d.get("papers_cnt") or 0),
                 int(d.get("stale") or 0), d.get("updated_at"), store.now()))
            if apply:
                conn.execute("DELETE FROM survey_slices WHERE slug=?", (d["slug"],))
                try:                           # v1.22.0（R21-③）：切片列表记忆同步失效
                    from labs_core import memo
                    memo.invalidate("survey:slugs")
                except Exception:
                    pass
            moved.append({"slug": d.get("slug"), "kind": d.get("kind"),
                          "papers": int(d.get("papers_cnt") or 0),
                          "runs": conn.execute(
                              "SELECT COUNT(*) FROM survey_runs WHERE slug=?",
                              (d.get("slug"),)).fetchone()[0]})
        if apply:
            conn.commit()
        left = {k: n for k, n in conn.execute(
            "SELECT kind, COUNT(*) FROM survey_slices GROUP BY kind").fetchall()}
        return {"ok": True, "apply": apply, "moved": len(moved), "items": moved,
                "remaining": left}
    finally:
        conn.close()


def export_manifest(settings, tag: str = "v1.19.0") -> dict:
    """导出旧综述清单（冻结信息）：slug/kind/篇数/正文文件 sha256。"""
    from labs_core import store
    conn = store.connect(settings)
    try:
        ensure_table(conn)
        rows = conn.execute(
            "SELECT * FROM survey_slices_archive ORDER BY kind, papers_cnt DESC").fetchall()
        surveys = Path(settings.library_root) / "notes" / "surveys"
        out_lines = ["# slug\tkind\tpapers\truns\tfile_sha256\tfile"]
        n_with_file = 0
        for r in rows:
            slug = r["slug"]
            f = surveys / f"{slug}.md"
            sha = ""
            if f.exists():
                sha = hashlib.sha256(f.read_bytes()).hexdigest()
                n_with_file += 1
            runs = conn.execute("SELECT COUNT(*) FROM survey_runs WHERE slug=?",
                                (slug,)).fetchone()[0]
            out_lines.append(f"{slug}\t{r['kind']}\t{r['papers_cnt']}\t{runs}\t{sha}\t"
                             f"{'notes/surveys/' + f.name if f.exists() else ''}")
        dest = Path(settings.library_root) / "docs" / "freeze" / f"{tag}-legacy-surveys.tsv"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
        return {"ok": True, "rows": len(rows), "with_file": n_with_file, "path": str(dest)}
    finally:
        conn.close()
