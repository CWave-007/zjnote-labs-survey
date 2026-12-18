"""legacy 综述基线：把 v0.1 时代的正文冻进版本库，保证重生后还能看、能切回。

为什么必须做：旧正文只存在于 `notes/surveys/*.md`（文件），不在 `survey_runs` 里；
新版本一编译就会覆盖这些文件，用户就再也看不到"当时那版"了。

做法：
  1. 把 `notes/surveys/*.md` 复制到 `notes/surveys/_baseline/<date>/`（逐文件 sha256）；
  2. 在 `survey_runs` 里为每个能对上切片的正文登记一条 `mode='legacy'`、`seq=0`、`pinned=1` 的 run；
  3. 不改动 `notes/surveys/<slug>.md` 本身（新版本编译时才会覆盖它）。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import time
from pathlib import Path

from labs_core.config import Settings
from labs_core import files as F
from labs_core import store
from labs_survey import compare as compare_mod
from labs_survey import runs as runs_mod

RE_CIT = compare_mod.RE_CIT


def snapshot(settings: Settings, *, date: str | None = None,
             conn: sqlite3.Connection | None = None) -> dict:
    date = date or time.strftime("%Y-%m-%d")
    src_dir = settings.surveys_dir
    base = src_dir / "_baseline" / date
    base.mkdir(parents=True, exist_ok=True)

    mds = sorted(p for p in src_dir.glob("*.md") if p.is_file())
    manifest = []
    for p in mds:
        data = p.read_bytes()
        dst = base / p.name
        dst.write_bytes(data)
        manifest.append({"file": p.name, "sha256": hashlib.sha256(data).hexdigest(),
                         "bytes": len(data)})
    (base / "MANIFEST.sha256").write_text(
        "".join(f"{m['sha256']}  {m['file']}\n" for m in manifest), encoding="utf-8")
    (base / "manifest.json").write_text(
        json.dumps({"date": date, "count": len(manifest), "files": manifest},
                   ensure_ascii=False, indent=1), encoding="utf-8")

    registered = _register(settings, base, manifest, conn=conn)
    return {"date": date, "dir": str(base), "files": len(manifest), **registered}


def _register(settings: Settings, base: Path, manifest: list[dict],
              conn: sqlite3.Connection | None = None) -> dict:
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        # F-15：migrate 必须在 try 里 —— 旧写法放在 try 之前，迁移抛错时自建连接不会进 finally
        # （第四十六轮实测：异常路径直接漏一个 sqlite 连接）。
        store.migrate(settings, conn)
        slices = {r[0] for r in conn.execute("SELECT slug FROM survey_slices").fetchall()}
        added, skipped = 0, []
        for m in manifest:
            slug = Path(m["file"]).stem
            if slug not in slices:
                skipped.append(slug)
                continue
            exists = conn.execute(
                "SELECT 1 FROM survey_runs WHERE run_id=?", (f"{slug}#legacy",)).fetchone()
            if exists:
                continue
            path = base / m["file"]
            text = F.RE_CIT.sub(lambda x: x.group(0),
                                path.read_text(encoding="utf-8", errors="replace"))
            body = re_strip_frontmatter(text)
            sections = compare_mod.split_sections(body)
            allowed = sorted(set(RE_CIT.findall(body)))
            metrics = compare_mod.metrics(body, set(allowed))
            conn.execute(
                "INSERT INTO survey_runs(run_id, slug, seq, mode, profile, model, prompt_version,"
                " spec_hash, input_fingerprint, status, chosen, pinned, parent_run, sections_json,"
                " metrics_json, problems_json, tokens_in, tokens_out, path, created_at,"
                " doc_ids_json, paper_keys_json)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,0,1,NULL,?,?,?,0,0,?,?,?,?)",
                (f"{slug}#legacy", slug, 0, "legacy", "v0.1", "survey_build.py", "v0.1",
                 "", "", "legacy", json.dumps(sections, ensure_ascii=False),
                 json.dumps(metrics, ensure_ascii=False), "[]", str(path),
                 f"{m['sha256'][:8]}@{base.name}", "[]", json.dumps(allowed, ensure_ascii=False)))
            added += 1
        conn.commit()
        return {"registered": added, "skipped_no_slice": skipped}
    finally:
        if own:
            conn.close()


def re_strip_frontmatter(text: str) -> str:
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            return parts[2].lstrip("\n")
    return text


def report(settings: Settings, date: str | None = None) -> dict:
    date = date or time.strftime("%Y-%m-%d")
    base = settings.surveys_dir / "_baseline" / date
    mf = base / "manifest.json"
    if not mf.exists():
        return {"date": date, "exists": False}
    d = json.loads(mf.read_text(encoding="utf-8"))
    d["exists"] = True
    d["dir"] = str(base)
    return d
