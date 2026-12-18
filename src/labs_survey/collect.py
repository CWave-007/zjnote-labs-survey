"""手动分类（v1.18.0，R17-③）：用户自己命名的研究分类 + 论文成员关系。

为什么单独一层而不是复用 `domain`：
  · 用户第 ③ 条要"可以加入文章，可以手动命名该研究分类"——`domain` 是**归档目录**
    （1405 篇的物理位置，本轮决策"不搬目录"），不能当可编辑分类用；
  · 一篇论文天然可以属于多个研究分类（"MoE 推理" 同时属于"推理服务"和"稀疏模型"）；
  · 手动分类是**唯一权威**：它不会被自动分类覆盖，并且能直接生成综述切片（`col--<slug>`）。

与旧分类的关系（用户决策 2：旧切片全部保留）：
  · `survey_slices` 里旧 dom/sub/theme/topic 切片**不删**，UI 标「自动聚类（旧）」；
  · 旧标签（如 `待分类`）等无法映射到规范门类的，迁移成 `kind='migrated'` 的手动分类，
    论文集合原样保留（迁移记录落 `legacy_map` 表，可追溯）。
"""
from __future__ import annotations

import hashlib
import json
import re

from labs_core import files as F, store


def _slug_for(name: str) -> str:
    """分类 slug：ASCII 名字直接用；中文名用 `c-<sha1前6>`（稳定、可读性靠 name 字段）。"""
    base = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    if len(base) >= 3:
        return base[:40]
    return "c-" + hashlib.sha1((name or "").encode("utf-8")).hexdigest()[:6]


def list_collections(settings, *, with_docs: bool = False) -> list[dict]:
    conn = store.connect(settings)
    try:
        rows = conn.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM collection_docs d WHERE d.slug=c.slug) AS docs"
            " FROM collections c ORDER BY c.sort, c.created_at").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if with_docs:
                d["doc_ids"] = [x[0] for x in conn.execute(
                    "SELECT doc_id FROM collection_docs WHERE slug=? ORDER BY added_at, doc_id",
                    (d["slug"],)).fetchall()]
            out.append(d)
        return out
    finally:
        conn.close()


def get(settings, slug: str) -> dict | None:
    conn = store.connect(settings)
    try:
        r = conn.execute("SELECT * FROM collections WHERE slug=?", (slug,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def create(settings, name: str, *, note: str = "", prompt: str = "",
           kind: str = "manual", doc_ids: list[str] | None = None) -> dict:
    name = (name or "").strip()
    if not name:
        return {"ok": False, "error": "分类名不能为空"}
    slug = _slug_for(name)
    conn = store.connect(settings)
    try:
        dup = conn.execute("SELECT slug FROM collections WHERE slug=?", (slug,)).fetchone()
        if dup:
            return {"ok": False, "error": f"分类已存在：{name}（{slug}）", "slug": slug}
        n = conn.execute("SELECT COALESCE(MAX(sort),0)+1 FROM collections").fetchone()[0]
        conn.execute(
            "INSERT INTO collections(slug,name,note,prompt,kind,sort,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (slug, name, note or "", prompt or "", kind or "manual", int(n),
             store.now(), store.now()))
        for did in doc_ids or []:
            conn.execute("INSERT OR IGNORE INTO collection_docs(slug,doc_id,added_at)"
                         " VALUES(?,?,?)", (slug, did, store.now()))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "slug": slug, "name": name, "docs": len(doc_ids or [])}


def update(settings, slug: str, *, name: str | None = None, note: str | None = None,
           prompt: str | None = None, sort: int | None = None) -> dict:
    row = get(settings, slug)
    if not row:
        return {"ok": False, "error": f"分类不存在：{slug}"}
    conn = store.connect(settings)
    try:
        conn.execute(
            "UPDATE collections SET name=?, note=?, prompt=?, sort=?, updated_at=? WHERE slug=?",
            (name if name is not None else row["name"],
             note if note is not None else row["note"],
             prompt if prompt is not None else row["prompt"],
             int(sort) if sort is not None else int(row["sort"] or 0),
             store.now(), slug))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "slug": slug}


def delete(settings, slug: str) -> dict:
    """删除分类本身（**不删论文**；论文仍在库、仍保留学科分类）。"""
    row = get(settings, slug)
    if not row:
        return {"ok": False, "error": f"分类不存在：{slug}"}
    conn = store.connect(settings)
    try:
        n = conn.execute("SELECT COUNT(*) FROM collection_docs WHERE slug=?",
                         (slug,)).fetchone()[0]
        conn.execute("DELETE FROM collection_docs WHERE slug=?", (slug,))
        conn.execute("DELETE FROM collections WHERE slug=?", (slug,))
        # v1.19.0 第 10 轮：切片也要一起删。旧实现只删分类与本表，
        # `survey_slices` 里留下 `col--<slug>` 孤儿（实测 V40 门跑完留下 `col--v40`），
        # 综述页就会一直显示一个点不开的空切片。
        conn.execute("DELETE FROM survey_slices WHERE slug=?", (f"col--{slug}",))
        conn.commit()
        try:                                   # v1.22.0（R21-③）：切片列表记忆同步失效
            from labs_core import memo
            memo.invalidate("survey:slugs")
        except Exception:
            pass
        # v1.22.0（R21-①）：切片没了，它的综述版本也不该留在库里（否则成"点不开的版本行"）
        try:
            from labs_survey import runs as _runs_mod
            _runs_mod.purge_slug(settings, f"col--{slug}")
        except Exception as _e:                 # noqa: BLE001
            print(f"[collect] 清理 {slug} 的综述版本失败：{type(_e).__name__}: {_e}", flush=True)
    finally:
        conn.close()
    return {"ok": True, "slug": slug, "removed_docs": int(n)}


def add_docs(settings, slug: str, doc_ids: list[str]) -> dict:
    if not get(settings, slug):
        return {"ok": False, "error": f"分类不存在：{slug}"}
    conn = store.connect(settings)
    added = 0
    try:
        for did in doc_ids or []:
            cur = conn.execute("INSERT OR IGNORE INTO collection_docs(slug,doc_id,added_at)"
                               " VALUES(?,?,?)", (slug, did, store.now()))
            added += int(cur.rowcount or 0)
        conn.execute("UPDATE collections SET updated_at=? WHERE slug=?", (store.now(), slug))
        conn.commit()
        total = conn.execute("SELECT COUNT(*) FROM collection_docs WHERE slug=?",
                             (slug,)).fetchone()[0]
    finally:
        conn.close()
    return {"ok": True, "slug": slug, "added": added, "total": int(total)}


def remove_docs(settings, slug: str, doc_ids: list[str]) -> dict:
    if not get(settings, slug):
        return {"ok": False, "error": f"分类不存在：{slug}"}
    conn = store.connect(settings)
    try:
        n = 0
        for did in doc_ids or []:
            cur = conn.execute("DELETE FROM collection_docs WHERE slug=? AND doc_id=?",
                               (slug, did))
            n += int(cur.rowcount or 0)
        conn.execute("UPDATE collections SET updated_at=? WHERE slug=?", (store.now(), slug))
        conn.commit()
        total = conn.execute("SELECT COUNT(*) FROM collection_docs WHERE slug=?",
                             (slug,)).fetchone()[0]
    finally:
        conn.close()
    return {"ok": True, "slug": slug, "removed": n, "total": int(total)}


def docs_of(settings, slug: str) -> list[str]:
    conn = store.connect(settings)
    try:
        return [r[0] for r in conn.execute(
            "SELECT doc_id FROM collection_docs WHERE slug=? ORDER BY added_at, doc_id",
            (slug,)).fetchall()]
    finally:
        conn.close()


def _strip_tag(settings, doc_ids: list[str], tag: str) -> int:
    """把某个旧标签从 `meta.json` 与 `documents.tags_json` 上摘掉（迁移后清理用）。"""
    from labs_core import files as F
    n = 0
    for did in doc_ids:
        try:
            domain, pid = F.split_doc_id(did)
            mp = F.paper_dir(settings, domain, pid) / "meta.json"
            if mp.exists():
                meta = json.loads(mp.read_text(encoding="utf-8")) or {}
                tags = meta.get("tags") or []
                if isinstance(tags, str):
                    tags = [t.strip() for t in re.split(r"[,;]", tags) if t.strip()]
                if tag in tags:
                    meta["tags"] = [t for t in tags if t != tag]
                    # F-12：真源 meta.json 必须原子写（掉电/并发不能留半截 JSON），
                    # 字节与旧实现一致（indent=2、无末尾换行）。
                    F.atomic_write_json(mp, meta, indent=2, newline=False)
                    n += 1
        except Exception:
            pass
    conn = store.connect(settings)
    try:
        rows = conn.execute("SELECT doc_id, tags_json FROM documents").fetchall()
        for r in rows:
            if r["doc_id"] not in set(doc_ids):
                continue
            try:
                tags = json.loads(r["tags_json"] or "[]")
            except Exception:
                continue
            if tag in tags:
                conn.execute("UPDATE documents SET tags_json=? WHERE doc_id=?",
                             (json.dumps([t for t in tags if t != tag], ensure_ascii=False),
                              r["doc_id"]))
        conn.commit()
    finally:
        conn.close()
    return n


def migrate_legacy(settings, *, apply: bool = False) -> dict:
    """把**无法映射到规范门类**的旧分类转成手动分类（用户决策 2）。

    来源：① `documents.tags_json` 里的标签（本库只有 6 种，`待分类` 是垃圾类）；
         ② 旧综述切片（`survey_slices` 里的 dom/sub/theme/topic）。
    规则：标签/切片名能解析成规范门类方向的 → 只记 `legacy_map`（映射关系），不建手动分类；
         解析不了的 → 建 `kind='migrated'` 的手动分类，论文集合按原样搬过去。
    返回 {created:[...], mapped:[...], planned:[...]}；`apply=False` 时只报告不落库。
    """
    from labs_taxonomy import taxonomy as tax
    from labs_survey import slices as slices_mod

    papers = slices_mod.load_papers(settings)
    by_tag: dict[str, list[str]] = {}
    for p in papers:
        for t in p.get("tags") or []:
            by_tag.setdefault(str(t), []).append(p["doc_id"])
    created, mapped = [], []
    conn = store.connect(settings)
    try:
        slices = conn.execute("SELECT slug, kind, title, papers_cnt FROM survey_slices").fetchall()
    finally:
        conn.close()
    # ① 标签
    # v1.18.0（R17-⑤）：`待分类` / `未分类` 这类"分类没做成"的标签**不算可映射门类**——
    # 它们是历史遗留的占位符（实测 16 篇），映射成 `unclassified` 等于把垃圾换个名字留着。
    # 按用户决策 2 转成手动分类（kind=migrated），并把这些标签从 meta 里清掉。
    JUNK_TAGS = {"待分类", "未分类", "unclassified", "TODO", "todo", "其他", "其它"}
    for tag, dids in sorted(by_tag.items(), key=lambda x: -len(x[1])):
        if tag in JUNK_TAGS:
            created.append({"kind": "tag", "key": tag, "docs": len(dids), "doc_ids": dids,
                            "junk": True})
            continue
        if tag in (tax.load().get("legacy_domains") or {}):
            mapped.append({"kind": "tag", "key": tag, "target": tax.map_legacy(tag),
                           "docs": len(dids)})
            continue
        node = tax.path_of(tag) if tag and "." in tag else None
        if node:
            mapped.append({"kind": "tag", "key": tag, "target": node["path"], "docs": len(dids)})
            continue
        created.append({"kind": "tag", "key": tag, "docs": len(dids), "doc_ids": dids})
    # ② 旧切片（dom/sub/theme/topic 都保留在 survey 侧；这里只登记关系，不重复建分类）
    for s in slices:
        mapped.append({"kind": "slice", "key": s["slug"], "target": f"slice:{s['kind']}",
                       "docs": int(s["papers_cnt"] or 0)})
    out = {"planned": created, "mapped": mapped, "applied": False}
    if not apply:
        return out
    for item in created:
        name = f"旧标签：{item['key']}"
        res = create(settings, name, note="由旧标签迁移而来的手动分类（论文集合原样保留）",
                     kind="migrated", doc_ids=item["doc_ids"])
        if item.get("junk"):
            # 迁移完就把这个占位标签从论文上摘掉（否则库里同时存在"分类"和"旧标签"两份，越积越乱）
            _strip_tag(settings, item["doc_ids"], item["key"])
        item["slug"] = res.get("slug")
        item["ok"] = bool(res.get("ok")) or "已存在" in str(res.get("error") or "")
        try:
            conn = store.connect(settings)
            conn.execute("INSERT OR REPLACE INTO legacy_map(kind,key,target,note,at)"
                         " VALUES(?,?,?,?,?)",
                         ("tag", item["key"], f"col--{res.get('slug')}",
                          "旧标签 → 手动分类", store.now()))
            conn.commit()
            conn.close()
        except Exception:
            pass
    for item in mapped:
        try:
            conn = store.connect(settings)
            conn.execute("INSERT OR REPLACE INTO legacy_map(kind,key,target,note,at)"
                         " VALUES(?,?,?,?,?)",
                         (item["kind"], item["key"], str(item["target"]),
                          "可直接映射到规范门类/保留为旧切片", store.now()))
            conn.commit()
            conn.close()
        except Exception:
            pass
    out["applied"] = True
    return out


# ---------------------------------------------------------------------------
# CLI（`zjnote collections ...`，v1.18.0 R17-③）
# ---------------------------------------------------------------------------

def register(sub) -> None:
    p = sub.add_parser("collections", help="手动分类：新建/改名/加文章/迁移旧分类/写综述")
    ps = p.add_subparsers(dest="col_cmd", required=True)

    ps.add_parser("list", help="列出分类（含成员数）").set_defaults(func=_cli_list)

    nc = ps.add_parser("new", help="新建分类")
    nc.add_argument("name")
    nc.add_argument("--note", default="", help="这一类是什么（背景）")
    nc.add_argument("--prompt", default="", help="生成综述时的额外指令")
    nc.add_argument("--docs", default="", help="逗号分隔的 doc_id（可空）")
    nc.set_defaults(func=_cli_new)

    rn = ps.add_parser("rename", help="改名/改说明")
    rn.add_argument("slug")
    rn.add_argument("--name", default=None)
    rn.add_argument("--note", default=None)
    rn.add_argument("--prompt", default=None)
    rn.set_defaults(func=_cli_rename)

    rm = ps.add_parser("rm", help="删除分类（不删论文）")
    rm.add_argument("slug")
    rm.set_defaults(func=_cli_rm)

    ad = ps.add_parser("add", help="加入论文")
    ad.add_argument("slug")
    ad.add_argument("doc_ids", help="逗号分隔")
    ad.set_defaults(func=_cli_add)

    rd = ps.add_parser("remove", help="移出论文")
    rd.add_argument("slug")
    rd.add_argument("doc_ids", help="逗号分隔")
    rd.set_defaults(func=_cli_remove)

    mg = ps.add_parser("migrate-legacy", help="把旧标签里无法映射的门类转成手动分类")
    mg.add_argument("--apply", action="store_true", help="真落库（默认只报告）")
    mg.set_defaults(func=_cli_migrate)


def _out(obj) -> None:
    import json
    print(json.dumps(obj, ensure_ascii=False, indent=2)[:6000])


def _settings():
    from labs_core.config import load_settings
    return load_settings()


def _cli_list(_a) -> int:
    _out({"items": list_collections(_settings())})
    return 0


def _cli_new(a) -> int:
    docs = [x.strip() for x in (a.docs or "").split(",") if x.strip()]
    r = create(_settings(), a.name, note=a.note, prompt=a.prompt, doc_ids=docs)
    _out(r)
    return 0 if r.get("ok") else 1


def _cli_rename(a) -> int:
    r = update(_settings(), a.slug, name=a.name, note=a.note, prompt=a.prompt)
    _out(r)
    return 0 if r.get("ok") else 1


def _cli_rm(a) -> int:
    r = delete(_settings(), a.slug)
    _out(r)
    return 0 if r.get("ok") else 1


def _cli_add(a) -> int:
    docs = [x.strip() for x in (a.doc_ids or "").split(",") if x.strip()]
    r = add_docs(_settings(), a.slug, docs)
    _out(r)
    return 0 if r.get("ok") else 1


def _cli_remove(a) -> int:
    docs = [x.strip() for x in (a.doc_ids or "").split(",") if x.strip()]
    r = remove_docs(_settings(), a.slug, docs)
    _out(r)
    return 0 if r.get("ok") else 1


def _cli_migrate(a) -> int:
    r = migrate_legacy(_settings(), apply=bool(a.apply))
    _out(r)
    return 0
