"""多候选与对比：同一切片生成 N 个候选（可跨 provider），用客观指标 + 章节级 diff 帮用户敲定。

指标刻意选"可复算、可解释"的：
  引用覆盖（有锚点句占比）、白名单违规数、未锚定句占比、参考文献数、正文词数、
  每千字引用密度、LLM 段占比。全部不依赖 LLM 打分，因此同样输入必定同样结果。
"""
from __future__ import annotations

import difflib
import re

from labs_core.config import Settings
from labs_survey import compile as compile_mod
from labs_survey import runs as runs_mod

RE_CIT = compile_mod.RE_CIT
_SENT = re.compile(r"[。！？.!?]\s*")


def _split_sentences(text: str) -> list[str]:
    """切句（v1.54.0 修复）：先保护 `[[@key]]`、小数/版本号与常见缩写里的 `.`。

    旧实现直接用 `[。！？.!?]` 切句：`[[@2612.13394]]` 的 `.` 被当句号，引用键被切成
    两半 → `RE_CIT.search()` 在句子上全部落空 → v028 出现 "未编 100.0%"（而引用 88、
    段落口径 anchor_ratio=.8889）。这里只做**保护**，不改变句子语义/数量口径。
    """
    text = text or ""
    cits: list[str] = []

    def _keep(m):
        cits.append(m.group(0))
        return f"\u27e6C{len(cits) - 1}\u27e7"

    t = RE_CIT.sub(_keep, text)
    t = re.sub(r"(?<=\d)\.(?=\d)", "\u27e6D\u27e7", t)          # 3.14 / 2026.12
    t = re.sub(r"\b(et al|e\.g|i\.e|vs|Fig|Eq|Sec|Ref|No|Dr|Prof|Mr|Ms)\.", 
               lambda m: m.group(1) + "\u27e6D\u27e7", t)
    parts = re.split(r"[。！？!?]+|\.(?=\s|$)", t)
    out: list[str] = []
    for part in parts:
        part = re.sub(r"\u27e6C(\d+)\u27e7", lambda m: cits[int(m.group(1))], part)
        part = part.replace("\u27e6D\u27e7", ".")
        if len(part.strip()) > 8:
            out.append(part)
    return out


def split_sections(markdown: str) -> dict[str, str]:
    out: dict[str, str] = {}
    cur = "_preamble"
    buf: list[str] = []
    for line in (markdown or "").splitlines():
        if line.startswith("## "):
            out[cur] = "\n".join(buf).strip()
            cur = line[3:].strip()
            buf = []
        else:
            buf.append(line)
    out[cur] = "\n".join(buf).strip()
    out.pop("_preamble", None)
    return out


# v1.20.0（R19-②）：两段式大纲布局下小节名是
# 「一、引言 / 二、子主题（按大纲）/ 三、发展脉络 / 四、代表研究 / 五、小结与研究展望」，
# 旧常量写死"四、小结与研究展望"根本匹配不上 → `prose_anchored` 只统计到引言一项。
# 现在按**关键词**认散文段：引言、子主题（大纲正文）、小结/展望。
PROSE_KEYWORDS = ("引言", "子主题", "小结", "展望")


def metrics(markdown: str, allowed: list[str] | set[str], papers: list[dict] | None = None) -> dict:
    """客观指标。注意区分"散文段"（需要逐句锚点）与"结构化段"（标题即锚点）。"""
    allowed = set(allowed)
    text = re.sub(r"^---[\s\S]*?---", "", markdown or "")
    body = text.split("## 参考文献")[0]
    secs = split_sections(body)
    keys = RE_CIT.findall(body)
    out_of_lib = sorted({k for k in keys if k not in allowed})

    # 散文段：引言 + 小结（这里"每句必须有锚点"才成立）
    prose = "\n".join(v for k, v in secs.items()
                      if any(kw in k for kw in PROSE_KEYWORDS))
    if not prose.strip():                      # 结构不同时退化为全文
        prose = body
    sentences = _split_sentences(re.sub(r"\s+", " ", prose))
    cited = [s for s in sentences if RE_CIT.search(s)]
    prose_anchored = round(len(cited) / len(sentences), 4) if sentences else 1.0

    # 代表研究：每块块头带 [[@key]] 即视为该块已锚定
    reps = secs.get("三、代表研究", "")
    blocks = re.split(r"^####\s+", reps, flags=re.M)[1:]
    rep_anchored = sum(1 for b in blocks if RE_CIT.search(b.splitlines()[0] if b else ""))
    rep_coverage = round(rep_anchored / len(blocks), 4) if blocks else 1.0

    chars = len(re.sub(r"\s+", "", body))
    rep_count = len(blocks)
    refs = len(RE_CIT.findall(text.split("## 参考文献")[-1])) if "## 参考文献" in text else 0
    _v2 = score_v2(markdown, allowed, papers or [])
    _V2_HOOK = {"score": _v2["score"], "score_v2": _v2,
                "score_sub": _v2["sub"], "hard_failures": _v2["hard"]}
    return {
        "chars": chars,
        "sentences": len(sentences),
        "citations": len(keys),
        "unique_citations": len(set(keys)),
        "out_of_whitelist": len(out_of_lib),
        "out_of_whitelist_keys": out_of_lib[:10],
        "unanchored_ratio": round(1 - prose_anchored, 4),
        "prose_anchored_ratio": prose_anchored,
        "rep_coverage": rep_coverage,
        "citation_density_per_1k": round(len(keys) / max(1, chars) * 1000, 3),
        "refs": refs,
        "rep_count": rep_count,
        # v1.21.0（R20-②）：`score` 改用**四维口径**；旧公式的结果保留在 `legacy_score` 里，
        # 便于与历史版本比较（用户要求"历史分数按新标准重新打分"）。
        "legacy_score": legacy_score(prose_anchored, rep_coverage, len(set(keys)),
                                     rep_count, len(out_of_lib)),
        **_V2_HOOK,
    }


# ---------------------------------------------------------------------------
# v1.21.0（R20-②）：**评分重构**（用户决策：草案 A"质量四维 + 硬门槛"）
# ---------------------------------------------------------------------------
# 旧公式 `prose_anchored×50 + rep_coverage×30 + min(1,uniq/rep)×20` 实测有两项恒等于 1
# （rep_coverage：代表块首行必有键；uniq/rep：引用数总 ≥ 块数）→ 50 分白送，
# score ≈ 50 + 50×引用密度，与论证深度/结构/覆盖/时效都无关。
# 新口径把"结构存在性"降级为**硬门槛（不计分）**，分数只由四个有区分度的维度构成。
_META_SENT = re.compile(r"(共\s*\d+\s*篇|领域[:：]|高频标签|年份跨|按年份脉络|"
                        r"本切片汇总|本文汇总|共计\s*\d+\s*篇)")
_CLICHE = re.compile(r"(具有重要意义|取得(?:了)?显著进展|值得深入(?:探索|研究)|"
                     r"为.{0,8}提供了(?:新)?(?:思路|方向)|具有广阔(?:的)?应用前景)")
_PROBLEM = re.compile(r"(问题|挑战|瓶颈|难点|受限于|代价|开销|约束)")
_THREAD = re.compile(r"(主线|其一|其二是|演进|从.{2,12}到|转向|逐渐|沿.{0,4}路径)")
_BOTTLENECK = re.compile(r"(瓶颈|仍未|尚缺|空白|尚未|代价|制约|未能|局限)")


def _paras(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]


def _band(x: float, lo: float, hi: float, soft: float = 0.25) -> float:
    """理想带 [lo,hi] 内给 1；带外按 soft 线性衰减到 0。"""
    if lo <= x <= hi:
        return 1.0
    d = (lo - x) if x < lo else (x - hi)
    return max(0.0, 1.0 - d / max(1e-6, soft * max(1e-6, hi)))


def score_v2(markdown: str, allowed: set[str] | list[str], papers: list[dict] | None = None,
             *, slice_key: str = "") -> dict:
    """四维评分：论证锚定 30 / 主线深度 25 / 覆盖取舍 25 / 时效与结构 20（+硬门槛）。"""
    allowed = set(allowed)
    papers = papers or []
    text = re.sub(r"^---[\s\S]*?---", "", markdown or "")
    body = text.split("## 参考文献")[0]
    secs = split_sections(body)
    prose_secs = {k: v for k, v in secs.items() if any(kw in k for kw in PROSE_KEYWORDS)}
    intro = next((v for k, v in secs.items() if "引言" in k), "")
    groups = next((v for k, v in secs.items() if "子主题" in k), "")
    reps = next((v for k, v in secs.items() if "代表研究" in k), "")
    keys = RE_CIT.findall(body)
    out_of_lib = sorted({k for k in keys if k not in allowed})
    hard: list[str] = []

    # ---- 硬门槛（不计分；不达标直接判红）----
    if not intro.strip():
        hard.append("没有引言")
    if _META_SENT.search(intro):
        hard.append("引言里出现元数据句（共 N 篇/领域：/高频标签…）")
    if out_of_lib:
        hard.append(f"白名单外引用 {len(out_of_lib)} 处")
    _gbodies = [b.strip() for b in re.split(r"^###\s+.*$", groups, flags=re.M)[1:]]
    if groups.strip() and any(len(b) < 60 for b in _gbodies):
        hard.append(f"有子主题正文过短（<60 字，共 {len(_gbodies)} 组）")

    # ---- 维度 1：论证锚定（30）----
    paras = [p for v in prose_secs.values() for p in _paras(v)]
    anchored = [p for p in paras if RE_CIT.search(p)]
    anchor_ratio = len(anchored) / len(paras) if paras else 0.0
    # 段落口径：0.85 即满分（比句子口径宽容，更贴近"论证有据"）；**连续**映射，不做台阶
    d1 = min(1.0, anchor_ratio / 0.85)

    # ---- 维度 2：主线深度（25）----
    d2_parts = []
    d2_parts.append(1.0 if (_PROBLEM.search(intro) and _THREAD.search(intro)
                            and _BOTTLENECK.search(intro)) else 0.0)
    d2_parts.append(_band(len(intro), 500, 1400, soft=1.0))
    grp_titles = re.findall(r"^###\s+(.+)$", groups, re.M)
    grp_bodies = [b.strip() for b in re.split(r"^###\s+.*$", groups, flags=re.M)[1:]]
    good_groups = sum(1 for p in grp_bodies if len(p) >= 120)
    # 子主题一节：有则是主线的载体（组数≥3 且每组 ≥120 字为满分）；
    # **没有**时按切片规模判：小切片（<6 篇）无需分组 → 满分；大切片没有分组 = 主线缺失 → 0 分。
    # （v1.21.0 修正：旧写法"没有子主题"直接给 1.0，等于奖励缺失，口径反了。）
    if grp_titles:
        d2_parts.append(min(1.0, len(grp_titles) / 3.0) * min(1.0, good_groups / max(1, len(grp_titles))))
    else:
        d2_parts.append(1.0 if len(papers) < 6 else 0.0)
    d2 = sum(d2_parts) / len(d2_parts)

    # ---- 维度 3：覆盖与取舍（25）----
    if papers:
        mentioned = {p["ckey"] for p in papers if p.get("ckey") and
                     re.search(re.escape(f"[[@{p['ckey']}]]"), body)}
        cov = len(mentioned) / max(1, len(papers))
        d3_cov = _band(cov, 0.40, 0.80, soft=0.8)     # 规划口径：理想带 40%–80%（太高=罗列，太低=漏读）
    else:
        d3_cov = 0.5
    blocks = re.split(r"^####\s+", reps, flags=re.M)[1:]
    full_blocks = 0
    for b in blocks:
        head = (b.splitlines()[0] if b else "")
        low = b.lower()
        if RE_CIT.search(head) and ("要点" in b or "tldr" in low) and (
                "20" in b or "19" in b):
            full_blocks += 1
    d3_rep = (full_blocks / len(blocks)) if blocks else 1.0
    d3 = 0.6 * d3_cov + 0.4 * d3_rep

    # ---- 维度 4：时效与结构（20）----
    years = []
    for p in papers:
        try:
            years.append(int(str(p.get("year") or 0)[:4]))
        except Exception:
            continue
    recent_share = 0.0
    if papers and years:
        recent = sum(1 for y in years if y >= 2024)
        recent_share = recent / len(years)
    d4_parts = []
    d4_parts.append(_band(recent_share, 0.30, 0.85, soft=0.6))
    d4_parts.append(0.0 if _CLICHE.search(body) else 1.0)
    d4_parts.append(0.0 if _META_SENT.search(body) else 1.0)
    d4_parts.append(1.0 if 2000 <= len(re.sub(r"\s+", "", body)) <= 40000 else 0.6)
    d4 = sum(d4_parts) / len(d4_parts)

    sub = {"anchor": round(d1, 4), "depth": round(d2, 4), "coverage": round(d3, 4),
           "freshness": round(d4, 4)}
    score = round(d1 * 30 + d2 * 25 + d3 * 25 + d4 * 20, 2)
    if hard:
        score = min(score, 40.0)                 # 触硬门槛：分数上限 40（页面仍显示为什么）
    return {"score": score, "sub": sub, "hard": hard,
            "weights": {"anchor": 30, "depth": 25, "coverage": 25, "freshness": 20},
            "anchor_ratio": round(anchor_ratio, 4),
            "coverage_ratio": round(d3_cov, 4),
            "rep_full_ratio": round(d3_rep, 4),
            "recent_share": round(recent_share, 4),
            "intro_chars": len(intro), "groups": len(grp_titles)}


def legacy_score(prose_anchored: float, rep_coverage: float, unique: int, rep_count: int,
                 out_of_lib: int) -> float:
    """v1.20.0 及以前的公式（保留用于历史对比）。"""
    return round(prose_anchored * 50 + rep_coverage * 30
                 + min(1.0, unique / max(1, rep_count or 1)) * 20 - out_of_lib * 10, 2)


def topic_drift(markdown: str, papers: list[dict], *, slice_key: str = "",
                domain: str = "") -> dict:
    """切片主题一致性体检：代表论文里有多少篇和切片主题毫无词面交集。

    这是"库分类是否靠谱"的客观代理指标——如果一半代表论文讲的是别的领域，
    再好的综述编译也只是把跑题放大。
    """
    import re as _re
    if slice_key in ("", domain) or str(slice_key).startswith("dc-") and domain == slice_key:
        pass
    theme_terms = {t for t in _re.split(r"[-_\s]+", str(slice_key).lower()) if len(t) > 2}
    if not theme_terms:                       # 领域总览切片（key==domain）不做漂移判定
        return {"reps": 0, "drifted": 0, "drift_ratio": 0.0, "examples": [],
                "note": "领域总览切片口径本就宽，不做主题漂移判定"}
    reps = _re.split(r"^####\s+", split_sections(markdown).get("三、代表研究", ""), flags=_re.M)[1:]
    drifted = []
    for b in reps:
        head = b.splitlines()[0] if b else ""
        title = _re.sub(r"\[\[@[^\]]+\]\]", "", head).strip()
        words = set(_re.findall(r"[a-z0-9\-]{3,}", title.lower()))
        if theme_terms and not (words & theme_terms):
            drifted.append(title[:70])
    return {"reps": len(reps), "drifted": len(drifted),
            "drift_ratio": round(len(drifted) / len(reps), 3) if reps else 0.0,
            "examples": drifted[:8]}


def diff(a_md: str, b_md: str, *, context: int = 1) -> list[dict]:
    sa, sb = split_sections(a_md), split_sections(b_md)
    out = []
    for name in list(dict.fromkeys(list(sa.keys()) + list(sb.keys()))):
        ta, tb = sa.get(name, ""), sb.get(name, "")
        if ta == tb:
            continue
        lines = list(difflib.unified_diff(
            ta.splitlines(), tb.splitlines(), fromfile=f"a/{name}", tofile=f"b/{name}",
            lineterm="", n=context))
        out.append({"section": name, "added": sum(1 for l in lines if l.startswith("+") and not l.startswith("+++")),
                    "removed": sum(1 for l in lines if l.startswith("-") and not l.startswith("---")),
                    "diff": lines[:400]})
    return out


def candidate_model(settings: Settings, prof: str, *, route_model: str = "") -> str:
    """给候选挑一个该 provider 实际声明的模型（v1.53.7）。

    旧实现把 `provider.models` 当 dict 调 `.get()` —— 而用户配置/南湖 provider 的
    models 是 **list**，候选模式直接 `AttributeError: 'list' object has no attribute 'get'`。
    现在兼容 dict / list / str / 空：路由模型在列表内则用它，否则取首个；查不到回路由模型。
    """
    m = route_model or (settings.route("survey_compile").get("model") or "deepseek-flash")
    try:
        _p = settings.provider(prof) or {}
        _models = _p.get("models")
        if isinstance(_models, dict):
            if _models and m not in _models:
                m = next(iter(_models))
        elif isinstance(_models, (list, tuple)):
            _lst = [str(x) for x in _models if str(x)]
            if _lst:
                m = m if m in _lst else _lst[0]
        elif isinstance(_models, str):
            _lst = [x.strip() for x in _models.replace("，", ",").split(",") if x.strip()]
            if _lst:
                m = m if m in _lst else _lst[0]
    except Exception:
        pass
    return m


def generate_candidates(settings: Settings, s: dict, *, n: int = 2,
                        profiles: list[str] | None = None, use_llm: bool = True) -> list[dict]:
    """为同一切片生成 n 个候选版本（mode=candidate，不改当前选用版本）。"""
    from labs_llm.client import LazyLLM

    profs = profiles or [settings.route("survey_compile").get("profile", "deepseek-official")]
    saved = []
    _route_model = settings.route("survey_compile").get("model") or "deepseek-flash"

    # F-09：`use_llm=False` 时不需要模型；旧实现先建 `LLM(settings)`（无密钥直接抛）
    with LazyLLM(settings) as llm:
        for i in range(max(1, n)):
            prof = profs[i % len(profs)]
            model = candidate_model(settings, prof, route_model=_route_model)
            try:
                res = compile_mod.compile_slice(settings, s, llm=llm, use_llm=use_llm)
            except Exception as e:
                saved.append({"error": f"{type(e).__name__}: {e}", "profile": prof})
                continue
            m = metrics(res.markdown, res.allowed)
            run = runs_mod.save(
                settings, slug=s["slug"], title=s["title"], markdown=res.markdown,
                sections=res.sections, info=res.info, problems=res.problems, metrics=m,
                allowed=res.allowed, mode="candidate",
                input_fingerprint=__import__("labs_survey.slices", fromlist=["x"]).fingerprint(s["papers"]),
                spec_hash=__import__("labs_survey.slices", fromlist=["x"]).spec_hash(settings.survey),
                paper_keys=[p["ckey"] for p in s["papers"]],
                doc_ids=[p["doc_id"] for p in s["papers"]],
                profile=prof, model=model,
                prompt_version=__import__("labs_llm.prompts", fromlist=["x"]).PROMPT_VERSION)
            saved.append(run)
    return saved


def compare_runs(settings: Settings, run_ids: list[str]) -> dict:
    rows = []
    for rid in run_ids:
        run = runs_mod.get_run(settings, rid)
        if not run:
            continue
        rows.append({
            "run_id": run["run_id"], "seq": run["seq"], "mode": run["mode"],
            "profile": run.get("profile"), "model": run.get("model"),
            "created_at": run.get("created_at"), "chosen": run["chosen"],
            "metrics": run.get("metrics") or {},
        })
    return {"runs": rows}
