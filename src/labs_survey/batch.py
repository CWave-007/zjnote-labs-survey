"""批量编译：一次把全部切片跑完（并发，且只加载一次语料）。

为什么要"一次加载 1405 篇再编译"：`compile_slice` 本身不便宜，但如果每个切片都重新
`load_papers()`（读 1405 个 note.md），38 个切片就是 5 万次文件读取——纯浪费。
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from labs_core.config import Settings
from labs_core import store
from labs_llm import prompts
from labs_survey import compare as compare_mod
from labs_survey import compile as compile_mod
from labs_survey import runs as runs_mod
from labs_survey import slices as slices_mod


def compile_all(settings: Settings, *, workers: int = 3, only: list[str] | None = None,
                use_llm: bool = True, with_outline: bool = False,
                progress=None) -> dict:
    """批量编译。

    `with_outline=True`（v1.21.0）：先给每个切片生成大纲（确定性兜底/LLM），再按大纲成文。
    为什么重要：不带大纲时正文只有"引言/发展脉络/代表研究/小结"，**没有「子主题」一节**，
    深度维度只有 2/3 → 用户看到的就是"综述像列表、不像综述"（W51 的深度分项实测 0.33）。
    """
    t0 = time.time()
    papers = slices_mod.load_papers(settings)
    all_slices = slices_mod.build_slices(settings, papers, settings.survey)
    if only:
        all_slices = [s for s in all_slices if s["slug"] in set(only)]
    slices_mod.register(settings, all_slices, settings.survey)

    from labs_llm.client import LazyLLM

    # F-09：不写大纲（with_outline=False）时根本用不到模型；惰性代理只在真调用时建连接
    shared = LazyLLM(settings)      # 共享连接；客户端内部有 DB 锁
    done = 0
    rows: list[dict] = []

    def work(s: dict) -> dict:
        try:
            _outline = None
            if with_outline:
                from labs_survey import outline as _ol
                try:
                    _outline = _ol.build_outline(settings, s, shared, use_llm=use_llm)
                except Exception:
                    _outline = None
            res = compile_mod.compile_slice(settings, s, llm=shared, use_llm=use_llm,
                                            outline=_outline)
            m = compare_mod.metrics(res.markdown, res.allowed, s["papers"])
            run = runs_mod.save(
                settings, slug=s["slug"], title=s["title"], markdown=res.markdown,
                sections=res.sections, info=res.info, problems=res.problems, metrics=m,
                allowed=res.allowed, mode="full",
                input_fingerprint=slices_mod.fingerprint(s["papers"]),
                spec_hash=slices_mod.spec_hash(settings.survey),
                paper_keys=[p["ckey"] for p in s["papers"]],
                doc_ids=[p["doc_id"] for p in s["papers"]],
                profile=settings.route("survey_compile").get("profile", ""),
                model=settings.route("survey_compile").get("model", ""),
                prompt_version=prompts.PROMPT_VERSION)
            return {"slug": s["slug"], "kind": s["kind"], "papers": len(s["papers"]),
                    "run_id": run["run_id"], "metrics": m,
                    "llm": res.llm_used, "problems": len(res.problems)}
        except Exception as e:
            return {"slug": s["slug"], "error": f"{type(e).__name__}: {str(e)[:160]}"}

    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = {ex.submit(work, s): s for s in all_slices}
            for f in as_completed(futs):
                done += 1
                r = f.result()
                rows.append(r)
                if progress:
                    progress(done, len(all_slices), r)
                else:
                    tag = "✓" if "error" not in r else "✗"
                    print(f"  [{time.strftime('%H:%M:%S')}] {done}/{len(all_slices)} {tag} "
                          f"{r['slug']}"
                          + (f" 引用{(r.get('metrics') or {}).get('citations')}" if "error" not in r
                             else f" {r['error'][:80]}"), flush=True)
    finally:
        shared.close()

    ok = [r for r in rows if "error" not in r]
    summary = {
        "slices": len(all_slices), "ok": len(ok), "failed": len(rows) - len(ok),
        "elapsed_s": round(time.time() - t0, 1),
        "whitelist_violations": sum((r["metrics"] or {}).get("out_of_whitelist", 0) for r in ok),
        "avg_score": round(sum((r["metrics"] or {}).get("score", 0) for r in ok) / max(1, len(ok)), 2),
        "avg_prose_anchored": round(sum((r["metrics"] or {}).get("prose_anchored_ratio", 0)
                                        for r in ok) / max(1, len(ok)), 3),
        "rows": rows,
    }
    return summary


def compare_with_legacy(settings: Settings) -> dict:
    """把每个切片的 legacy（v0.1 正文）与最新版本放在一起比。"""
    conn = store.connect(settings)
    try:
        rows = conn.execute(
            "SELECT slug, title, kind, papers_cnt FROM survey_slices ORDER BY papers_cnt DESC"
        ).fetchall()
        out = []
        for r in rows:
            legacy = conn.execute(
                "SELECT run_id, metrics_json FROM survey_runs WHERE slug=? AND mode='legacy'",
                (r["slug"],)).fetchone()
            latest = conn.execute(
                "SELECT run_id, mode, seq, metrics_json, created_at FROM survey_runs "
                "WHERE slug=? AND mode!='legacy' ORDER BY seq DESC LIMIT 1", (r["slug"],)).fetchone()
            out.append({
                "slug": r["slug"], "title": r["title"], "kind": r["kind"],
                "papers": r["papers_cnt"],
                "legacy": _metrics(legacy),
                "latest": _metrics(latest),
                "latest_run": (latest["run_id"] if latest else None),
                "latest_at": (latest["created_at"] if latest else None),
            })
        return {"rows": out}
    finally:
        conn.close()


def _metrics(row) -> dict | None:
    if not row:
        return None
    import json
    try:
        return json.loads(row["metrics_json"] or "{}")
    except Exception:
        return {}


def render_compare_md(data: dict) -> str:
    rows = data["rows"]
    has_legacy = [r for r in rows if r["legacy"]]
    has_latest = [r for r in rows if r["latest"]]
    lines = [
        "# 综述重生对比（legacy v0.1 vs v1.0）", "",
        f"- 切片总数：{len(rows)}",
        f"- 有 legacy 版本：{len(has_legacy)}",
        f"- 有 v1.0 版本：{len(has_latest)}", "",
        "指标口径：引用数=正文 `[[@key]]` 总数；未锚定=引言/小结中无引用的句子占比；"
        "代表段覆盖=代表研究小节里带锚点的条目占比；违规=引用切片外论文的条数；"
        "综合分=50×散文锚定率 + 30×代表段覆盖 + 20×引用覆盖 − 10×违规。", "",
        "| 切片 | 篇数 | legacy 引用 | legacy 未锚定 | v1.0 引用 | v1.0 未锚定 | 代表段覆盖 | 违规 | 综合分 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lg = r["legacy"] or {}
        lt = r["latest"] or {}
        lines.append(
            f"| `{r['slug']}` | {r['papers']} | {lg.get('citations', '—')} | "
            f"{_pct(lg.get('unanchored_ratio'))} | {lt.get('citations', '—')} | "
            f"{_pct(lt.get('unanchored_ratio'))} | {_pct(lt.get('rep_coverage'), 0)} | "
            f"{lt.get('out_of_whitelist', '—')} | {lt.get('score', '—')} |")
    return "\n".join(lines) + "\n"


def _pct(x, digits=1):
    if x is None:
        return "—"
    return f"{float(x) * 100:.{digits}f}%"
