"""综述版本库：每次编译 = 一个 run（不可变），保留最近 N 个，可 pin 保护、可回溯、可比对。

文件布局（文件仍是真源）：
  notes/surveys/<slug>.md                                    ← 当前选用版本（GUI 默认展示）
  notes/surveys/history/<slug>/v007-2026-10-29T1310-flash.md  ← 每个版本的正文
  notes/surveys/history/<slug>/v007-...json                   ← manifest（sections/metrics/problems/输入指纹）

为什么 manifest 要存 sections：增量提案在"章节级"上做，必须能取到分节正文而不靠解析 md。
"""
from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import time
from pathlib import Path

from labs_core.config import Settings
from labs_core import files as F
from labs_core import store


def _safe_slug(slug: str) -> str:
    return re.sub(r"[^\w.\-]+", "-", slug)[:120]


def _dir(settings: Settings, slug: str) -> Path:
    d = settings.surveys_history_dir / _safe_slug(slug)
    d.mkdir(parents=True, exist_ok=True)
    return d


def new_run_id(slug: str, seq: int) -> str:
    return f"{slug}#v{seq:03d}"


# ---------------------------------------------------------------------------
# F08（v1.50.0）：**跨根路径恢复**——库根整体迁移/复制后，DB 里的绝对路径要还能解析
# ---------------------------------------------------------------------------
# 现场：`survey_runs.path` / `survey_outlines.path` 存的是 `str(md_path)` 这类**绝对路径**。
# 用户把库根从 `/old/Library` 拷到 `/new/Library`（或换盘/换机器）之后，DB 仍指着旧根：
# `read_md` 返回空正文、`history` 把版本全判"文件不在"、`choose` 不复制正文、大纲也读不到。
# 这不是"删掉重建"能解决的问题（删了就真丢了）。
#
# 规则（只改**读取解析**，绝不改 DB 里的 path 字段——旧库/旧测试语义不动）：
#   ① raw 为空 → 返回 `Path("")`，调用方保持原有"空"语义；
#   ② 绝对路径存在 → 直接返回原路径（迁移前的正常情况，零额外 IO）；
#   ③ 绝对路径**不存在** → 把"旧根之后的那一段"拼到当前库根上逐个试，返回第一个存在者：
#      · 锚点 = 路径里的库内稳定目录名 `notes/`、`data/`（**最后一个**出现的位置，见下）；
#      · 基底 = 当前库的 `library_root` / `data_dir` / `notes_dir`（迁库后就是它们）；
#      · 候选按"锚点×基底"的固定顺序试，**第一个命中的赢** ⇒ 确定性、幂等；
#   ④ 还是不存在 → 返回原 Path，由调用方判定 missing（**不许静默当空正文**）。
#
# 为什么用目录名当锚点而不是记死旧根：用户只知道"我把库搬走了"，不知道 DB 里存的是哪个旧根。
# `/old/Library/notes/surveys/x.md` 的稳定部分就是 `notes/surveys/x.md`；
# 取**最后一个** `notes`/`data` 出现处，是为了让"新根本身就在 notes 下"
# （`/x/notes/old/Library/notes/...`）这类重名也能命中。
# 为什么不取"路径尾部若干段"兜底：那会把 `/a/b/notes/surveys/x.md` 之外的巧合路径
# （比如数据盘上同名的 `x.md`）认成"找到了"——**等于假恢复**，宁可报 missing。

_ANCHOR_DIRS = ("notes", "data")


def _path_exists(p: Path) -> bool:
    try:
        return bool(p) and p.exists()
    except OSError:
        return False


def _candidate_roots(settings: Settings) -> list[Path]:
    """当前库里"根"的候选（迁到新根后就是新根本身）；顺序固定 ⇒ 解析确定。"""
    roots: list[Path] = []
    for p in (getattr(settings, "library_root", None), getattr(settings, "data_dir", None),
              getattr(settings, "notes_dir", None)):
        if p is None:
            continue
        try:
            rp = Path(p)
        except (TypeError, ValueError):
            continue
        if rp not in roots:
            roots.append(rp)
    return roots


def resolve_stored_path(settings: Settings, raw_path) -> Path:
    """把 DB 里存的路径解析成**当前库**里的可读路径（F08 跨根恢复）。

    返回 `Path`；不抛异常。返回原路径且它不存在时，调用方必须自己判定 missing。
    绝不修改文件、绝不写 DB——幂等（同一输入反复调用结果相同）。
    """
    raw = "" if raw_path is None else str(raw_path)
    try:
        if not raw.strip():
            return Path("")                    # 空 → 保持"空"语义（不落成 "."）
        p = Path(raw)
    except (TypeError, ValueError):
        return Path("")
    if _path_exists(p):
        return p                                # ② 存在就用，零改写（迁移前/迁移后的正常情况）
    if not p.is_absolute():
        # 相对路径（旧库可能存过）：相对每个候选根逐个试
        for base in _candidate_roots(settings):
            cand = base / p
            if _path_exists(cand):
                return cand
        return p
    parts = [x for x in p.parts if x not in ("/", "\\", "")]
    if not parts:
        return p
    anchors: list[list[str]] = []
    for marker in _ANCHOR_DIRS:
        for idx in range(len(parts) - 1, 0, -1):        # 从后往前找最后出现的稳定目录名
            if parts[idx] == marker:
                tail = parts[idx:]
                if tail not in anchors:
                    anchors.append(tail)
                break
    for tail in anchors:
        for base in _candidate_roots(settings):
            cand = Path(base).joinpath(*tail)
            if _path_exists(cand):
                return cand                         # ③ 命中第一个存在者（顺序固定 ⇒ 确定）
    return p                                        # ④ 找不到：原样返回，交给调用方判 missing


def path_status(settings: Settings, raw_path) -> dict:
    """路径解析结果 + 是否迁移命中 + 是否 missing（给调用方判据，避免各自写一套）。"""
    raw = "" if raw_path is None else str(raw_path)
    resolved = resolve_stored_path(settings, raw)
    empty = not raw.strip()
    exists = (not empty) and _path_exists(resolved)
    relocated = bool(not empty and exists and str(resolved) != raw)
    return {"raw": raw, "path": resolved, "empty": empty, "exists": exists,
            "relocated": relocated, "missing": bool(not empty and not exists)}


def save(settings: Settings, *, slug: str, title: str, markdown: str, sections: dict,
         info: dict, problems: list, metrics: dict, allowed: list[str],
         mode: str = "full", parent_run: str | None = None,
         input_fingerprint: str = "", spec_hash: str = "",
         paper_keys: list[str] | None = None, doc_ids: list[str] | None = None,
         profile: str = "", model: str = "", prompt_version: str = "",
         tokens_in: int = 0, tokens_out: int = 0,
         conn: sqlite3.Connection | None = None) -> dict:
    own = conn is None
    conn = conn or store.connect(settings)
    store.migrate(settings, conn)
    try:
        row = conn.execute("SELECT COALESCE(MAX(seq),0) FROM survey_runs WHERE slug=?",
                           (slug,)).fetchone()
        seq = int(row[0]) + 1
        run_id = new_run_id(slug, seq)
        ts = time.strftime("%Y%m%dT%H%M%S")
        d = _dir(settings, slug)
        base = f"v{seq:03d}-{ts}-{model or 'skeleton'}"
        md_path = d / f"{base}.md"
        manifest_path = d / f"{base}.json"
        F.atomic_write(md_path, _frontmatter(slug, title, info) + markdown)
        _forget_run_files()
        manifest = {
            "run_id": run_id, "slug": slug, "seq": seq, "title": title, "mode": mode,
            "profile": profile, "model": model, "prompt_version": prompt_version,
            "spec_hash": spec_hash, "input_fingerprint": input_fingerprint,
            "parent_run": parent_run, "info": info, "metrics": metrics,
            "problems": problems, "allowed": allowed,
            "paper_keys": paper_keys or [], "doc_ids": doc_ids or [],
            "created_at": store.now(),
        }
        F.atomic_write_json(manifest_path, manifest)
        conn.execute(
            "INSERT INTO survey_runs(run_id, slug, seq, mode, profile, model, prompt_version,"
            " spec_hash, input_fingerprint, status, chosen, pinned, parent_run, sections_json,"
            " metrics_json, problems_json, tokens_in, tokens_out, cost_usd, path, created_at,"
            " doc_ids_json, paper_keys_json)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,0,0,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, slug, seq, mode, profile, model, prompt_version, spec_hash,
             input_fingerprint, "ok" if mode != "skeleton" else "skeleton", parent_run,
             json.dumps(sections, ensure_ascii=False), json.dumps(metrics, ensure_ascii=False),
             json.dumps(problems, ensure_ascii=False), tokens_in, tokens_out, 0,
             str(md_path), store.now(),
             json.dumps(doc_ids or [], ensure_ascii=False),
             json.dumps(paper_keys or [], ensure_ascii=False)))
        conn.execute("UPDATE survey_slices SET stale=0, updated_at=? WHERE slug=?",
                     (store.now(), slug))
        # v1.28.0（R27-⑦）：新版本落盘 → 基线就是它自己 → 红黄绿点归零（无需等下次 register）。
        if mode in ("full", "incremental"):
            try:
                conn.execute(
                    "UPDATE survey_slices SET base_papers=?, churn_sym=0, churn_pct=0.0,"
                    " churn_at=? WHERE slug=?",
                    (len(paper_keys or []), store.now(), slug))
            except sqlite3.OperationalError:
                pass           # 老库还没补列：下次 register 会写
        conn.commit()
        # 正式编译（full / incremental）产出即成为当前版本；候选（candidate）等用户挑选
        if mode in ("full", "incremental"):
            choose(settings, run_id, conn=conn)
        prune(settings, slug, conn=conn)
        return get_run(settings, run_id, conn=conn) or {}
    finally:
        if own:
            conn.close()


def _frontmatter(slug: str, title: str, info: dict) -> str:
    return (
        "---\n"
        f"id: survey-{slug}\n"
        f"title: {title}\n"
        f"status: auto-generated\n"
        f"description: 《{title}》研究进展综述（自动生成；论文 {info.get('papers_total',0)} 篇·"
        f"代表 {info.get('rep_count',0)} 篇·引用 {info.get('ref_count',0)} 条）\n"
        "metadata:\n"
        "  type: reference\n"
        f"  updated: {time.strftime('%Y-%m-%d')}\n"
        "  auto: zjnote.survey\n"
        f"  llm_intro: {str(bool(info.get('llm_intro'))).lower()}\n"
        f"  llm_outlook: {str(bool(info.get('llm_outlook'))).lower()}\n"
        "---\n\n"
    )


def _has_chosen(conn: sqlite3.Connection, slug: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM survey_runs WHERE slug=? AND chosen=1", (slug,)).fetchone())


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def _row(r: sqlite3.Row, settings: Settings | None = None) -> dict:
    d = dict(r)
    for k in ("sections_json", "metrics_json", "problems_json", "doc_ids_json",
              "paper_keys_json"):
        key = k.replace("_json", "")
        try:
            d[key] = json.loads(d.get(k) or ("{}" if "sections" in k or "metrics" in k else "[]"))
        except Exception:
            d[key] = {} if "sections" in k or "metrics" in k else []
        d.pop(k, None)
    d["chosen"] = bool(d.get("chosen"))
    d["pinned"] = bool(d.get("pinned"))
    _annotate_path(settings, d) if settings is not None else None
    return d


def _annotate_path(settings: Settings, d: dict) -> dict:
    """在行 dict 上**增补**解析结果（F08）。只加键、不改 `path` 原值。

    `path_raw`   = DB 原值（就是 `path`，保留给审计/前端展示"它原来指着哪"）
    `path_resolved` + `path_exists` + `path_missing` + `path_relocated`
    → 调用方（`read_md`/`choose`/API 层）拿 `path_resolved` 去读，`path_missing` 判定缺失。
    """
    if not isinstance(d, dict):
        return d
    st = path_status(settings, d.get("path"))
    d.setdefault("path_raw", d.get("path") or "")
    d["path_resolved"] = str(st["path"])
    d["path_exists"] = st["exists"]
    d["path_missing"] = st["missing"]
    d["path_relocated"] = st["relocated"]
    return d


def get_run(settings: Settings, run_id: str, conn: sqlite3.Connection | None = None) -> dict | None:
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        r = conn.execute("SELECT * FROM survey_runs WHERE run_id=?", (run_id,)).fetchone()
        return _row(r, settings) if r else None
    finally:
        if own:
            conn.close()


_FM = re.compile(r"^---\s*\n.*?\n---\s*\n?", re.S)


def md_path_of(settings: Settings, run: dict | None) -> Path:
    """版本正文的可读路径（F08 跨根恢复）；`run` 为空/无 path → `Path("")`。"""
    if not isinstance(run, dict):
        return Path("")
    if run.get("path_resolved"):
        return Path(str(run["path_resolved"]))
    return resolve_stored_path(settings, run.get("path") or "")


def read_md(settings: Settings, run: dict) -> str:
    """读回版本正文（去掉 frontmatter）。

    F08：绝对路径在旧根（库被整体搬走）时按 `resolve_stored_path` 重定位后再读；
    两者都不存在 → 返回 ""，并由 `run["path_missing"]` 标明"缺失"（不伪造正文）。
    """
    p = md_path_of(settings, run)
    if not _path_exists(p) or not p.is_file():
        return ""
    try:
        return _FM.sub("", p.read_text(encoding="utf-8", errors="replace"), count=1)
    except OSError:
        return ""


def history(settings: Settings, slug: str, limit: int = 20,
            conn: sqlite3.Connection | None = None) -> list[dict]:
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        # v1.22.0（R21-②）：**下拉只列真实存在的版本**。
        # 旧实现把被 cleanup 删掉文件的版本也列出来（实测 281 行里 56 个 manifest/18 个 md 缺失），
        # 点开就是空（用户："更早的版本也不应该出现在下拉列表中了"）。
        # v1.28.0（R27-②）：**大纲不是版本**。旧实现不过滤 `mode='outline'`，
        # 于是"生成大纲"会在下拉里多出一条伪版本、并占掉 5 个保留位里的一个
        # （用户实测 tax__computer_science 的 #17/#19 两条大纲挤掉了两个真综述）。
        rows = conn.execute(
            "SELECT * FROM survey_runs WHERE slug=? AND COALESCE(status,'ok')!='missing'"
            " AND COALESCE(mode,'')!='outline'"
            " ORDER BY seq DESC LIMIT ?", (slug, limit)).fetchall()
        present = _run_files(settings).get(slug)
        out = []
        for r in rows:
            d = _row(r, settings)
            # F08：迁移后旧根路径要能重定位；判定"文件在不在"用解析后的路径。
            # 顺序：能重定位（路径变了且存在）→ 直接用；否则退回目录快照（省 9p 上的 stat）。
            rp = Path(str(d.get("path_resolved") or ""))
            if d.get("path_relocated"):
                if not rp.is_file():
                    continue
            else:
                name = Path(str(d.get("path") or "")).name
                if present is not None:
                    if name not in present:  # 快照里没有 → 文件确实不在
                        continue
                else:
                    try:
                        if not rp.is_file():
                            continue
                    except OSError:
                        continue
            out.append(d)
        return out
    finally:
        if own:
            conn.close()


def current(settings: Settings, slug: str, conn: sqlite3.Connection | None = None) -> dict | None:
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        # v1.18.0（R17-③）：「写作大纲」不是综述版本（mode='outline'），
        # 它一旦存在就会把正文挤掉（用户看到的会是大纲而不是综述）。
        # 两个查询都要排除它——大纲在本轮只通过 `/survey/outline` 暴露。
        r = conn.execute(
            "SELECT * FROM survey_runs WHERE slug=? AND chosen=1 AND COALESCE(mode,'')!='outline'"
            " ORDER BY seq DESC LIMIT 1", (slug,)).fetchone()
        if not r:
            r = conn.execute(
                "SELECT * FROM survey_runs WHERE slug=? AND COALESCE(mode,'')!='outline'"
                " ORDER BY seq DESC LIMIT 1", (slug,)).fetchone()
        return _row(r, settings) if r else None
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# 选择 / 固定 / 淘汰
# ---------------------------------------------------------------------------

def choose(settings: Settings, run_id: str, conn: sqlite3.Connection | None = None) -> bool:
    """把某个 run 设为当前版本（复制正文到 notes/surveys/<slug>.md）。"""
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        run = get_run(settings, run_id, conn=conn)
        if not run:
            return False
        conn.execute("UPDATE survey_runs SET chosen=0 WHERE slug=?", (run["slug"],))
        conn.execute("UPDATE survey_runs SET chosen=1 WHERE run_id=?", (run_id,))
        conn.commit()
        # F08：跨根恢复后 `path_resolved` 才是当前库里的真实文件
        src = md_path_of(settings, run)
        if _path_exists(src) and src.is_file():
            dst = settings.surveys_dir / f"{_safe_slug(run['slug'])}.md"
            F.atomic_write(dst, src.read_text(encoding="utf-8"))
        return True
    finally:
        if own:
            conn.close()


MAX_PINNED = 4          # v1.22.0（R21-②）：每切片最多置顶 4 版（保留 5 版里留 1 个位置给新版本）


def pin(settings: Settings, run_id: str, pinned: bool = True,
        conn: sqlite3.Connection | None = None) -> dict:
    """置顶/取消置顶。返回 {ok, pinned, count, error}。

    v1.22.0：**上限 4**。超过就拒绝并说明原因——否则"置顶 5 版 + 只保留 5 版"会把新版本挤掉。
    """
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        row = conn.execute("SELECT slug FROM survey_runs WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            return {"ok": False, "error": f"版本不存在：{run_id}"}
        slug = row["slug"]
        if pinned:
            n = conn.execute("SELECT COUNT(*) FROM survey_runs WHERE slug=? AND pinned=1"
                             " AND run_id!=?", (slug, run_id)).fetchone()[0]
            if int(n) >= MAX_PINNED:
                return {"ok": False, "error": f"每个切片最多置顶 {MAX_PINNED} 版（已置顶 {n} 版）",
                        "count": int(n), "limit": MAX_PINNED}
        cur = conn.execute("UPDATE survey_runs SET pinned=? WHERE run_id=?",
                           (1 if pinned else 0, run_id))
        conn.commit()
        cnt = conn.execute("SELECT COUNT(*) FROM survey_runs WHERE slug=? AND pinned=1",
                           (slug,)).fetchone()[0]
        return {"ok": cur.rowcount > 0, "pinned": bool(pinned), "count": int(cnt),
                "limit": MAX_PINNED}
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# manifest（同名 .json）自愈：第四十三轮 D32
# ---------------------------------------------------------------------------
# 为什么放在库层而不是脚本里：`repair_missing_markdown()` 重建正文时**并不知道**还要补清单，
# 于是 `qa tasks` 的 W56（判据是 `path.with_suffix(".json").is_file()`）就会红——
# 第四十二轮末次门禁就是这么红的（D32）。现在两处共用同一个构造函数，谁也不需要记着"再跑个脚本"。

_MANIFEST_FIELDS = (
    "run_id", "slug", "seq", "mode", "profile", "model", "prompt_version", "spec_hash",
    "input_fingerprint", "parent_run", "metrics_json", "problems_json", "sections_json",
    "created_at", "doc_ids_json", "paper_keys_json",
)


def _loads(raw, default):
    try:
        return json.loads(raw) if raw else default
    except Exception:                                          # noqa: BLE001
        return default


def build_manifest_from_row(row) -> dict:
    """把 `survey_runs` 的一行**如实**写成 manifest（数据库里没有的字段写 null，不编造）。"""
    g = (lambda k: row[k]) if hasattr(row, "keys") else (lambda k: row[_MANIFEST_FIELDS.index(k)])
    return {
        "run_id": g("run_id"), "slug": g("slug"), "seq": int(g("seq") or 0),
        # 标题当初只写进了 md 的 frontmatter；这里留空，由调用方（若有正文）回填
        "title": "", "mode": g("mode") or "", "profile": g("profile") or "",
        "model": g("model") or "", "prompt_version": g("prompt_version") or "",
        "spec_hash": g("spec_hash") or "",
        "input_fingerprint": g("input_fingerprint") or "",
        "parent_run": g("parent_run") or None,
        "info": None,                 # 数据库没存 info 细节 → 不编
        "allowed": None,              # 同上：白名单集合不在了
        "metrics": _loads(g("metrics_json"), {}),
        "problems": _loads(g("problems_json"), []),
        "sections": _loads(g("sections_json"), []),
        "paper_keys": _loads(g("paper_keys_json"), []),
        "doc_ids": _loads(g("doc_ids_json"), []),
        "created_at": g("created_at") or "",
        "manifest_schema": 1,
        "backfilled": True,
        "backfill_note": ("第四十三轮（D32）由 survey_runs 行补写：字段全部来自数据库既有事实；"
                          "title/info/allowed 当时未单独落库，写空值而不假装是原件。"),
    }



def _recover_title(settings: Settings, run_id: str, slug: str, md_path: Path) -> str:
    """给"重建正文"找回头衔（第四十四轮 D1）。

    事故：第四十二轮我用 `_assemble_markdown(slug, …)` 重建正文，生成的 H1 是
    `# tax__computer_science`；侧车又被 `build_manifest_from_row` 补成了 `title: ""`。
    用户在综述页看到的就是 slug 当标题（"这是哪里引入的标题 bug？"）。

    取法（按可信度）：①同名 sidecar 的 title → ②`survey_slices.title` → ③同 slug
    相邻版本 frontmatter 的 title → ④slug 本身（最后兜底，并在结果里标注 fallback）。
    """
    try:
        js = md_path.with_suffix(".json")
        if js.is_file():
            t = str((json.loads(js.read_text(encoding="utf-8")) or {}).get("title") or "").strip()
            if t:
                return t
    except Exception:
        pass
    try:
        conn = store.connect(settings)
        try:
            r = conn.execute("SELECT title FROM survey_slices WHERE slug=?", (slug,)).fetchone()
            if r and str(r["title"] or "").strip():
                return str(r["title"]).strip()
            # **手动分类/旧标签综述**（slug 形如 `col--<collection>`）：切片表里没有它们，
            # 旧实现直接兜底成 slug ⇒ 用户看到 `col--all-to-all` 当标题（本轮实测 2 篇）。
            # 集合名在 `collections.name` 里，取它 + " · 论文集合综述"。
            if str(slug).startswith("col--"):
                _cs = str(slug)[5:]
                r2 = conn.execute("SELECT name FROM collections WHERE slug=?", (_cs,)).fetchone()
                if r2 and str(r2["name"] or "").strip():
                    return f"{str(r2['name']).strip()} · 论文集合综述"
            rows = conn.execute(
                "SELECT path FROM survey_runs WHERE slug=? AND run_id<>? ORDER BY seq DESC LIMIT 5",
                (slug, run_id)).fetchall()
        finally:
            conn.close()
        for rr in rows or []:
            f2 = resolve_stored_path(settings, rr["path"] or "")   # F08：跨根恢复
            if not f2.is_file():
                continue
            head = f2.read_text(encoding="utf-8", errors="replace")[:800]
            m = re.search(r"^title:\s*(.+)$", head, re.M)
            if m and str(m.group(1)).strip():
                return str(m.group(1)).strip()
    except Exception:
        pass
    return slug


def ensure_manifest(settings: Settings, run_id: str, *,
                    conn: sqlite3.Connection | None = None) -> dict:
    """`<run>.json` 缺了就按数据库行补写；已在则不动。返回 {run_id, path, written}。"""
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        r = conn.execute(
            "SELECT run_id, slug, seq, mode, profile, model, prompt_version, spec_hash,"
            " input_fingerprint, parent_run, metrics_json, problems_json, sections_json,"
            " created_at, doc_ids_json, paper_keys_json, path FROM survey_runs"
            " WHERE run_id=?", (run_id,)).fetchone()
        if r is None:
            return {"run_id": run_id, "written": False, "why": "无此版本"}
        md = resolve_stored_path(settings, r["path"] or "")      # F08：跨根恢复
        js = md.with_suffix(".json")
        if js.is_file():
            return {"run_id": run_id, "path": str(js), "written": False}
        man = build_manifest_from_row(r)
        if md.is_file():                     # 正文在 → 从 frontmatter 取回标题（有就用）
            try:
                head = md.read_text(encoding="utf-8")[:800]
                m = re.search(r"^title:\s*(.+)$", head, re.M)
                if m:
                    man["title"] = m.group(1).strip()
            except OSError:
                pass
        js.parent.mkdir(parents=True, exist_ok=True)
        F.atomic_write_json(js, man)
        return {"run_id": run_id, "path": str(js), "written": True}
    finally:
        if own:
            conn.close()


def repair_missing_markdown(settings: Settings, *, dry_run: bool = False,
                            conn: sqlite3.Connection | None = None) -> dict:
    """把**自称 ok 但 markdown 文件丢了**的版本从 DB 的 `sections_json` 重建回来。

    为什么需要（第四十二轮 D19）：综述页只从 `path` 读正文，md 一丢就是"整页空白"，
    而 DB 里的 `sections_json` 仍在——数据没坏，只是文件没了。人工重建过一次，
    但只要门禁/清理再碰一次就复发，所以做成**一条命令的自愈**：

        zjnote survey repair-md [--dry-run]

    只处理 `status` 不是 `pruned`/`missing` 的版本（那两个是**墓碑**，按设计没有文件）。

    第四十三轮（D32）：**正文和清单一起管**。此前只重建 md，`.json` 侧车仍在丢失状态
    （重建 md 时若原目录被清空，侧车也没了），`qa tasks` 的 W56 立刻红——
    现在同一次调用里两件都补齐，且都是幂等的。
    """
    own = conn is None
    conn = conn or store.connect(settings)
    rebuilt, plan, errors = [], [], []
    try:
        rows = conn.execute(
            "SELECT run_id, slug, path, sections_json, doc_ids_json FROM survey_runs"
            " WHERE path<>'' AND COALESCE(status,'ok') NOT IN ('pruned','missing')").fetchall()
        sidecars = []
        for r in rows:
            f = resolve_stored_path(settings, r["path"] or "")   # F08：跨根恢复
            if not f.name:
                continue
            md_missing = not f.exists()
            js_missing = not f.with_suffix(".json").exists()
            if not md_missing and not js_missing:
                continue
            plan.append(r["run_id"])
            if dry_run:
                continue
            # ① 侧车（清单）缺失：md 在也好、不在也好，都按数据库行补一份（幂等）
            if js_missing:
                try:
                    got = ensure_manifest(settings, r["run_id"], conn=conn)
                    if got.get("written"):
                        sidecars.append({"run_id": r["run_id"], "path": got.get("path")})
                except Exception as e:                         # noqa: BLE001
                    errors.append({"run_id": r["run_id"], "why": f"manifest {type(e).__name__}: {e}"})
            if not md_missing:
                continue
            try:
                secs = json.loads(r["sections_json"] or "{}") or {}
                if not secs:
                    errors.append({"run_id": r["run_id"], "why": "sections_json 为空，无法重建"})
                    continue
                import labs_survey.merge as _merge
                n_papers = len(json.loads(r["doc_ids_json"] or "[]"))
                _title = _recover_title(settings, r["run_id"], r["slug"], f)
                md = _merge._assemble_markdown(_title, secs, n_papers, 0)
                F.atomic_write(f, md)
                rebuilt.append({"run_id": r["run_id"], "path": str(f), "chars": len(md)})
            except Exception as e:                             # noqa: BLE001
                errors.append({"run_id": r["run_id"], "why": f"{type(e).__name__}: {e}"})
        conn.commit() if rebuilt else None
    finally:
        if own:
            conn.close()
    return {"dry_run": dry_run, "to_rebuild": plan, "rebuilt": rebuilt,
            "manifests": sidecars, "errors": errors,
            "note": "正文与清单（.json）一次补齐；两者都幂等，可反复跑"}



def fix_missing_titles(settings: Settings, *, dry_run: bool = True,
                       slug: str = "") -> dict:
    """把"标题丢失"的版本就地修好（H1 = slug 或 frontmatter `title:` 为空）。

    产出：改写的 md 与 sidecar（`title` 字段 + `backfilled` 保持不变），并返回清单。
    这是 D1 的**存量修复**入口：新建版本已由 `save()` 正常写 title。
    """
    conn = store.connect(settings)
    fixed, plan, errors = [], [], []
    try:
        sql = ("SELECT run_id, slug, path, status FROM survey_runs"
               " WHERE path<>'' AND COALESCE(status,'ok') NOT IN ('pruned','missing')")
        args: tuple = ()
        if slug:
            sql += " AND slug=?"
            args = (slug,)
        rows = conn.execute(sql + " ORDER BY slug, seq", args).fetchall()
        for r in rows:
            f = resolve_stored_path(settings, r["path"] or "")   # F08：跨根恢复
            if not f.is_file():
                continue
            try:
                head = f.read_text(encoding="utf-8", errors="replace")[:1200]
            except OSError:
                continue
            m_h1 = re.search(r"^#\s+(.+)$", head, re.M)
            m_fm = re.search(r"^title:\s*(.*)$", head, re.M)
            h1 = (m_h1.group(1).strip() if m_h1 else "")
            fm = (m_fm.group(1).strip() if m_fm else "")
            bad = (not fm) or (h1 == r["slug"]) or (fm == r["slug"])
            if not bad:
                continue
            title = _recover_title(settings, r["run_id"], r["slug"], f)
            plan.append({"run_id": r["run_id"], "path": str(f), "old_h1": h1, "new_title": title})
            if dry_run:
                continue
            try:
                txt = f.read_text(encoding="utf-8", errors="replace")
                if h1:
                    txt = re.sub(r"^#\s+.*$", f"# {title}", txt, count=1, flags=re.M)
                if m_fm:
                    txt = re.sub(r"^title:.*$", f"title: {title}", txt, count=1, flags=re.M)
                F.atomic_write(f, txt)
                js = f.with_suffix(".json")
                if js.is_file():
                    d = json.loads(js.read_text(encoding="utf-8")) or {}
                    d["title"] = title
                    F.atomic_write_json(js, d, indent=1, newline=False)
                fixed.append({"run_id": r["run_id"], "title": title})
            except Exception as e:                             # noqa: BLE001
                errors.append({"run_id": r["run_id"], "why": f"{type(e).__name__}: {e}"})
        if fixed:
            conn.commit()
    finally:
        conn.close()
    _forget_run_files()
    return {"dry_run": dry_run, "to_fix": plan[:200], "fixed": fixed[:200],
            "count": len(plan), "errors": errors}

def prune(settings: Settings, slug: str, conn: sqlite3.Connection | None = None) -> int:
    """保留最近 keep_runs 个（pin 的不参与淘汰）；淘汰只删文件，不删审计行。

    v1.28.0（R27-②）：**大纲不参与保留窗口**。旧实现把 `mode='outline'` 也算进 keep_runs，
    于是"生成大纲"直接挤掉一个真版本的文件（实测 5 个保留位 = 大纲 2 + 真综述 3，
    另有 2 个真版本的 md/json 被提前 unlink，用户看到"版本凭空消失"）。
    """
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        keep = int(settings.survey.get("keep_runs", 5) or 5)
        rows = conn.execute(
            "SELECT run_id, path, chosen FROM survey_runs WHERE slug=? AND pinned=0"
            " AND COALESCE(mode,'')!='outline'"
            " ORDER BY seq DESC", (slug,)).fetchall()
        removed = 0
        for i, r in enumerate(rows):
            if i < keep or r["chosen"]:
                continue
            # F08：迁移后旧根路径要能重定位——否则"淘汰"会以为文件不在而变成只改 DB 状态
            p = resolve_stored_path(settings, r["path"] or "")
            for suffix in (".md", ".json"):
                cand = p.with_suffix(suffix)
                try:
                    if cand.exists():
                        cand.unlink()
                except OSError:
                    pass
            conn.execute("UPDATE survey_runs SET status='pruned' WHERE run_id=?", (r["run_id"],))
            removed += 1
        conn.commit()
        return removed
    finally:
        if own:
            conn.close()


def _run_files(settings: Settings) -> dict[str, set[str]]:
    """`notes/surveys/history/<slug>/` 下的真实文件名快照（20 s 记忆）。

    为什么要它：判定"这个版本文件在不在"如果逐行 `is_file()`，在 9p 挂载上会拖垮接口；
    一次目录扫描（34 个切片 / 460 个文件 ≈ 0.7 s）摊到 20 s 里可忽略。
    """
    from labs_core import memo

    def _scan() -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        base = Path(settings.surveys_history_dir)
        try:
            subs = [p for p in base.iterdir() if p.is_dir()]
        except OSError:
            return out
        for sub in subs:
            try:
                out[sub.name] = {p.name for p in sub.iterdir()}
            except OSError:
                out[sub.name] = set()
        return out
    return memo.get("fs:survey_runs", 20, _scan)


def _forget_run_files() -> None:
    """写路径调用：让"版本文件快照"与"切片列表"立刻过期（否则界面会晚 20 s 才变）。"""
    try:
        from labs_core import memo
        memo.invalidate("fs:survey_runs")
        memo.invalidate("survey:slugs")
    except Exception:
        pass


def list_slugs(settings: Settings, conn: sqlite3.Connection | None = None) -> list[dict]:
    """切片列表（含"真能点开的版本数"）。

    v1.22.0（R21-①）：整表结果 20 s 记忆。原因是这台机器上 `/mnt/e`（9p）+ 1.3 GB 库
    让"34 行切片 + 263 行版本"的两次读都能到 1–2 s；综述页每次打开都付这个代价不值得。
    写路径（save/delete/cleanup）通过 `_forget_run_files()` 一并失效，不会看到过期数字。
    """
    if conn is None:
        from labs_core import memo
        return copy.deepcopy(memo.get("survey:slugs", 20, lambda: _list_slugs(settings, None)))
    return _list_slugs(settings, conn)


def _list_slugs(settings: Settings, conn: sqlite3.Connection | None) -> list[dict]:
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        rows = conn.execute(
            "SELECT s.slug, s.kind, s.domain, s.title, s.papers_cnt, s.stale,"
            " (SELECT created_at FROM survey_runs r WHERE r.slug=s.slug AND r.chosen=1"
            "   ORDER BY seq DESC LIMIT 1) AS chosen_at"
            " FROM survey_slices s ORDER BY CASE s.kind WHEN 'dom' THEN 0 WHEN 'sub' THEN 1"
            "   WHEN 'theme' THEN 2 ELSE 3 END, s.papers_cnt DESC").fetchall()
        # v1.22.0（R21-①）：切片的"版本数"只能数**真能点开**的版本。
        # 旧实现是纯 SQL COUNT → 被 cleanup 删掉文件的版本也数进去（实测 281 行里 56 个不可读），
        # 界面显示"12 个版本"、下拉只有 4 个，用户会以为数据丢了。
        # 一次查询取全部版本行，在 Python 里按"文件存在 + 非大纲"计数：34 个切片 / 263 行，
        # 一次 is_file() 的代价远小于用户对"数字对不上"的困惑。
        # 目录快照：/mnt/e（9p）上单次 `is_file()` 约 14 ms、逐个目录 scandir 合计 ~0.7 s，
        # 263 行逐个 stat 会让这个接口涨到 3.7 s（实测）。改成"每 20 s 扫一次目录 + 与 DB 行比对"，
        # 写路径（save/delete/cleanup/pin）显式失效，不会看到过期数字。
        present_all = _run_files(settings)
        # 一次取全部版本行（按切片分组可比 34 次独立查询快一个数量级：库 1.3 GB 在 9p 上，
        # 每次 execute 都要付一次页读取代价）
        cnt: dict[str, int] = {}
        for r in conn.execute(
                "SELECT slug, path, COALESCE(status,'ok') AS st, COALESCE(mode,'') AS md"
                " FROM survey_runs"):
            if r["st"] == "missing" or r["md"] == "outline":
                continue
            present = present_all.get(r["slug"])
            _st = path_status(settings, r["path"])
            if _st["missing"]:
                continue                     # F08：新旧根都找不到 → 不算"真能点开"
            if (present is not None and not _st["relocated"]
                    and Path(str(r["path"] or "")).name not in present):
                continue
            cnt[r["slug"]] = cnt.get(r["slug"], 0) + 1
        out = []
        for r in rows:
            d = dict(r)
            d["runs"] = cnt.get(d["slug"], 0)
            out.append(d)
        return out
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# 删除审计（第四十八轮 P1-6 / 扫描 C-03 C-09）
# ---------------------------------------------------------------------------
# 事故面：`cleanup_runs` 一次 POST 就能按 keep=5 批量删掉其余全部历史版本，
# 且旧实现**删完才返回 removed**、被删版本不留副本、没有任何留痕
# （`runs.py` 原注释："被删版本不留副本"）——用户点错一次即不可恢复、事后无法查。
#
# 本节的规则（"无审计不删除"）：
#   ① 真实删除**前**先把每条待删版本写进 `data/audit/survey_deletions.jsonl`；
#   ② 审计写不进去 ⇒ **中止删除**（宁可不删，也不留无痕的不可逆操作）；
#   ③ 删除结果（成功/失败）再追加一条，供事后对账；
#   ④ `dry_run` 只读，不写审计、不动文件。
AUDIT_DIRNAME = "audit"
AUDIT_FILENAME = "survey_deletions.jsonl"


def audit_log_path(settings: Settings) -> Path:
    """删除审计日志路径：`<data>/audit/survey_deletions.jsonl`。"""
    return Path(settings.data_dir) / AUDIT_DIRNAME / AUDIT_FILENAME


def _append_audit(settings: Settings, records: list[dict]) -> Path:
    """**追加**审计记录（JSONL，一行一条）。写失败抛 `OSError`（调用方据此中止删除）。

    为什么用追加而不是重写：审计是"只增"账本，历史记录不许被后来的操作覆盖；
    为什么 `flush + fsync`：删完文件掉电，日志还在页缓存里就等于没留痕。
    """
    p = audit_log_path(settings)
    p.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(body)
        try:
            fh.flush()
            os.fsync(fh.fileno())
        except Exception:                                     # noqa: BLE001
            # r48-silent-ok: fsync 失败时 write 已成功（数据在页缓存），审计记录已写入；fsync 是掉电加固的尽力项
            pass
    return p


def _file_size(p: Path) -> int:
    """文件字节数（不存在/不可读记 0——影响清单不许因为 stat 失败而整条丢掉）。"""
    try:
        return int(p.stat().st_size) if p.is_file() else 0
    except OSError:
        return 0


def _delete_files_of(path: str) -> list[Path]:
    """一个版本在磁盘上的两份文件（正文 md + manifest json）。

    与 `delete_run` 的旧实现**逐字同口径**（`str(path).replace(".md", ".json")`）：
    影响清单必须和真实删除操作看同一批文件，否则"清单说 2 个文件、实际删了别的"。
    """
    return [Path(path), Path(str(path).replace(".md", ".json"))]


# ---------------------------------------------------------------------------
# 版本治理：删除/归档过渡版本（用户反馈"一个综述十多个过渡版本态"）
# ---------------------------------------------------------------------------

def purge_slug(settings: Settings, slug: str) -> dict:
    """删掉一个切片的**全部**版本（行 + 正文 + 清单）。用于"分类被删除 → 其切片不复存在"。

    v1.22.0（R21-①）：用户删掉手动分类后，`col--<slug>` 的版本行还留在 `survey_runs` 里，
    文件被删/被孤立 → 下拉看不到、数据库里却有一条"点不开的版本"（W56 实测抓到
    `col--v40#v007`）。分类是用户自己可删的临时物，其综述版本没有独立生命期，
    这里一并清干净（不留副本，与本轮治理策略一致）。
    """
    conn = store.connect(settings)
    removed, files = 0, 0
    try:
        rows = conn.execute("SELECT run_id, path FROM survey_runs WHERE slug=?",
                            (slug,)).fetchall()
        # P1-6：分类被删 ⇒ 这些版本的删除同样是**不可逆**的，留痕（best-effort：
        # 分类删除是用户自己发起的显式操作，审计写不进去也照常完成删除，只喊一声）。
        if rows:
            try:
                _ts = time.strftime("%Y-%m-%dT%H:%M:%S")
                _append_audit(settings, [
                    {"at": _ts, "event": "survey_delete_intent", "op": "purge_slug",
                     "actor": "library:purge_slug", "slug": slug,
                     "run_id": r["run_id"], "path": str(r["path"] or ""),
                     "files": [{"path": str(f), "size_bytes": _file_size(f)}
                               for f in _delete_files_of(str(r["path"] or ""))],
                     "size_bytes": sum(_file_size(f)
                                       for f in _delete_files_of(str(r["path"] or ""))),
                     "pinned": False, "chosen": False, "mode": ""}
                    for r in rows])
            except OSError as e:                              # noqa: BLE001
                print(f"[runs] 审计日志写入失败（purge_slug {slug}，删除继续）：{e}",
                      flush=True)
        for r in rows:
            md = Path(str(r["path"] or ""))
            for f in (md, md.with_suffix(".json")):
                try:
                    if f.is_file():
                        f.unlink()
                        files += 1
                except OSError:
                    pass
            removed += 1
        conn.execute("DELETE FROM survey_runs WHERE slug=?", (slug,))
        conn.commit()
    finally:
        conn.close()
    _forget_run_files()
    return {"ok": True, "slug": slug, "removed": removed, "files": files}


def delete_run(settings: Settings, run_id: str, *, force: bool = False,
               archive: bool = False, audit: bool = True,
               actor: str = "library:delete_run") -> dict:
    """删除一个版本。**默认直接删文件不留副本**（v1.22.0 用户决策）。

    chosen（当前选用）/pinned（用户置顶）默认**拒绝删除**，除非 force=True。
    需要留副本时显式 `archive=True`（旧行为）。

    P1-6（C-03）：真删前先写审计（`data/audit/survey_deletions.jsonl`），
    审计写不进去就**不删**（"无审计不删除"）；删完再追加一条结果行供对账。
    `audit=False` 只给 `cleanup_runs` 用（它已经按批写过更详细的 intent 行，避免重复）。
    """
    conn = store.connect(settings)
    try:
        row = conn.execute("SELECT * FROM survey_runs WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            return {"ok": False, "error": f"没有这个版本：{run_id}"}
        if (row["chosen"] or row["pinned"]) and not force:
            return {"ok": False, "error": "该版本是当前选用或已置顶，需 force=true 才能删除"}
        moved = []
        arc = None
        if archive:
            arc = settings.data_dir / "survey_archive" / _safe_slug(row["slug"])
            arc.mkdir(parents=True, exist_ok=True)
        # F-14：删文件前必须确认**在库根内**。`row["path"]` 来自数据库，迁库/复制 DB 之后
        # 它可能指向库外路径 —— 旧实现直接 `unlink()`，等于"删掉库外文件"（第四十六轮静态确认）。
        try:
            _root = Path(settings.library_root).resolve()
            _allowed = [Path(settings.notes_dir).resolve(), Path(settings.data_dir).resolve()]
        except Exception:                                        # noqa: BLE001
            _root, _allowed = Path(settings.library_root), [Path(settings.notes_dir)]
        for _cand in (row["path"], str(row["path"]).replace(".md", ".json")):
            _rp = Path(_cand)
            try:
                _real = _rp.resolve()
            except Exception:                                    # noqa: BLE001
                _real = _rp
            if not any(_real == a or a in _real.parents for a in _allowed):
                return {"ok": False,
                        "error": f"版本文件不在库根内，已拒绝删除（疑似迁库残留）：{_cand}",
                        "refused": True}
        # ★ 删除前先留痕（失败即中止，绝不做无痕的不可逆删除）
        if audit:
            _files = _delete_files_of(str(row["path"]))
            try:
                _append_audit(settings, [{
                    "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "event": "survey_delete_intent", "op": "delete_run",
                    "actor": str(actor or ""), "slug": str(row["slug"] or ""),
                    "run_id": run_id, "path": str(row["path"] or ""),
                    "files": [{"path": str(f), "size_bytes": _file_size(f)} for f in _files],
                    "size_bytes": sum(_file_size(f) for f in _files),
                    "pinned": bool(row["pinned"]), "chosen": bool(row["chosen"]),
                    "mode": str(row["mode"] or ""), "archive": bool(archive),
                }])
            except OSError as e:                                 # noqa: BLE001
                return {"ok": False, "audit_failed": True,
                        "error": f"审计日志写入失败，已中止删除（不可逆操作必须留痕）：{e}"}
        for src in (row["path"], str(row["path"]).replace(".md", ".json")):
            p = Path(src)
            if p.is_file():
                if archive and arc is not None:
                    dst = arc / p.name
                    dst.write_bytes(p.read_bytes())
                    moved.append(str(dst))
                p.unlink()
        was_chosen = bool(row["chosen"])
        conn.execute("DELETE FROM survey_runs WHERE run_id=?", (run_id,))
        conn.commit()
        _forget_run_files()
        # v1.23.0（R22-③）：**删掉"当前选用"的那一版后必须补选**。
        # 旧实现删完就不管了，于是该切片进入"有版本但没有 chosen"的状态 → 综述页打不开、
        # W51 直接判"无版本"（本轮删试验版本时踩到）。这里自动把最新的一版设为当前。
        reselected = None
        if was_chosen:
            try:
                nxt = conn.execute(
                    "SELECT run_id FROM survey_runs WHERE slug=? AND COALESCE(mode,'')!='outline'"
                    " AND COALESCE(status,'ok')!='missing' ORDER BY seq DESC LIMIT 1",
                    (row["slug"],)).fetchone()
                if nxt:
                    choose(settings, nxt["run_id"], conn=conn)
                    reselected = nxt["run_id"]
            except Exception:
                pass
        if audit:
            try:
                _append_audit(settings, [{
                    "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "event": "survey_delete_result", "op": "delete_run",
                    "actor": str(actor or ""), "run_id": run_id, "ok": True,
                    "archived": moved, "reselected": reselected}])
            except OSError as e:                                 # noqa: BLE001
                print(f"[runs] 删除结果审计写入失败（{run_id}）：{e}", flush=True)
        return {"ok": True, "deleted": run_id, "archived": moved, "reselected": reselected}
    finally:
        conn.close()


def _cleanup_plan(settings: Settings, slug: str, *, keep: int = 5,
                  keep_chosen: bool = True, keep_pinned: bool = True) -> dict:
    """算出"清理会删哪些版本"（**只读**）——dry_run 与真删共用同一份判据。

    为什么要抽出来：影响清单与实际删除必须是**同一个算法**，否则"清单说删 3 个、
    实际删了 4 个"会让用户在不可恢复操作上失去信任。这里把旧实现的选择逻辑原样搬过来，
    只多了 run_id/路径/大小/pin/current 的描述字段。
    """
    conn = store.connect(settings)
    try:
        rows = conn.execute(
            "SELECT run_id, seq, chosen, pinned, path, created_at, COALESCE(mode,'') AS mode"
            " FROM survey_runs WHERE slug=? ORDER BY seq DESC", (slug,)).fetchall()
    finally:
        conn.close()
    real = [r for r in rows if r["mode"] != "outline"]
    skipped = [r["run_id"] for r in rows if r["mode"] == "outline"]
    # 保留集合 = **最近 keep 版** ∪ 当前选用 ∪ 置顶（置顶上限 4，故最多 keep+4+1 个）
    keep_ids: set[str] = {r["run_id"] for r in real[:keep]}
    if keep_chosen:
        keep_ids |= {r["run_id"] for r in real if r["chosen"]}
    if keep_pinned:
        keep_ids |= {r["run_id"] for r in real if r["pinned"]}
    victims, kept = [], []
    for r in real:
        if r["run_id"] in keep_ids:
            kept.append(r["run_id"])
            continue
        _files = _delete_files_of(str(r["path"] or ""))
        victims.append({
            "run_id": r["run_id"], "seq": int(r["seq"] or 0),
            "path": str(r["path"] or ""),
            "files": [{"path": str(f), "size_bytes": _file_size(f)} for f in _files],
            "size_bytes": sum(_file_size(f) for f in _files),
            "pinned": bool(r["pinned"]), "chosen": bool(r["chosen"]),
            "mode": str(r["mode"] or ""), "created_at": str(r["created_at"] or ""),
        })
    return {"slug": slug, "keep": int(keep),
            "keep_chosen": bool(keep_chosen), "keep_pinned": bool(keep_pinned),
            "before": len(rows), "after": len(keep_ids),
            "victims": victims, "kept": kept, "kept_outlines": skipped,
            "total_bytes": sum(v["size_bytes"] for v in victims)}


def cleanup_runs(settings: Settings, slug: str, *, keep: int = 5,
                 keep_chosen: bool = True, keep_pinned: bool = True,
                 archive: bool = False, dry_run: bool = False,
                 confirm: bool | None = None,
                 actor: str = "library:cleanup_runs") -> dict:
    """按策略清理过渡版本：保留 当前选用 + 置顶（≤4）+ **最近 keep 个（默认 5）**，其余**直接删除**。

    v1.22.0（用户第 4 条）：保留数从 2 改为 **5**；被删版本**不留副本**（用户明确选择）。

    v1.28.0（R27-②）：**大纲不参与清理，也不算进保留窗口**。旧实现把 `mode='outline'` 的行
    一起排序取前 keep 个 → 大纲占位，导致第 4、5 个**真版本**被当成"过渡版本"删掉。
    大纲现在有自己的家（`survey_outlines` + 文件快照），这里的旧行既不动也不删。

    第四十八轮 P1-6（扫描 C-03，**数据安全最危险入口**）：
      ① `dry_run=True` → **只返回影响清单**（run_id/路径/大小/pin/current），文件与 DB 零变化；
      ② 真删必须显式 `confirm=True`；`confirm=False` 一律拒绝并回影响清单 + hint
         （HTTP 层据此回 400）；`confirm=None` = 旧调用者（门禁 W57 / 既有测试 / 库内脚本），
         为不改变既有语义仍允许删除，但**照样强制写审计**；
      ③ 删除前先把每个待删版本写进 `data/audit/survey_deletions.jsonl`，审计写失败 ⇒ 中止删除；
      ④ 删完追加结果行（成功/失败）供对账。
    """
    plan = _cleanup_plan(settings, slug, keep=keep,
                         keep_chosen=keep_chosen, keep_pinned=keep_pinned)
    _base = {"slug": slug, "keep": plan["keep"], "before": plan["before"],
             "after": plan["after"], "kept": plan["kept"],
             "kept_outlines": plan["kept_outlines"],
             "total_bytes": plan["total_bytes"], "archive": bool(archive)}
    if plan["before"] == 0:
        return {"ok": True, "removed": [], "dry_run": bool(dry_run), **_base}
    if dry_run:
        return {"ok": True, "dry_run": True, "would_remove": plan["victims"],
                "removed": [], **_base,
                "hint": "dry_run：文件与数据库均未变化。确认删除时带 confirm=true 再调一次。"}
    if confirm is False:
        return {"ok": False, "dry_run": False, "need_confirm": True,
                "would_remove": plan["victims"], "removed": [], **_base,
                "error": "批量删除综述版本不可恢复，需要显式 confirm=true",
                "hint": ("① 先 dry_run=true 拿影响清单；② 用户确认后带 confirm=true 重发。"
                         "被删版本不进回收站、不留副本。")}
    # ★ 删除前先留痕：每一条待删版本一行 intent（失败即中止，不做无痕删除）
    if confirm is None and plan["victims"]:
        # `confirm=None` = 第四十八轮之前的直接调用者（qa tasks W57 / 既有测试 / 库内脚本）。
        # 为不改既有语义仍放行，但**必须喊出来**：新代码一律显式传 confirm=True/False。
        print(f"[runs] cleanup_runs 未显式传 confirm（旧调用者兼容执行，已写审计）："
              f"slug={slug} 待删 {len(plan['victims'])} 版", flush=True)
    _log = None
    if plan["victims"]:
        _ts = time.strftime("%Y-%m-%dT%H:%M:%S")
        try:
            _log = _append_audit(settings, [{
                "at": _ts, "event": "survey_delete_intent", "op": "cleanup",
                "actor": str(actor or ""), "slug": slug, "keep": plan["keep"],
                "run_id": v["run_id"], "seq": v["seq"], "path": v["path"],
                "files": v["files"], "size_bytes": v["size_bytes"],
                "pinned": v["pinned"], "chosen": v["chosen"], "mode": v["mode"],
                "created_at": v["created_at"], "archive": bool(archive),
            } for v in plan["victims"]])
        except OSError as e:                                     # noqa: BLE001
            return {"ok": False, "audit_failed": True, "removed": [], **_base,
                    "error": f"审计日志写入失败，已中止删除（不可逆操作必须留痕）：{e}"}
    removed, kept, failed = [], list(plan["kept"]), []
    for v in plan["victims"]:
        res = delete_run(settings, v["run_id"], force=True, archive=archive,
                         audit=False, actor=actor)
        if res.get("ok"):
            removed.append(v["run_id"])
        else:
            kept.append(v["run_id"])
            failed.append({"run_id": v["run_id"],
                           "error": str(res.get("error") or res)})
    if _log is not None:
        try:
            _append_audit(settings, [{
                "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "cleanup_done",
                "op": "cleanup", "actor": str(actor or ""), "slug": slug,
                "keep": plan["keep"], "removed": removed,
                "failed": failed, "kept": kept, "archive": bool(archive)}])
        except OSError as e:                                     # noqa: BLE001
            print(f"[runs] 清理结果审计写入失败（{slug}）：{e}", flush=True)
    return {"ok": not failed, "slug": slug, "removed": removed, "kept": kept,
            "kept_outlines": plan["kept_outlines"], "before": plan["before"],
            "after": len(kept), "dry_run": False, "total_bytes": plan["total_bytes"],
            "archived": bool(archive), "failed": failed,
            "audit_log": str(_log) if _log is not None else ""}



# ---------------------------------------------------------------------------
# 引用编号：正文 [[@key]] → [n]，并给出文末参考文献表
# ---------------------------------------------------------------------------

_RE_CITE = re.compile(r"\[\[@([^\]]+)\]\]")


def number_citations(settings: Settings, markdown: str, *, run: dict | None = None,
                     doc_ids: list[str] | None = None) -> dict:
    """按**首次出现顺序**给引用编号，返回 (带 [n] 的正文, 参考文献表)。

    只在渲染期编号：落盘的 md 仍保留 `[[@key]]`（机器可读，便于重编/对比）。
    """
    keys = _RE_CITE.findall(markdown or "")
    order: list[str] = []
    for k in keys:
        k = k.strip()
        if k and k not in order:
            order.append(k)
    num = {k: i + 1 for i, k in enumerate(order)}
    ids = set(doc_ids or [])
    # run 里同时存了 paper_keys_json 与 doc_ids_json（同序）→ 直接给出 key→doc 映射
    key2doc: dict[str, str] = {}
    if run:
        try:
            pks = json.loads(run.get("paper_keys_json") or "[]")
            dids = json.loads(run.get("doc_ids_json") or "[]")
            if len(pks) == len(dids):
                key2doc = {str(k): str(d) for k, d in zip(pks, dids)}
        except Exception:
            key2doc = {}
    refs = []
    for k in order:
        info = {"n": num[k], "key": k, "doc_id": "", "title": "", "authors": [],
                "venue": "", "year": "", "doi": ""}
        doc_id = key2doc.get(k) or _key_to_doc(settings, k, ids)
        if doc_id:
            info["doc_id"] = doc_id
            try:
                meta = F.read_meta(settings, *F.split_doc_id(doc_id))
            except Exception:
                meta = None
            if meta:
                info.update({"title": meta.get("title", ""),
                             "authors": meta.get("authors") or [],
                             "venue": meta.get("venue", ""), "year": meta.get("year", ""),
                             "doi": meta.get("doi", "")})
        refs.append(info)
    body = _RE_CITE.sub(lambda m: f"[[{num.get(m.group(1).strip(), '?')}]]", markdown or "")
    unresolved = sum(1 for r in refs if r.get("unresolved"))
    return {"markdown": body, "refs": refs, "unresolved": unresolved, "citations": len(refs)}


_KEY_INDEX: dict[str, dict] = {}


def _key_index(settings: Settings) -> dict[str, str]:
    """bibkey → doc_id 的全库索引（内存缓存，按 papers 目录 mtime 失效）。

    为什么必须缓存：旧实现每解析一个引用键就 `store.connect()` + 对 6.7 万行 chunks 做
    `LIKE '%key%'` 全表扫描 + 读一次 meta.json。实测一页综述（41 条引用）耗时 **125 秒**，
    前端表现为"综述页卡死/乱"。改为：一次扫 1405 篇 meta 建索引（<1s），之后纯内存查表。
    """
    key = str(settings.papers_dir)
    # 只 stat 一次 papers/ 根目录 + 5 分钟 TTL：原来每次调用都要遍历 1405 个 meta.json 取
    # 最大 mtime（≈0.9 s/次 × 41 次调用 = 40 s），是 126 秒耗时的主因之一。
    try:
        stamp = settings.papers_dir.stat().st_mtime
    except Exception:
        stamp = 0.0
    now = time.time()
    hit = _KEY_INDEX.get(key)
    if hit and hit.get("_stamp") == stamp and (now - hit.get("_at", 0)) < 300:
        return hit["map"]
    mapping: dict[str, str] = {}
    # 首选 SQLite（`documents` 里已有 bibkey / paper_id）：一次查询 ~10 ms，
    # 比读 1405 个 meta.json（drvfs 上约 5.6 s）快两个数量级。
    try:
        conn = store.connect(settings)
        for row in conn.execute("SELECT doc_id, paper_id, bibkey FROM documents"):
            doc_id = row["doc_id"]
            for cand in (row["bibkey"], row["paper_id"]):
                if cand:
                    mapping.setdefault(str(cand).lower(), doc_id)
    except Exception:
        mapping = {}
    if not mapping:                      # 兜底：扫 meta.json
        try:
            for mp in settings.papers_dir.glob("*/*/meta.json"):
                try:
                    meta = json.loads(mp.read_text(encoding="utf-8"))
                except Exception:
                    continue
                doc_id = f"{meta.get('domain') or mp.parent.parent.name}/{meta.get('id') or mp.parent.name}"
                for cand in (meta.get("bibkey"), mp.parent.name, meta.get("id")):
                    if cand:
                        mapping.setdefault(str(cand).lower(), doc_id)
        except Exception:
            pass
    _KEY_INDEX[key] = {"_stamp": stamp, "_at": now, "map": mapping}
    return mapping


def _key_to_doc(settings: Settings, key: str, allowed: set[str] | None = None) -> str:
    """引用键 → doc_id：domain/id 直取 → 允许集后缀匹配 → bibkey 内存索引。"""
    k = (key or "").strip()
    if not k:
        return ""
    if "/" in k and (k.split("/", 1)[0] in ("model-perf", "dc-network", "optical-interconnect")):
        return k if (not allowed or k in allowed) else ""
    if allowed:
        for doc in allowed:
            if doc.endswith("/" + k):
                return doc
    return _key_index(settings).get(k.lower(), "")


def churn_map(settings: Settings, conn: sqlite3.Connection | None = None) -> list[dict]:
    """切片 → 过期程度（红/黄/绿）。**纯读表，毫秒级**（口径见 `slices.churn_vs_baseline`）。

    阈值（用户 2026-11-09 拍板）：≤5% 绿 · 5–10% 黄（建议更新）· >10% 红（强烈建议更新）。
    `pct is None` = 该切片还没有选用版本，谈不上"过期"。
    """
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        rows = conn.execute(
            "SELECT slug, title, papers_cnt, base_papers, churn_sym, churn_pct, churn_at,"
            " churn_new FROM survey_slices ORDER BY papers_cnt DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            pct = d.get("churn_pct")
            if pct is None:
                level = "none"
            elif pct <= 5:
                level = "green"
            elif pct <= 10:
                level = "yellow"
            else:
                level = "red"
            d["level"] = level
            out.append(d)
        return out
    finally:
        if own:
            conn.close()
