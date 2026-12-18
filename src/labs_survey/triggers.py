"""重构建议引擎：什么时候该"重新梳理"而不是"增量改"。

四类触发（全部可在 zjnote.json: survey.triggers 里调）：
  new_papers  自上次版本以来该切片新增 ≥ N 篇
  venue       新增文献里出现配置中的顶会/顶刊（"开了一次顶会"）
  milestone   近 W 天内出现的新标签 ≥ K 次（新范式冒头）
  stale       距上次版本超过 D 天

这些都是**可解释的代理指标**（不是黑箱打分），每条建议都带"为什么"。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time

from labs_core.config import Settings
from labs_core import store
from labs_survey import runs as runs_mod
from labs_survey import slices as slices_mod


def _days_since(ts: str | None) -> float:
    if not ts:
        return 1e9
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            t = time.mktime(time.strptime(ts[:len(time.strftime(fmt))], fmt))
            return (time.time() - t) / 86400.0
        except Exception:
            continue
    return 1e9


def analyze(settings: Settings, slug: str | None = None, *,
            conn: sqlite3.Connection | None = None) -> list[dict]:
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        cfg = (settings.survey.get("triggers") or {})
        th_new = int(cfg.get("new_papers", 20))
        th_stale = int(cfg.get("stale_days", 90))
        th_par = int(cfg.get("paradigm_tag_min", 5))
        win = int(cfg.get("paradigm_window_days", 90))
        venues = [v.upper() for v in (cfg.get("venues") or [])]
        cut = time.strftime("%Y-%m-%d", time.localtime(time.time() - win * 86400))

        papers = slices_mod.load_papers(settings)
        # v1.19.0（R18-③）：默认只算 tax/col 切片；但**归档的旧切片**仍可能有历史版本，
        # 建议引擎要能把它们算进来（否则旧切片永远不再提示更新）。
        # 这里显式带上 legacy（生成成本很低：只是内存分组），不影响页面上只显示新两组。
        slices = slices_mod.build_slices(settings, papers, settings.survey, with_legacy=True)
        if slug:
            slices = [s for s in slices if s["slug"] == slug]

        advice: list[dict] = []
        for s in slices:
            base = runs_mod.current(settings, s["slug"], conn=conn)
            if not base:
                advice.append(_mk(s, "new_papers", {
                    "reason": "该切片尚无任何版本，建议先生成初版",
                    "new": len(s["papers"]), "threshold": 0, "run_id": None,
                }))
                continue
            old_ids = set(base.get("doc_ids") or [])
            new = [p for p in s["papers"] if p["doc_id"] not in old_ids] if old_ids else []
            age_days = _days_since(base.get("created_at"))

            if len(new) >= th_new:
                advice.append(_mk(s, "new_papers", {
                    "reason": f"自 v{base['seq']:03d}（{base['created_at'][:10]}）以来新增 "
                              f"{len(new)} 篇（阈值 {th_new}）",
                    "new": len(new), "threshold": th_new, "run_id": base["run_id"],
                    "top": [p["title"][:80] for p in new[:5]],
                }))

            hit_venues: dict[str, int] = {}
            for p in new:
                up = (p.get("venue") or "").upper()
                for v in venues:
                    if v and v in up:
                        hit_venues[v] = hit_venues.get(v, 0) + 1
            if hit_venues:
                advice.append(_mk(s, "venue", {
                    "reason": "新增文献中出现顶会/顶刊：" +
                              "、".join(f"{k}×{v}" for k, v in sorted(hit_venues.items())),
                    "venues": hit_venues, "run_id": base["run_id"],
                }))

            recent = [p for p in s["papers"] if (p.get("added") or "") >= cut]
            tag_cnt: dict[str, int] = {}
            for p in recent:
                for t in p["tags"]:
                    tag_cnt[t] = tag_cnt.get(t, 0) + 1
            old_tags = set()
            for p in s["papers"]:
                if p["doc_id"] in old_ids:
                    old_tags.update(p["tags"])
            emerging = {t: c for t, c in tag_cnt.items() if c >= th_par and t not in old_tags}
            if emerging:
                advice.append(_mk(s, "milestone", {
                    "reason": f"近 {win} 天出现新主题标签：" +
                              "、".join(f"{k}×{v}" for k, v in sorted(
                                  emerging.items(), key=lambda x: -x[1])[:4]),
                    "tags": emerging, "run_id": base["run_id"],
                }))

            if age_days >= th_stale:
                advice.append(_mk(s, "stale", {
                    "reason": f"距上次版本已 {int(age_days)} 天（阈值 {th_stale}）",
                    "days": int(age_days), "run_id": base["run_id"],
                }))

        _save(conn, advice)
        return advice
    finally:
        if own:
            conn.close()


def _mk(s: dict, kind: str, detail: dict) -> dict:
    aid = hashlib.sha1(f"{s['slug']}|{kind}|{time.strftime('%Y-%m-%d')}".encode()).hexdigest()[:16]
    return {"advice_id": aid, "slug": s["slug"], "title": s["title"], "kind": s["kind"],
            "papers": len(s["papers"]), "trigger_kind": kind, "detail": detail,
            "created_at": store.now()}


def _save(conn: sqlite3.Connection, advice: list[dict]) -> None:
    for a in advice:
        conn.execute(
            "INSERT OR REPLACE INTO survey_advice(advice_id, slug, trigger_kind, detail_json,"
            " created_at, dismissed) VALUES(?,?,?,?,?,0)",
            (a["advice_id"], a["slug"], a["trigger_kind"],
             json.dumps({"title": a["title"], "kind": a["kind"], "papers": a["papers"],
                         **a["detail"]}, ensure_ascii=False), a["created_at"]))
    conn.commit()


def list_advice(settings: Settings, *, include_dismissed: bool = False,
                conn: sqlite3.Connection | None = None) -> list[dict]:
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        q = "SELECT * FROM survey_advice"
        if not include_dismissed:
            q += " WHERE dismissed=0"
        q += " ORDER BY created_at DESC"
        out = []
        for r in conn.execute(q).fetchall():
            d = dict(r)
            try:
                d["detail"] = json.loads(d.get("detail_json") or "{}")
            except Exception:
                d["detail"] = {}
            d.pop("detail_json", None)
            out.append(d)
        return out
    finally:
        if own:
            conn.close()


def dismiss(settings: Settings, advice_id: str) -> bool:
    conn = store.connect(settings)
    try:
        cur = conn.execute("UPDATE survey_advice SET dismissed=1 WHERE advice_id=?", (advice_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def one_liner(a: dict) -> str:
    """给 UI 的建议条文案："建议重新梳理《X》：自 v3 以来新增 27 篇，OFC×6" """
    d = a.get("detail") or {}
    return f"建议重新梳理《{d.get('title') or a.get('slug')}》：{d.get('reason','')}"


def _venue_regex(venues: list[str]) -> re.Pattern:
    return re.compile("|".join(re.escape(v) for v in venues), re.I)
