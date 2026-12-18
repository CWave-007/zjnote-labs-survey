"""综述大纲库（v1.28.0，R27-②）：大纲**不再**是综述版本。

问题现场（用户 2026-11-09 实测）：点一次"生成大纲 → 按此大纲成文"，切片版本号从 #16 直接跳到
#18，五个保留位里塞进两个大纲，还有两个真版本的 md/json 被 `runs.prune()` 直接 unlink。
根因是 `survey_runs` 里混进了 `mode='outline'` 的行，而 `history()`/`prune()` 不排除它。

本模块把大纲搬进 `survey_outlines`（每切片一行，当前大纲）+ 文件快照（历史可追溯）：
  · 不占版本号（`survey_runs.seq` 只被真正的综述消耗）；
  · 不参与 prune / cleanup / 对比 / 置顶；
  · 仍然可"上次大纲 · 查看"（用户 R20 要求的回看能力不丢）。

文件仍是真源：`notes/surveys/outlines/<slug>/<YYYYMMDDTHHMMSS>.json`；
库只做"当前是哪一份"的索引。旧库里的 `mode='outline'` 行**不删除**（E105：不删审计行），
只是从版本视图里消失。
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from labs_core.config import Settings
from labs_core import files as F
from labs_core import store


def _safe_slug(slug: str) -> str:
    return "".join(c if (c.isalnum() or c in "-_.") else "-" for c in str(slug))[:96]


def outlines_dir(settings: Settings) -> Path:
    return settings.surveys_dir / "outlines"


def save(settings: Settings, *, slug: str, title: str, outline: dict,
         valid: bool, problems: list, papers: int, fingerprint: str = "",
         set_fingerprint: str = "",
         profile: str = "", model: str = "", prompt: str = "",
         raw_path: str = "", source: str = "llm",
         make_current: bool = True,
         conn: sqlite3.Connection | None = None) -> dict:
    """写入/覆盖该切片的"当前大纲"，并落一份带时间戳的快照。

    `source`（v1.34.0 / P2）：`llm` = 模型生成；`user` = **用户在大纲面板里编辑后保存**。
    ⚠️ 刻意不新增数据库列（旧库无需迁移、旧读取路径不受影响），只写进**快照 JSON** 与返回值。
    """
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        store.migrate(settings, conn)
        # F-11：快照名必须**唯一且字典序=时间序**。旧写法只到秒 —— 同一秒两次 save
        # 会互相覆盖（第四十六轮实测：目录里只剩 1 个 json，与"历史可追溯"冲突）。
        # 这里用 秒 + 毫秒，撞名再追加序号；不 sleep、不改调用方。
        d = outlines_dir(settings) / _safe_slug(slug)
        _now = time.time()
        stem = time.strftime("%Y%m%dT%H%M%S", time.localtime(_now)) + f"-{int(_now * 1000) % 1000:03d}"
        snapshot = d / f"{stem}.json"
        _seq = 1
        while snapshot.exists():
            _seq += 1
            snapshot = d / f"{stem}-{_seq}.json"
        _now = store.now()
        # v1.53.7：集合指纹写进 outline 实体；created_at 仍只放顶层列（保持 outline_json 与
        # 旧契约逐字兼容——v150 portability 断言 outline 内容不被读/写路径改写）；自愈时由
        # GET/编译路由把顶层 created_at 传进 `outline_stale`（v1.53.8 修正）。
        outline = dict(outline or {})
        if set_fingerprint:
            outline["set_fingerprint"] = set_fingerprint
        payload = {"slug": slug, "title": title, "created_at": _now,
                   "valid": bool(valid), "problems": (problems or [])[:20],
                   "papers": int(papers or 0), "fingerprint": fingerprint,
                   "set_fingerprint": set_fingerprint,
                   "profile": profile, "model": model, "prompt": prompt,
                   "source": source, "outline": outline}
        F.atomic_write_json(snapshot, payload)
        if not make_current:
            # 只留审计快照，不覆盖"当前大纲"（无效/未通过校验的稿不得顶掉上一份有效稿）
            return {"ok": True, "path": str(snapshot), "created_at": store.now(),
                    "source": source, "archived": True}
        conn.execute(
            "INSERT INTO survey_outlines(slug, title, outline_json, valid, problems_json,"
            " papers, fingerprint, profile, model, prompt, raw_path, path, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(slug) DO UPDATE SET title=excluded.title,"
            " outline_json=excluded.outline_json, valid=excluded.valid,"
            " problems_json=excluded.problems_json, papers=excluded.papers,"
            " fingerprint=excluded.fingerprint, profile=excluded.profile,"
            " model=excluded.model, prompt=excluded.prompt, raw_path=excluded.raw_path,"
            " path=excluded.path, created_at=excluded.created_at",
            (slug, title, json.dumps(outline, ensure_ascii=False), 1 if valid else 0,
             json.dumps((problems or [])[:20], ensure_ascii=False), int(papers or 0),
             fingerprint, profile, model, prompt, raw_path, str(snapshot), store.now()))
        conn.commit()
        # 切片列表带 20 s 记忆；大纲不参与版本计数，但"有没有大纲"会进列表视图 → 一并失效
        try:
            from labs_core import memo
            memo.invalidate("survey:slugs")
        except Exception:
            pass
        return {"ok": True, "path": str(snapshot), "created_at": store.now(),
                "source": source}
    finally:
        if own:
            conn.close()


def resolve_stored_path(settings: Settings, raw_path) -> Path:
    """F08（v1.50.0）：把库里存的**绝对路径**解析成当前库里的可读路径。

    与 `labs_survey.runs.resolve_stored_path` **同源同语义**（同一套规则、同一套别名根）：
    `survey_outlines.path/raw_path` 也是 `str(snapshot)` 绝对路径，库根整体迁移后必须能重定位。
    这里直接复用 runs 的实现（同包 import，无环：runs 不 import outline_store 的解析逻辑），
    只做"settings 缺 library_root 之类的防御"，保证两处判定永远一致。
    """
    from labs_survey import runs as _runs
    try:
        return _runs.resolve_stored_path(settings, raw_path)
    except Exception:                                        # noqa: BLE001
        return Path(str(raw_path or ""))


def _source_of(path: str, settings: Settings | None = None) -> str:
    """从快照 JSON 读 `source`（llm / user）；读不到就当 `llm`（旧数据没有这个字段）。

    F08：`path` 可能是旧根的绝对路径 → 先重定位再读，否则迁移后 `source` 会永远退化成 llm。
    """
    try:
        import json as _json
        p = resolve_stored_path(settings, path) if settings is not None else Path(str(path or ""))
        d = _json.loads(p.read_text(encoding="utf-8"))
        return str(d.get("source") or "llm")
    except Exception:
        return "llm"


def current(settings: Settings, slug: str,
            conn: sqlite3.Connection | None = None) -> dict | None:
    """取该切片的当前大纲（含校验结果）。没有则返回 None。"""
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        store.migrate(settings, conn)
        r = conn.execute("SELECT * FROM survey_outlines WHERE slug=?", (slug,)).fetchone()
        if not r:
            return None
        d = dict(r)
        try:
            outline = json.loads(d.get("outline_json") or "{}")
        except Exception:
            outline = {}
        try:
            problems = json.loads(d.get("problems_json") or "[]")
        except Exception:
            problems = []
        # F08：快照路径可能是旧根的绝对路径 → 一律按当前库根重定位后再暴露给调用方。
        # `path_raw` 保留 DB 原值（审计/展示"它原来指着哪"），`path` 给可读路径。
        _raw = d.get("path") or ""
        _res = resolve_stored_path(settings, _raw)
        return {"slug": d.get("slug"), "title": d.get("title") or "",
                "outline": outline, "valid": bool(d.get("valid")),
                "problems": problems, "papers": int(d.get("papers") or 0),
                "fingerprint": d.get("fingerprint") or "",
                "profile": d.get("profile") or "", "model": d.get("model") or "",
                "raw_path": str(resolve_stored_path(settings, d.get("raw_path") or ""))
                            if (d.get("raw_path") or "").strip() else "",
                "raw_path_raw": d.get("raw_path") or "",
                "path": str(_res), "path_raw": _raw,
                "path_exists": bool(_raw.strip()) and _res.is_file(),
                "path_relocated": bool(_raw.strip()) and str(_res) != _raw,
                "created_at": d.get("created_at") or "",
                # v1.34.0（P2）：`source` 表示"这份大纲是谁给的"（table/snapshot = 表；
                # 具体是 llm 还是用户编辑，从快照 JSON 里读，读不到就当 llm）
                "source": _source_of(_raw, settings)}
    finally:
        if own:
            conn.close()


def legacy_current(settings: Settings, slug: str,
                   conn: sqlite3.Connection | None = None) -> dict | None:
    """旧库兼容：从 `survey_runs` 里最近一条 `mode='outline'` 行还原大纲。

    ⚠️ 必须**自己查库**，不能复用 `runs.history()`：v1.28.0 起 `history()` 已经排除 outline 行
    （否则版本下拉里会混进大纲）。第一版实现图省事传了 `history`，结果"升级后上次大纲不见了"。
    只读不写；新库不会再产生这类行。
    """
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        store.migrate(settings, conn)
        r = conn.execute(
            "SELECT run_id, path, profile, model, input_fingerprint, created_at"
            " FROM survey_runs WHERE slug=? AND COALESCE(mode,'')='outline'"
            " AND COALESCE(status,'ok')!='missing' ORDER BY seq DESC LIMIT 1",
            (slug,)).fetchone()
        if not r:
            return None
        d = dict(r)
        # F08：把 path 重定位结果先算出来，返回值与读 JSON 共用同一份（避免两处判定不一致）
        _legacy_raw = str(d.get("path") or "")
        _legacy_res = resolve_stored_path(settings, _legacy_raw)
        info: dict = {}
        try:
            # F08：旧根路径先重定位，否则迁移后"上次大纲"永远读不回来（legacy run 行）
            mp = _legacy_res.with_suffix(".json")
            if mp.is_file():
                info = (json.loads(mp.read_text(encoding="utf-8")).get("info") or {})
        except Exception:
            info = {}
        outline = info.get("outline")
        if not isinstance(outline, dict) or not outline:
            return None
        return {"slug": slug, "title": (info.get("title") or ""), "outline": outline,
                "valid": bool(info.get("valid")),
                "problems": list(info.get("problems") or []),
                "papers": int(info.get("papers") or 0),
                "fingerprint": str(d.get("input_fingerprint") or ""),
                "profile": d.get("profile") or "", "model": d.get("model") or "",
                "raw_path": "", "raw_path_raw": "",
                "path": str(_legacy_res), "path_raw": _legacy_raw,
                "path_exists": _legacy_res.is_file(),
                "path_relocated": str(_legacy_res) != _legacy_raw,
                "created_at": d.get("created_at") or "", "source": "legacy_run"}
    finally:
        if own:
            conn.close()


def get(settings: Settings, slug: str,
        conn: sqlite3.Connection | None = None) -> dict | None:
    """当前大纲：优先新表，取不到再回退旧 run 行（升级兼容）。"""
    cur = current(settings, slug, conn=conn)
    if cur:
        return cur
    return legacy_current(settings, slug, conn=conn)
