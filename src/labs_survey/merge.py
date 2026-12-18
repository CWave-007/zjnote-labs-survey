"""增量提案（MergeEngine）：新文献 → 受影响章节 → 提案 → 用户裁决 → 新版本。

关键取舍：
  · 只对**受影响的小节**做 LLM 提案（不是整篇重写），省 token 也省用户审阅时间；
  · 骨架类小节（发展脉络/代表研究/参考文献）由数据确定性重算，不走 LLM —— 它们不该被"提议"；
  · 裁决结果一条条落 survey_changes，最终 `apply` 一次性生成新 run（可回溯）。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3

from labs_core.config import Settings
from labs_core import store
from labs_survey import compile as compile_mod
from labs_survey import runs as runs_mod
from labs_survey import slices as slices_mod

LLM_SECTIONS = {"intro": "一、引言", "outlook": "四、小结与研究展望"}


def _new_papers(run: dict, papers: list[dict]) -> list[dict]:
    """老版本没记录 doc_ids 时无法精确判定 → 保守视为"全部可更新"（提案仍需人工裁决）。"""
    old = set(run.get("doc_ids") or [])
    if not old:
        return list(papers)
    return [p for p in papers if p["doc_id"] not in old]


def propose(settings: Settings, slug: str, llm=None, *, create_llm: bool = True) -> dict:
    """为某切片生成增量提案（pending）。返回 {proposals, new_papers, run_id}。"""
    conn = store.connect(settings)
    try:
        base = runs_mod.current(settings, slug, conn=conn)
        all_papers = slices_mod.load_papers(settings)
        # v1.19.0（R18-③）：归档的旧切片也要能生成增量提案（页面不再展示，但历史版本仍在）
        by_slug = {s["slug"]: s for s in slices_mod.build_slices(
            settings, all_papers, settings.survey, with_legacy=True)}
        s = by_slug.get(slug)
        if not s:
            return {"error": f"切片不存在: {slug}", "proposals": []}
        if not base:
            return {"error": "该切片还没有历史版本，请先 compile", "proposals": []}

        new = _new_papers(base, s["papers"])
        if not new:
            return {"run_id": base["run_id"], "new_papers": [], "proposals": [],
                    "note": "自上次版本以来没有新文献"}

        owned = None
        if llm is None and create_llm:
            # F-09：惰性构造 —— 若这次合并最终没走到模型（例如无新文献/全部失败），
            # 就不会因为"没有密钥"而在入口直接抛 ProviderError。
            from labs_llm.client import LazyLLM
            llm = owned = LazyLLM(settings, conn)
        proposals = []
        try:
            for sec, display in LLM_SECTIONS.items():
                existing = (base.get("sections") or {}).get(sec, "")
                text, problems = compile_mod.propose_section(
                    settings, s, sec, existing, new, llm)
                # v1.42.2（D25）：提案同样要归一化引用键，否则"锚点不在库内"（W53 红）
                text = compile_mod.normalize_cites(text, s["papers"])
                if not text:
                    proposals.append({
                        "entry_id": _eid(slug, sec, base["run_id"]), "section": sec,
                        "section_display": display, "change_type": "flag",
                        "text": "", "problems": problems, "decision": "pending",
                        "diff": [], "note": "LLM 未能生成提案（保留原文）",
                    })
                    continue
                d = _diff_only(existing, text)
                proposals.append({
                    "entry_id": _eid(slug, sec, base["run_id"]), "section": sec,
                    "section_display": display,
                    "change_type": "modify" if existing else "add",
                    "text": text, "problems": problems, "decision": "pending",
                    "diff": d,
                    "evidence_keys": sorted({k for k in compile_mod.RE_CIT.findall(text)}),
                })
        finally:
            if owned is not None:
                owned.close()

        # 落库（同 run + 同 section 覆盖旧的 pending 提案）
        for p in proposals:
            conn.execute(
                "INSERT OR REPLACE INTO survey_changes(entry_id, run_id, slug, section,"
                " change_type, evidence_keys, diff_summary, decision, proposal_json)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (p["entry_id"], base["run_id"], slug, p["section"], p["change_type"],
                 json.dumps(p.get("evidence_keys") or [], ensure_ascii=False),
                 json.dumps(p.get("diff") or [], ensure_ascii=False), "pending",
                 json.dumps(p, ensure_ascii=False)))
        conn.commit()
        return {"run_id": base["run_id"], "slug": slug, "new_papers": [
            {"doc_id": p["doc_id"], "title": p["title"], "year": p["year"]} for p in new],
            "proposals": proposals}
    finally:
        conn.close()


def _eid(slug: str, section: str, run_id: str) -> str:
    return hashlib.sha1(f"{slug}|{section}|{run_id}".encode()).hexdigest()[:16]


def _diff_only(a: str, b: str) -> list[str]:
    import difflib
    return [l for l in difflib.unified_diff((a or "").splitlines(), (b or "").splitlines(),
                                            fromfile="current", tofile="proposed", lineterm="", n=1)][:300]



def purge_proposals(settings: Settings, slug: str, *, stale_only: bool = True,
                    keep_last: int = 1, conn: sqlite3.Connection | None = None) -> dict:
    """删除某个切片的**过期提案**（第四十四轮 D3）。

    "过期"= `run_id` 不是当前版本（`list_proposals` 用同一判据打 `stale` 标记）。
    `stale_only=True` 时保留最新 `keep_last` 条过期提案作审计，其余删掉；
    返回 `{ok, removed, kept}`。没有 `survey_changes` 表时安全返回。
    """
    own = conn is None
    conn = conn or store.connect(settings)
    removed = kept = 0
    try:
        rows = list_proposals(settings, slug, conn=conn)
        stale = [r for r in rows if r.get("stale")]
        # 表的主键是 `entry_id`（不是 rowid；`SELECT *` 不带隐式 rowid）
        stale.sort(key=lambda r: str(r.get("decided_at") or ""), reverse=True)
        victims = stale[keep_last:] if stale_only else stale
        for r in victims:
            conn.execute("DELETE FROM survey_changes WHERE entry_id=?", (r.get("entry_id"),))
            removed += 1
        kept = len(stale) - removed
        conn.commit()
    except sqlite3.OperationalError:
        return {"ok": False, "error": "survey_changes 表不存在", "removed": 0, "kept": 0}
    finally:
        if own:
            conn.close()
    return {"ok": True, "slug": slug, "removed": removed, "kept": kept}

def list_proposals(settings: Settings, slug: str, *, decision: str | None = None,
                   conn: sqlite3.Connection | None = None) -> list[dict]:
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        q = "SELECT * FROM survey_changes WHERE slug=?"
        args: list = [slug]
        if decision:
            q += " AND decision=?"
            args.append(decision)
        q += " ORDER BY rowid DESC"
        # v1.23.0（R22-③）：**提案要能被判"过期"**。
        # 旧实现只按 slug 列，用户编译了新版本之后，界面上还挂着上一版生成的提案；
        # 点"接受 → 应用"时 `apply()` 按 `run_id = 当前版本` 过滤 → 一条都匹配不上 →
        # 只回一句"没有已接受的提案"（实测正是 `parent_run` 全库为 0 的原因）。
        try:
            cur = runs_mod.current(settings, slug, conn=conn)
            cur_id = (cur or {}).get("run_id")
        except Exception:
            cur_id = None
        out = []
        for r in conn.execute(q, args).fetchall():
            d = dict(r)
            try:
                d["proposal"] = json.loads(d.get("proposal_json") or "{}")
            except Exception:
                d["proposal"] = {}
            d.pop("proposal_json", None)
            d["base_run_id"] = d.get("run_id")
            d["stale"] = bool(cur_id and d.get("run_id") and d["run_id"] != cur_id)
            out.append(d)
        return out
    finally:
        if own:
            conn.close()


def decide(settings: Settings, entry_id: str, decision: str, *, edited_text: str | None = None,
           conn: sqlite3.Connection | None = None) -> bool:
    if decision not in ("accepted", "rejected"):
        raise ValueError("decision 只能是 accepted / rejected")
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        row = conn.execute("SELECT * FROM survey_changes WHERE entry_id=?", (entry_id,)).fetchone()
        if not row:
            return False
        payload = json.loads(row["proposal_json"] or "{}")
        if edited_text is not None:
            payload["text"] = edited_text
            payload["edited"] = True
        conn.execute("UPDATE survey_changes SET decision=?, decided_at=?, proposal_json=?"
                     " WHERE entry_id=?",
                     (decision, store.now(), json.dumps(payload, ensure_ascii=False), entry_id))
        conn.commit()
        return True
    finally:
        if own:
            conn.close()


def _assemble_markdown(title: str, sections: dict, n_papers: int, n_reps: int) -> str:
    """按 `compile_slice` 的**同一套标题结构**把 sections 拼成 markdown。

    v1.41.0（B8 收尾）：`apply` 在 `compile_slice` 之后还要覆盖若干节（被接受的提案、
    从 base 逐字继承的未改动节），如果此时不重新拼 markdown，落库的 md 就与 sections 不一致
    —— 实测 v023：sections 里有 `groups`(5,526 字)、md 里没有；`outlook` sections 2,334 字、md 里是骨架 166 字。
    页面读 sections、导出读 markdown，两份内容打架。

    结构必须与 `compile_slice` 逐字一致（`groups` 存在与否决定标题编号），所以这里照抄它的两套模板。
    """
    head = [f"# {title}", "",
            "> 自动生成综述：骨架由库内 note.md 字段汇编，引言/小结可由 LLM 串联；"
            f"论文 {n_papers} 篇 · 代表 {n_reps} 篇。", ""]
    g = str(sections.get("groups") or "").strip()
    if g:
        body = "\n\n".join(head + [
            "## 一、引言", "", str(sections.get("intro") or ""), "",
            "## 二、子主题（按大纲）", "", g, "",
            "## 三、发展脉络（按年份）", "", str(sections.get("timeline") or ""), "",
            "## 四、代表研究", "", str(sections.get("reps") or ""), "",
            "## 五、小结与研究展望", "", str(sections.get("outlook") or ""), "",
        ])
    else:
        body = "\n\n".join(head + [
            "## 一、引言", "", str(sections.get("intro") or ""), "",
            "## 二、发展脉络（按年份）", "", str(sections.get("timeline") or ""), "",
            "## 三、代表研究", "", str(sections.get("reps") or ""), "",
            "## 四、小结与研究展望", "", str(sections.get("outlook") or ""), "",
        ])
    return body + "\n## 参考文献\n\n" + str(sections.get("refs") or "（无）") + "\n"


def apply(settings: Settings, slug: str, *, conn: sqlite3.Connection | None = None) -> dict:
    """把已 accepted 的提案写成新版本（骨架部分确定性重算）。"""
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        base = runs_mod.current(settings, slug, conn=conn)
        if not base:
            return {"error": "无基础版本"}
        sections = dict(base.get("sections") or {})
        accepted = []
        # v1.41.0（B8/B49-b）：**拒绝"把整节替换成一小段"的提案**。
        # 实测事故：`tax__computer_science` 的 intro 提案只有 **149 字**，而当前版本引言 **1,436 字**；
        # `apply` 直接整节覆盖 ⇒ 用户点"接受"之后引言只剩一小段，综合分从 84.8 掉到 66.78。
        # 提案的语义是"章节级重写"，重写结果比原文短到 40% 以下几乎必然是**截断/模板回退**，
        # 这种情况不能静默生效：记进 problems 并**跳过该条**（其余提案照常应用）。
        _skipped: list[dict] = []
        for r in conn.execute(
                "SELECT * FROM survey_changes WHERE slug=? AND run_id=? AND decision='accepted'",
                (slug, base["run_id"])).fetchall():
            payload = json.loads(r["proposal_json"] or "{}")
            _txt = str(payload.get("text") or "")
            if not _txt:
                continue
            _sec = r["section"]
            _old = str(sections.get(_sec) or "")
            if len(_old) >= 300 and len(_txt) < max(120, int(len(_old) * 0.4)):
                _skipped.append({"section": _sec, "old_len": len(_old), "new_len": len(_txt),
                                 "why": "提案文本比当前章节短于 40%（疑似截断/模板回退），已跳过"})
                continue
            sections[_sec] = _txt
            accepted.append(_sec)
        if not accepted:
            # v1.23.0（R22-③）：把"为什么不行"说清楚——绝大多数情况是提案基于旧版本。
            def _cnt(sql: str, *args) -> int:
                return int(conn.execute(sql, args).fetchone()[0] or 0)
            stale_acc = _cnt("SELECT COUNT(*) FROM survey_changes WHERE slug=? AND decision='accepted'"
                             " AND COALESCE(run_id,'')!='' AND run_id!=?", slug, base["run_id"])
            pending_now = _cnt("SELECT COUNT(*) FROM survey_changes WHERE slug=? AND decision='pending'"
                               " AND run_id=?", slug, base["run_id"])
            stale_pending = _cnt("SELECT COUNT(*) FROM survey_changes WHERE slug=? AND decision='pending'"
                                 " AND COALESCE(run_id,'')!='' AND run_id!=?", slug, base["run_id"])
            if stale_acc:
                return {"error": (f"有 {stale_acc} 条已接受的提案是基于更早版本生成的，"
                                  f"当前版本已是 {base['run_id']}；请重新「增量提案」后再接受"),
                        "accepted": [], "stale": stale_acc}
            if pending_now:
                return {"error": f"当前版本还有 {pending_now} 条待裁决提案（先点「接受」再应用）",
                        "accepted": [], "pending": pending_now}
            if stale_pending:
                return {"error": (f"已有 {stale_pending} 条提案是基于更早版本生成的（已过期），"
                                  f"接受也不会生效；请按当前版本重新「增量提案」"),
                        "accepted": [], "stale_pending": stale_pending}
            if _skipped:
                # v1.41.0：**别把"提案被质量闸挡下"说成"没有提案"**。
                return {"error": (f"有 {len(_skipped)} 条已接受的提案被质量闸挡下（提案文本比当前章节"
                                  f"短于 40%，疑似截断/模板回退），未生成新版本"),
                        "accepted": [], "skipped": _skipped}
            return {"error": "没有已接受的提案", "accepted": []}

        all_papers = slices_mod.load_papers(settings)
        # v1.19.0（R18-③）：同上——归档旧切片也要能合并提案
        by_slug = {s["slug"]: s for s in slices_mod.build_slices(
            settings, all_papers, settings.survey, with_legacy=True)}
        s = by_slug.get(slug)
        if not s:
            return {"error": f"切片不存在: {slug}"}

        # v1.41.0（B8 根因）：**把当前大纲传进去**。
        # 不传的话 `compile_slice` 走"无 groups"分支 —— 它既不生成「二、子主题（按大纲）」，
        # 也会用**不含 groups 的标题编号**拼 markdown，于是：
        #   ① base 的 `groups` 被整节丢掉（原来靠事后 setdefault 补，但 markdown 已经错位）；
        #   ② 保存的 markdown 与 sections 不一致（页面读 sections、导出读 markdown，两者会打架）。
        # 传大纲后 compile 自己产出 group_md，标题编号与 markdown 天然一致。
        _outline = None
        try:
            from labs_survey import outline_store as _os
            _ol = _os.get(settings, slug)
            # ⚠ `outline_store.get()` 返回的是**包装层**（slug/title/valid/papers/outline…），
            # 真正的 `groups` 在 `_ol["outline"]` 里。第一版我直接把包装层传给了 `compile_slice`，
            # 于是它找不到 groups —— 靠"实测 groups n=0"才发现（见 v1.41.0 自检记录）。
            _outline = (_ol or {}).get("outline") if isinstance(_ol, dict) else None
            if not isinstance(_outline, dict):
                _outline = _ol if isinstance(_ol, dict) and "groups" in _ol else None
        except Exception:
            _outline = None
        res = compile_mod.compile_slice(settings, s, llm=None, use_llm=False,
                                       only_sections=["intro", "timeline", "reps", "outlook"],
                                       parent_sections=sections, outline=_outline)
        # 被接受的 LLM 段必须保留（compile_slice 的 fallback 已从 parent_sections 取）
        res.sections.update({k: sections[k] for k in accepted if k in sections})
        # v1.41.0（B8 / B49-b）：**未改动的章节必须逐字继承，不能被骨架覆盖**。
        # 实测同一切片相邻两版（`tax__computer_science` seq21 full → seq22 incremental）：
        #   intro   1436 → **149**（被一条 149 字的短提案整节覆盖）
        #   outlook 1454 → **166**（未被接受，却被 `use_llm=False` 的**骨架**覆盖）
        #   groups  5526 → **丢失**（`compile_slice(only_sections=…)` 本来就不产出这一节）
        # 语义上"增量"= 只重写受影响章节、其余原样保留。所以：
        #   · 被接受的节 = 提案文本（上面已 update）；
        #   · `refs` 由编译重算（参考表跟随切片论文集变化，这是增量必须刷新的部分）；
        #   · **其余节一律从 base 逐字继承**，编译产出只在 base 没有该节时兜底。
        for _k, _v in sections.items():
            if _k in accepted or _k == "refs":
                continue
            if str(_v or "").strip():
                res.sections[_k] = _v
        # 仍未覆盖到的（base 也没有的）才用编译结果，保证不出现空节
        for _k, _v in sections.items():
            res.sections.setdefault(_k, _v)
        res.info["mode"] = "incremental"
        # v1.41.0（B8 收尾）：sections 已定稿 ⇒ **按同一结构重建 markdown**，保证落库的两份内容一致。
        try:
            res.markdown = _assemble_markdown(
                s["title"], res.sections,
                n_papers=len(s.get("papers") or []),
                n_reps=int((res.info.get("rep_count") or 0)) or len(s.get("papers") or []))
        except Exception:
            pass
        from labs_survey import compare as compare_mod
        # v1.41.0（B9）：**必须把 papers 传进去**，否则「覆盖 / 时效」两维拿不到数据。
        # 旧调用是 `metrics(markdown, allowed)` —— 与 API 编译路径（`app.py` 里传了 papers）
        # 口径不一致：同一份 markdown 在 apply 里算出的分比在 API 里算出的低。
        # 实测 seq21(full, 带 papers) 84.8 vs seq24(apply, 不带) 77.37，
        # 分项差异全在 coverage 0.76→0.70、freshness 0.95→0.85 —— 正是少传 papers 的后果。
        m = compare_mod.metrics(res.markdown, res.allowed, s.get("papers") or None)
        run = runs_mod.save(
            settings, slug=slug, title=s["title"], markdown=res.markdown,
            sections=res.sections, info=res.info, problems=res.problems, metrics=m,
            allowed=res.allowed, mode="incremental", parent_run=base["run_id"],
            input_fingerprint=slices_mod.fingerprint(s["papers"]),
            spec_hash=slices_mod.spec_hash(settings.survey),
            paper_keys=[p["ckey"] for p in s["papers"]],
            doc_ids=[p["doc_id"] for p in s["papers"]],
            profile=base.get("profile") or "", model=base.get("model") or "",
            conn=conn)
        # v1.41.0（M.6）：**把被消费掉的提案标成 `applied`**。
        # 旧实现只在 survey_changes 里**另插**一条 `applied` 汇总行，被用掉的那些 `accepted` 行
        # 原样留着 —— 于是下次 apply 会一直报"有 N 条已接受的提案是基于更早版本生成的"
        # （提示本身没错，但那是历史噪音，会让用户以为还有待办）。
        try:
            conn.execute(
                "UPDATE survey_changes SET decision='applied', decided_at=?"
                " WHERE slug=? AND run_id=? AND decision='accepted'",
                (store.now(), slug, base["run_id"]))
        except Exception:
            pass
        # 动作留痕：把 accepted 记录挂到新 run 上
        conn.execute(
            "INSERT INTO survey_changes(entry_id, run_id, slug, section, change_type, decision,"
            " decided_at, proposal_json) VALUES(?,?,?,?,?,?,?,?)",
            (hashlib.sha1(f"apply|{run['run_id']}".encode()).hexdigest()[:16], run["run_id"],
             slug, ",".join(accepted), "modify", "applied", store.now(),
             json.dumps({"accepted_sections": accepted, "parent": base["run_id"]},
                        ensure_ascii=False)))
        conn.commit()
        return {"run": run, "accepted": accepted, "skipped": _skipped}
    finally:
        if own:
            conn.close()
