"""综述编译：骨架 A（零幻觉底）+ LLM 串联段（白名单硬门）。

产品承诺（保留 v0.1 最值钱的那条设计）：
    任何进正文的引用必须是**本切片论文白名单**里的 key；
    LLM 写出库外 key → 整句删除并记进 problems（不是静默丢弃）。
LLM 不可用 / 超预算 / 解析失败 → 自动降级为纯骨架并标 `llm=false`，绝不产出空文档。
"""
from __future__ import annotations

import re
import time                                   # F-10：退避重试要 sleep，缺这行会 NameError
from dataclasses import dataclass, field

from labs_core.config import Settings
from labs_llm import budget, prompts

RE_CIT = re.compile(r"\[\[@([A-Za-z0-9._/\-]{1,120})\]\]")

# 领域 slug 同时会出现在论文 tags 里（v0.1 的双域标注），但它不是"主题"，不能拿来当演进主线
DOMAIN_TAGS = {"optical-interconnect", "dc-network", "model-perf"}


@dataclass
class CompileResult:
    slug: str
    title: str
    markdown: str
    sections: dict[str, str] = field(default_factory=dict)
    info: dict = field(default_factory=dict)
    problems: list[dict] = field(default_factory=list)
    allowed: list[str] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0

    @property
    def llm_used(self) -> bool:
        return bool(self.info.get("llm_intro") or self.info.get("llm_outlook"))


# ---------------------------------------------------------------------------
# 白名单门
# ---------------------------------------------------------------------------

def _strip_broken_citations(text: str, where: str, problems: list[dict]) -> str:
    """清掉"残缺引用记号"：形如 `[[@zhou202` 后面直接换行的半截引用。

    实测危害：残缺 `[[@` 与后面的 `]]` 会被正则跨段匹配成一个超长 key，
    既污染引用校验、又把整段正文吞进"违规键"里（这正是 topic--model-perf--learning
    出现 1 条白名单违规的真实原因）。
    """
    good: list[str] = []

    def stash(m):
        good.append(m.group(0))
        return f"\x00CIT{len(good) - 1}\x00"

    tmp = RE_CIT.sub(stash, text)
    if "[[" in tmp and "@" in tmp:
        broken = re.findall(r"\[\[@[^\]\s]{0,120}", tmp)
        if broken:
            problems.append({"where": where, "broken_citations": broken[:5],
                             "at": __import__("time").strftime("%Y-%m-%dT%H:%M:%S")})
        tmp = re.sub(r"\[\[@[^\]\s]{0,120}", "", tmp)
    return re.sub(r"\x00CIT(\d+)\x00", lambda m: good[int(m.group(1))], tmp)


def sanitize_llm(text: str, allowed: set[str], where: str,
                 problems: list[dict]) -> str:
    if not text or not text.strip():
        return ""
    text = re.sub(r"`{1,3}\s*(\[\[@[^\]]+\]\])\s*`{1,3}", r"\1", text)
    text = _strip_broken_citations(text, where, problems)
    keys = RE_CIT.findall(text)
    bad = [k for k in keys if k not in allowed]
    if bad:
        dropped: list[str] = []

        def clean(txt: str) -> str:
            keep = []
            for s in re.split(r"(?<=[。！？!?])", txt):
                ks = RE_CIT.findall(s)
                if any(k not in allowed for k in ks):
                    dropped.append(s.strip())
                    continue
                keep.append(s)
            return "".join(keep)

        text = clean(text)
        problems.append({"where": where, "bad_keys": sorted(set(bad)),
                         "dropped_sentences": dropped[:10],
                         "at": __import__("time").strftime("%Y-%m-%dT%H:%M:%S")})
    return text.strip()


def validate_refs(markdown: str, allowed: set[str]) -> dict:
    keys = RE_CIT.findall(markdown)
    out_of_lib = sorted({k for k in keys if k not in allowed})
    return {"citations": len(keys), "unique": len(set(keys)),
            "out_of_whitelist": out_of_lib, "ok": not out_of_lib}


# ---------------------------------------------------------------------------
# 选取代表论文
# ---------------------------------------------------------------------------

def _relevance(p: dict, key: str, domain: str) -> float:
    """与切片主题的相关度：标签命中 > 标题词命中。用于挑"代表研究"，避免挑到跑题论文。"""
    tags = {t.lower() for t in p.get("tags") or [] if t not in DOMAIN_TAGS}
    title = (p.get("title") or "").lower()
    k = (key or "").lower().replace("-", " ")
    score = 0.0
    if key and key.lower() in tags:
        score += 3.0
    for term in {t for t in k.split() if len(t) > 2}:
        if term in title:
            score += 1.0
        if any(term in t for t in tags):
            score += 1.5
    return score


def pick_reps(papers: list[dict], limit: int, *, key: str = "", domain: str = "") -> list[dict]:
    """代表论文优先级：**与切片主题相关** + 有干净 TL;DR，再按年份倒序。

    "干净"= 去噪后仍有 ≥40 字实质内容；否则该篇的笔记只是生成过程的残渣，
    放进"代表研究"会让综述读起来像日志（评审会直接扣分）。
    """
    def order(p):
        return (_relevance(p, key, domain), p.get("year") or "0000", p.get("added") or "")

    def clean_tldr(p):
        return strip_meta_noise(p.get("tldr") or "")

    with_tldr = sorted([p for p in papers if len(clean_tldr(p)) >= 40],
                       key=order, reverse=True)
    weak = sorted([p for p in papers if p.get("tldr") and len(clean_tldr(p)) < 40],
                  key=order, reverse=True)
    _ = weak          # 明确不使用"只剩下的噪声摘要"
    # v1.28.0（R27-⑩）：**修一个潜伏的 TypeError**。
    # 旧实现这两行写的是 `key=key`，而 `key` 是本函数的**字符串参数**（切片主题键）——
    # 只有当列表非空时 `sorted` 才真的去调用它，于是"切片里存在有笔记但无 TL;DR 的论文，
    # 或存在没有笔记的论文"时会直接 `TypeError: 'str' object is not callable`，
    # 整条综述编译失败。生产切片里几乎每篇都有 note.md，所以它一直没被触发（冷门分支）。
    with_note = sorted([p for p in papers if p.get("note") and not p.get("tldr")],
                       key=order, reverse=True)
    bare = sorted([p for p in papers if not p.get("note")], key=order, reverse=True)
    reps = (with_tldr + with_note)[:limit]
    if len(reps) < min(limit, 8):
        reps += bare[: max(0, min(limit, 8) - len(reps))]
    return reps


META_NOISE = ("原文片段未覆盖", "未在片段", "片段仅提及", "片段在", "摘要提到", "未完整呈现",
              "材料未提供", "材料仅提供", "未提供具体", "仅提供标题",
              "仅按题录", "待人工复核", "[待验证]", "（未在本文段确认）", "无法确认",
              "原文未提及", "无法提取", "详见下述", "本文不是第", "不是第四篇",
              "无料终端", "待精读", "无法引用量化", "无法从材料", "请提供完整",
              "需补充正文", "无法提取任何", "空壳", "无法提取", "材料不足",
              "请补充", "无法生成")


def strip_meta_noise(text: str) -> str:
    """剔除笔记里"材料缺失"类元评论——它们是入库诊断，不该进综述正文。"""
    if not text:
        return ""
    keep = []
    for sent in re.split(r"(?<=[。！？;；])", text):
        if any(k in sent for k in META_NOISE):
            continue
        keep.append(sent)
    return "".join(keep).strip()


def _clip(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[: n - 1].rstrip("，。；、 ") + "…"


def _year_key(y: str):
    return (0, -int(y)) if str(y).isdigit() else (1, 0)


# ---------------------------------------------------------------------------
# LLM 段
# ---------------------------------------------------------------------------

LLM_MAX_TOKENS = 16000        # v1.20.0：survey 正文的预算（旧 8000 在 thinking=high 下会被推理吃满）
# v1.53.7：保留路由 thinking=high（用户决策），但：
#   · high 单次总预算 180s（不再 ×2 变成 239s 才失败）；
#   · high 超时熔断**只封 high**（breaker 键含 thinking），随后 off 回退不会被 600s 冷却挡住；
#   · off 回退给足 240s，实测 7 篇 53s、200 篇 55s。
# v1.54.0（"丝滑"）：intro/outlook 保留 high 尝试，但单次 110s；超时立刻走 off 回退，
# 不再让 60 篇 8 组编译被单段 180s 超时拖成 4+ 分钟（v1.54 实测：180s 超时 + off 回退 234s）。
SURVEY_HIGH_TIMEOUT = 110.0
SURVEY_HIGH_DEADLINE = 110.0
# v1.53.10：Windows/慢网实测单页 translation 264s、survey intro 可能 >180s；off 回退给 300/360s，
# 避免 high 180s 超时后 off 180s 也超时 → 熔断 → 「没有任何可用输出」。
SURVEY_OFF_TIMEOUT = 200.0
SURVEY_OFF_DEADLINE = 240.0


def _chat_retry(llm, prompt: str, *, prompt_version: str, cache_meta: dict,
                task: str = "survey_compile", max_tokens: int = LLM_MAX_TOKENS,
                problems: list[dict] | None = None, where: str = "",
                think_first: str | None = None) -> str:
    """调模型写一段正文；**空正文（finish=length）自动降 thinking 重试一次**。

    为什么必须有（v1.20.0，R19-②）：`survey_compile` 路由是 `thinking=high`，
    引言 prompt 又长，推理会把输出预算吃满 → `LLMError: 模型返回空内容（finish=length）`
    → 旧实现直接回退模板骨架，用户看到的就是"引言很水"（实测 v002 分数 50.00，
    `llm_intro: false`，而成功的 v001 是 78.94）。这里先按路由默认（high）跑，
    空就关思考再来一次，两次都空才交给调用方回退。
    """
    probs = problems if problems is not None else []
    # (thinking, timeout, deadline_s)：None=路由默认（通常 high）；"off"=关思考回退。
    # v1.54.0：子主题段（4–7 句、200–400 字）不需要 high 长思考；单独走 off（快、稳）。
    # intro/outlook 仍保留路由 thinking=high（先 high，空/失败再 off 回退），不改变用户既定约束。
    if think_first == "off":
        attempts = [("off", SURVEY_OFF_TIMEOUT, SURVEY_OFF_DEADLINE)]
    else:
        attempts = [
            (None, SURVEY_HIGH_TIMEOUT, SURVEY_HIGH_DEADLINE),
            ("off", SURVEY_OFF_TIMEOUT, SURVEY_OFF_DEADLINE),
        ]
    for i, (think, _to, _dl) in enumerate(attempts):
        # v1.20.0（R19-②）：并发重编时 SQLite 写锁会抢不到（实测 `OperationalError: database is locked`
        # 直接把引言打成空正文 → 回退模板 → 分数 50）。这类是**瞬时**错误，退避重试即可。
        for _try in range(3):
            try:
                text = _chat_once(llm, prompt, prompt_version=prompt_version,
                                  cache_meta=cache_meta, task=task, max_tokens=max_tokens,
                                  think=think, probs=probs, where=where,
                                  timeout=_to, deadline_s=_dl)
                if text:
                    return text
                # 空正文（chat 内部已按 finish_reason 自愈过一次）：试下一档。
                break
            except Exception as e:                               # noqa: BLE001
                if "locked" in str(e).lower() and _try < 2:
                    time.sleep(2.0 * (_try + 1))
                    continue
                probs.append({"where": where, "error": f"{type(e).__name__}: {str(e)[:160]}"})
                break
    return ""


def _chat_once(llm, prompt: str, *, prompt_version: str, cache_meta: dict, task: str,
               max_tokens: int, think, probs: list[dict], where: str,
               timeout: float = 180.0, deadline_s: float | None = None) -> str:
    """单次调用；空正文/预算/其它异常对外抛，由 `_chat_retry` 决定重试或收尾。"""
    try:
        res = llm.chat(task, [{"role": "user", "content": prompt}],
                       prompt_version=prompt_version, cache_meta=cache_meta,
                       max_tokens=max_tokens, thinking=think,
                       timeout=timeout, deadline_s=deadline_s)
    except budget.BudgetExceeded as e:
        probs.append({"where": where, "error": f"预算限制: {e.reason}"})
        return ""
    text = (getattr(res, "text", "") or "").strip()
    if not text:
        probs.append({"where": where,
                      "error": f"空正文（thinking={think or '路由默认'}）"})
    return text


def _llm_intro(settings: Settings, llm, s: dict, reps: list[dict], spec: dict,
               problems: list[dict]) -> str:
    allowed = {p["ckey"] for p in s["papers"]}
    years = sorted({p["year"] for p in s["papers"] if p["year"]})
    span = f"{years[0]}–{years[-1]}" if years else "（年份未知）"
    tag_cnt: dict[str, int] = {}
    for p in s["papers"]:
        for t in p["tags"]:
            if t in DOMAIN_TAGS:
                continue
            tag_cnt[t] = tag_cnt.get(t, 0) + 1
    tags = ", ".join(t for t, _ in sorted(tag_cnt.items(), key=lambda x: -x[1])[:8])
    # v1.20.0（R19-②）：喂料从"标题列表"升级为"标题 + 一句结论（TL;DR 首句）"，
    # 否则模型只能靠标题猜，写出来必然空泛（用户："引言怎么这么水"）。
    lines = []
    for p in reps[:28]:
        tldr = (p.get("tldr") or "").strip().replace("\n", " ")
        tldr = _clip(tldr, 140) if tldr else ""
        lines.append(f"- [[@{p['ckey']}]] {p['title']} ({p['year'] or '?'})"
                     + (f"：{tldr}" if tldr else ""))
    titles = "\n".join(lines)
    prompt = prompts.get("SURVEY_INTRO").format(
        title=s["title"], papers=len(s["papers"]), years=span, tags=tags or "（无）",
        titles=titles, max_cit=int(spec.get("llm_max_citations_intro", 14)))
    text = _chat_retry(llm, prompt, prompt_version=prompts.version_of("SURVEY_INTRO"),
                       cache_meta={"slug": s["slug"], "part": "intro"},
                       problems=problems, where=s["slug"] + "/intro")
    if not text:
        return ""
    return sanitize_llm(text, allowed, s["slug"] + "/intro", problems)


def _llm_group(settings: Settings, llm, s: dict, group: dict, papers: list[dict],
               problems: list[dict]) -> str:
    """按大纲的一组论文写一段正文（v1.18.0，R17-③ 第二段）。"""
    material = "\n".join(
        f"- [[@{p['ckey']}]] {p['title']} ({p['year'] or '?'}, {p['venue'] or '—'})"
        + (f"：{_clip(p.get('tldr') or '', 180)}" if p.get("tldr") else "")
        for p in papers[:20])
    prompt = prompts.get("SURVEY_GROUP").format(
        title=s["title"], group=group.get("title") or "子主题",
        problem=group.get("problem") or "（未给出）",
        material=material or "（本组暂无论文）")
    _txt = _chat_retry(llm, prompt, prompt_version=prompts.version_of("SURVEY_GROUP"),
                       cache_meta={"slug": s["slug"], "part": f"group:{group.get('title')}"},
                       problems=problems, where=s["slug"] + "/group",
                       max_tokens=6000, think_first="off")
    if not _txt:
        return ""
    # v1.21.0（R20-③）：`allowed` 必须在**本函数内**定义。
    # v1.20.0 重构时把它删了但 `sanitize_llm` 还在用 → 只要走"按大纲成文"就必抛
    # `NameError: name 'allowed' is not defined`（普通编译不走这条，所以一直没暴露）。
    allowed = {p["ckey"] for p in s["papers"]}
    return sanitize_llm(_txt, allowed, s["slug"] + "/group", problems)


def _llm_outlook(settings: Settings, llm, s: dict, reps: list[dict], spec: dict,
                 problems: list[dict]) -> str:
    allowed = {p["ckey"] for p in s["papers"]}
    evidence = []
    for p in reps[:18]:
        if p.get("tldr"):
            evidence.append(f"- [[@{p['ckey']}]] {p['title']} ({p['year'] or '?'}): "
                            f"{_clip(p['tldr'], 160)}")
    prompt = prompts.get("SURVEY_OUTLOOK").format(
        title=s["title"], papers=len(s["papers"]),
        evidence="\n".join(evidence) if evidence else "（无笔记摘要，请基于元数据保守概述）")
    _raw = _chat_retry(llm, prompt, prompt_version=prompts.version_of("SURVEY_OUTLOOK"),
                       cache_meta={"slug": s["slug"], "part": "outlook"},
                       problems=problems, where=s["slug"] + "/outlook")
    if not _raw:
        return ""
    text = sanitize_llm(_raw, allowed, s["slug"] + "/outlook", problems)
    if text and not RE_CIT.search(text):
        problems.append({"where": s["slug"] + "/outlook",
                         "warning": "小结段无引用锚点，已保留并标 [待人工复核]"})
        text += "\n\n> [待人工复核] 本段为 LLM 归纳但未附引用锚点，可信度低于有锚点条目。"
    return text


def _llm_section(settings: Settings, llm, s: dict, section: str, existing: str,
                 material: str, problems: list[dict]) -> str:
    allowed = {p["ckey"] for p in s["papers"]}
    prompt = prompts.get("SURVEY_SECTION").format(
        title=s["title"], section=section, existing=existing[:6000], material=material[:6000])
    # v1.41.0（B51）：**`finish=length` 必须重试，否则提案永远是空的**。
    # 实测事故（2026-11-21）：`/survey/propose` 跑完 50 s，两条提案的 `text` 全是空串，
    # problems 里写着 `LLMError: 模型返回空内容（finish=length）` —— 模型把预算全花在
    # thinking 上、正文 0 字符返回。于是 apply 只能报"没有已接受的提案"，
    # **增量提案这条功能实质不可用**。
    # 处理方式与 `compile_slice` 的 `_chat_retry` 一致：第一遍按路由的 thinking，
    # 空正文就**关掉思考重试一次**（thinking=off 时正文才有预算）。
    last_err = ""
    for _attempt in (0, 1):
        try:
            _kw = {} if _attempt == 0 else {"thinking": "off"}
            res = llm.chat("survey_compile", [{"role": "user", "content": prompt}],
                           prompt_version=prompts.version_of("SURVEY_SECTION"),
                           cache_meta={"slug": s["slug"], "section": section}, **_kw)
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            continue
        _txt = (res.text or "").strip()
        if _txt:
            return sanitize_llm(res.text, allowed, f"{s['slug']}/{section}", problems)
        last_err = "模型返回空内容（疑似 finish=length，思考吃掉了预算）"
    problems.append({"where": f"{s['slug']}/{section}", "error": last_err})
    return ""


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def compile_slice(settings: Settings, s: dict, llm=None, *, use_llm: bool = True,
                  only_sections: list[str] | None = None,
                  parent_sections: dict[str, str] | None = None,
                  outline: dict | None = None,
                  progress_cb=None) -> CompileResult:
    """编译一个切片。`outline`（v1.18.0 R17-③）非空时按大纲写「子主题」一节。"""
    def _cp(msg: str) -> None:
        """v1.49.x：编译阶段检查点（暂停/撤销在安全边界生效）；v1.54.0 同步给 UI 进度。"""
        if progress_cb is not None:
            try:
                progress_cb(msg)
            except Exception:                                    # noqa: BLE001
                pass
        try:
            from labs_core import job_context as _jc
            _jc.checkpoint(msg)
        except Exception as e:                                   # noqa: BLE001
            if type(e).__name__ in ("JobPaused", "JobCancelled"):
                raise
    spec = settings.survey
    problems: list[dict] = []
    papers = s["papers"]
    reps = pick_reps(papers, int(s.get("max_rep") or spec.get("max_rep_domain", 30)),
                     key=str(s.get("key") or ""), domain=str(s.get("domain") or ""))
    # 白名单 = 本切片内全部论文（"库外"指切片外，不是"代表性之外"）；
    # 代表论文只是正文展开的样本，发展脉络等结构化段落可以引用切片内任何一篇。
    allowed = {p["ckey"] for p in papers}
    years = sorted({p["year"] for p in papers if p["year"]})
    # v1.28.0（R27-③）：兜底引言不再写"共 N 篇 / 领域 / 年份跨"，`span`/`domains` 在这里已无用途
    info = {"papers_total": len(papers), "rep_count": len(reps),
            "llm_intro": False, "llm_outlook": False, "mode": "full"}
    parent_sections = parent_sections or {}
    want = set(only_sections or ["intro", "timeline", "reps", "outlook"])
    # v1.54.0（"丝滑"）：intro / 各子主题 / outlook 互相独立，改为**并行**（4 线程）。
    # 旧实现 10 次高思考调用串行：实测单次 97–151s，60 篇 8 组成文 >10 分钟（用户体感"卡死"）。
    # 子主题段走 thinking=off（短文本）；intro/outlook 仍先 high（路由保留）、失败回退 off。
    # LLM 客户端按线程一条 SQLite 连接（client.py 已如此设计），可安全并发。
    from concurrent.futures import ThreadPoolExecutor
    _pool = ThreadPoolExecutor(max_workers=4) if (use_llm and llm is not None) else None
    _futs: dict = {}
    _par_probs: dict = {}

    # ---- 引言 ----
    _cp("编译：引言…")
    intro = ""
    _intro_fallback = parent_sections.get("intro") or (
        f"下面按时间顺序梳理 **{s['title']}** 这条线上的工作，"
        "再逐篇列出较有代表性的方法与结论；正文引用都来自本库，"
        "点引用徽标可看要点并跳回原文。"
        "（本段为程序骨架，未使用模型串联——模型不可用时不会替你编造综述。）")
    if "intro" in want:
        if _pool is not None:
            _par_probs["intro"] = []
            _futs["intro"] = _pool.submit(_llm_intro, settings, llm, s, reps, spec,
                                          _par_probs["intro"])
        else:
            intro = _intro_fallback
    else:
        intro = parent_sections.get("intro", "")

    # ---- 发展脉络 ----
    _cp("编译：发展脉络…")
    by_year: dict[str, list[dict]] = {}
    for p in papers:
        by_year.setdefault(p["year"] or "未知", []).append(p)
    timeline_lines = []
    for y in sorted(by_year, key=_year_key):
        ps = by_year[y]
        # 主导标签（该年出现最多的 tag）→ 说明"这一年在做什么"，而不是罗列标题
        tag_of_year: dict[str, int] = {}
        for p in ps:
            for t in p["tags"]:
                if t in DOMAIN_TAGS:          # 领域本身不是主题
                    continue
                tag_of_year[t] = tag_of_year.get(t, 0) + 1
        top = "、".join(f"{t}×{n}" for t, n in sorted(tag_of_year.items(), key=lambda x: -x[1])[:3])
        lead = sorted(ps, key=lambda x: -len(x.get("tldr") or ""))[:3]
        titles = "；".join(f"[[@{p['ckey']}]] {_clip(p['title'], 30)}" for p in lead)
        line = f"- **{y}**（{len(ps)} 篇）"
        if top:
            line += f"｜主导主题：{top}"
        if titles:
            line += f"｜代表：{titles}" + (" 等" if len(ps) > 3 else "")
        timeline_lines.append(line)
    # 阶段划分：按年份序三分位切成"起步/发展/近年"三段，用各段的主题与篇数说明演进重心
    years_num = sorted(int(y) for y in by_year if str(y).isdigit())
    phases: list[str] = []
    if len(years_num) >= 3:
        cut1, cut2 = years_num[len(years_num) // 3], years_num[2 * len(years_num) // 3]
        groups = {"起步期": [y for y in years_num if y <= cut1],
                  "发展期": [y for y in years_num if cut1 < y <= cut2],
                  "近年": [y for y in years_num if y > cut2]}
        for name, ys in groups.items():
            if not ys:
                continue
            ps = [p for y in ys for p in by_year.get(str(y), [])]
            tag_cnt: dict[str, int] = {}
            for p in ps:
                for t in p["tags"]:
                    if t in DOMAIN_TAGS:
                        continue
                    tag_cnt[t] = tag_cnt.get(t, 0) + 1
            top = "、".join(t for t, _ in sorted(tag_cnt.items(), key=lambda x: -x[1])[:3])
            phases.append(f"- **{name}（{ys[0]}–{ys[-1]}，{len(ps)} 篇）**："
                          f"{('主题集中在 ' + top) if top else '主题标签尚不集中'}")
    # 年份过度集中（≥80% 落在同一年）时，"按年演进"没有信息量，改为按渠道/主题看
    concentrated = bool(years_num) and (len(by_year.get(str(years_num[-1]), [])) / max(1, len(papers)) >= 0.8)
    if concentrated:
        y0 = years_num[-1]
        venue_cnt: dict[str, int] = {}
        for p in papers:
            v = (p.get("venue") or "未标注").strip()
            venue_cnt[v] = venue_cnt.get(v, 0) + 1
        top_v = "、".join(f"{v}×{n}" for v, n in sorted(venue_cnt.items(), key=lambda x: -x[1])[:5])
        # v1.13.0（S1'）：不再宣称"按发表渠道给结构" —— 那张表已被用户裁决删除，
        # 正文口径必须与页面一致（否则读者会去找一张不存在的表）。
        phase_md = (f"> 本切片 {len(by_year.get(str(y0), []))}/{len(papers)} 篇集中在 {y0} 年"
                    "（多数来自同一批会议/预印本），因此「按年看演进」意义有限；"
                    f"下面给出逐年分布与代表论文，主要渠道：{top_v}。\n\n")
    else:
        phase_md = ("\n".join(phases) + "\n\n" if phases else "")
    phase_md += "**逐年分布**\n"
    timeline = (phase_md + "\n".join(timeline_lines)) if "timeline" in want \
        else parent_sections.get("timeline", "")

    # ---- 子主题（按已确认大纲；v1.18.0 R17-③）----
    _cp("编译：子主题…")
    group_md = ""
    groups_info: list[dict] = []
    _group_jobs: list[dict] = []
    if outline and (outline.get("groups") or []):
        key2p = {p["ckey"]: p for p in papers}
        # v1.21.0（R20-③）：**大纲与切片不匹配就拒绝**（用户决策"直接拒绝 + 提示重新生成"）。
        _okeys = {k for g in outline["groups"] for k in (g.get("keys") or [])}
        _hit = len([k for k in _okeys if k in key2p])
        _why = ""
        if not outline.get("slug"):
            _why = "该大纲未登记归属（旧版本），无法确认属于当前切片"
        elif str(outline["slug"]) != s["slug"]:
            _why = f"该大纲属于「{outline['slug']}」"
        elif _okeys and _hit / max(1, len(_okeys)) < 0.5:
            _why = f"大纲与当前切片不匹配：{len(_okeys)} 个引用键里只有 {_hit} 个属于本切片"
        if _why:
            problems.append({"where": s["slug"] + "/outline", "error": _why})
            info["outline_rejected"] = _why
            outline = None
    if outline and (outline.get("groups") or []):
        key2p = {p["ckey"]: p for p in papers}
        for gi, g in enumerate(outline["groups"], start=1):
            gp = [key2p[k] for k in (g.get("keys") or []) if k in key2p]
            if not gp:
                continue
            _gp_probs: list[dict] = []
            _fut = None
            if _pool is not None:
                _fut = _pool.submit(_llm_group, settings, llm, s, g, gp, _gp_probs)
            _group_jobs.append({"gi": gi, "g": g, "gp": gp, "probs": _gp_probs, "fut": _fut})

    # ---- 代表研究 ----
    _cp("编译：代表研究…")
    rep_blocks = []
    if "reps" in want:
        for i, p in enumerate(reps, start=1):
            au = (p["authors"][0].split()[-1] + " 等") if p.get("authors") else ""
            head = "，".join(x for x in [au, p["year"] or "", p["venue"] or ""] if x)
            body = []
            tldr = strip_meta_noise(p.get("tldr") or "")
            if len(tldr) < 30 and not strip_meta_noise(p.get("contribution") or ""):
                p["_skip_reason"] = "笔记质量不足"
            contrib = strip_meta_noise(p.get("contribution") or "")
            limit_ = strip_meta_noise(p.get("limitation") or "")
            if tldr:
                body.append(f"**要点**：{_clip(tldr, int(spec.get('tldr_clip_chars', 230)))}")
            if contrib:
                body.append(f"**贡献**：{_clip(contrib, int(spec.get('contribution_clip_chars', 180)))}")
            if limit_:
                body.append(f"**局限**：{_clip(limit_, 160)}")
            if not body:
                body.append("（本库暂无该篇精读摘要，仅按题录列入；"
                            f"可运行 `zjnote ingest note --doc {p['doc_id']}` 补生成。）")
            rep_blocks.append(f"#### {i}. {p['title']} [[@{p['ckey']}]]\n（{head}）\n\n"
                              + "\n".join(body))
        # v1.12.0（S1）：**整块删除**「横向对比」。用户裁决："做不好就不要做了，不要白费 token"。
        # 理由留档：dimensions 全塌缩成单一取值是常态（representative 切片常同年同会议），
        # 裁剪后剩下的信息量 < 它占的版面与读者注意力；穷举替代方案（真表/真统计）成本 >> 收益。
        reps_md = "\n\n".join(rep_blocks)
    else:
        reps_md = parent_sections.get("reps", "")

    # ---- 小结 ----
    _cp("编译：小结…")
    outlook = ""
    _outlook_fallback = ""
    if "outlook" in want:
        tag_cnt: dict[str, int] = {}
        for p in papers:
            for t in p["tags"]:
                if t in DOMAIN_TAGS:
                    continue
                tag_cnt[t] = tag_cnt.get(t, 0) + 1
        top = "、".join(t for t, _ in sorted(tag_cnt.items(), key=lambda x: -x[1])[:6]) or "（无）"
        ydist = ", ".join(f"{y}({len(by_year[y])})" for y in sorted(by_year, key=_year_key))
        _outlook_fallback = (f"- 本切片论文集中于标签：{top}；\n- 年份分布：{ydist}；\n"
                             "- （LLM 串联段未启用或生成失败，本条为骨架统计概述。）")
        if _pool is not None:
            _par_probs["outlook"] = []
            _futs["outlook"] = _pool.submit(_llm_outlook, settings, llm, s, reps, spec,
                                            _par_probs["outlook"])
        else:
            outlook = _outlook_fallback
    else:
        outlook = parent_sections.get("outlook", "")

    # ---- 合并并行 LLM 结果（固定顺序；各段失败独立兜底，不拖死整篇） ----
    if _pool is not None:
        try:
            _pool.shutdown(wait=True)
        except Exception:
            pass
    if "intro" in want and "intro" in _futs:
        try:
            intro = _futs["intro"].result() or ""
        except Exception as e:                              # noqa: BLE001
            problems.append({"where": s["slug"] + "/intro",
                             "error": f"{type(e).__name__}: {str(e)[:160]}"})
            intro = ""
        problems.extend(_par_probs.get("intro") or [])
        info["llm_intro"] = bool(intro)
        if not intro:
            intro = _intro_fallback
    if _group_jobs:
        key2p = {p["ckey"]: p for p in papers}
        parts: list[str] = []
        _kept_groups = 0
        for job in _group_jobs:
            g, gp = job["g"], job["gp"]
            text = ""
            _llm_ok = False
            if job["fut"] is not None:
                try:
                    text = job["fut"].result() or ""
                except Exception as e:                      # noqa: BLE001
                    problems.append({"where": s["slug"] + "/group",
                                     "error": f"{type(e).__name__}: {str(e)[:160]}"})
                    text = ""
                _llm_ok = bool(text)
                problems.extend(job["probs"] or [])
            if not text:
                # 兜底：不编造，只列本组论文与共同问题
                text = (f"本组共 {len(gp)} 篇，围绕「{g.get('problem') or '同一问题'}」展开："
                        + "、".join(f"[[@{p['ckey']}]]" for p in gp[:12]) + "。")
            parts.append(f"### {job['gi']}. {g.get('title') or ('第 %d 组' % job['gi'])}\n\n{text}")
            _kept_groups += 1
            groups_info.append({"title": g.get("title"), "keys": [p["ckey"] for p in gp],
                                "leads": g.get("leads") or [], "llm": _llm_ok})
        if _kept_groups and outline.get("narrative"):
            parts.insert(0, outline["narrative"])
        group_md = "\n\n".join(parts) if _kept_groups else ""
        info["outline_groups"] = len(groups_info)
        info["outline_source"] = outline.get("source") or "llm"
    if "outlook" in want and "outlook" in _futs:
        try:
            outlook = _futs["outlook"].result() or ""
        except Exception as e:                              # noqa: BLE001
            problems.append({"where": s["slug"] + "/outlook",
                             "error": f"{type(e).__name__}: {str(e)[:160]}"})
            outlook = ""
        problems.extend(_par_probs.get("outlook") or [])
        info["llm_outlook"] = bool(outlook)
        if not outlook:
            outlook = _outlook_fallback

    # ---- 参考文献 ----
    _cp("编译：参考文献…")
    head_lines = [f"# {s['title']}", "",
                  "> 自动生成综述：骨架由库内 note.md 字段汇编，引言/小结可由 LLM 串联；"
                  f"论文 {len(papers)} 篇 · 代表 {len(reps)} 篇。", ""]
    if group_md:
        body_md = "\n\n".join(head_lines + [
            "## 一、引言", "", intro, "",
            "## 二、子主题（按大纲）", "", group_md, "",
            "## 三、发展脉络（按年份）", "", timeline, "",
            "## 四、代表研究", "", reps_md, "",
            "## 五、小结与研究展望", "", outlook, "",
        ])
    else:
        body_md = "\n\n".join(head_lines + [
            "## 一、引言", "", intro, "",
            "## 二、发展脉络（按年份）", "", timeline, "",
            "## 三、代表研究", "", reps_md, "",
            "## 四、小结与研究展望", "", outlook, "",
        ])
    order: list[str] = []
    for k in RE_CIT.findall(body_md):
        if k in allowed and k not in order:
            order.append(k)
    key2paper = {p["ckey"]: p for p in papers}
    ref_lines = []
    for k in order:
        p = key2paper[k]
        try:
            from labs_core.cite import render_one
            ref_lines.append(f"- [[@{k}]] {render_one(settings, p['doc_id'], 'gbt7714')}")
        except Exception as e:
            ref_lines.append(f"- [[@{k}]] {p['title']}")
            problems.append({"where": s["slug"] + "/refs", "key": k, "error": str(e)[:120]})
    refs = "\n".join(ref_lines) if ref_lines else "（无）"
    markdown = body_md + "\n## 参考文献\n\n" + refs + "\n"

    info["ref_count"] = len(order)
    # v1.28.0（R27-③）：**把"这一版到底有多少是模型写的"变成可判定的字段**。
    # 动机：`survey_compile` 路由挂掉时整条链路会静默退化（引言/小结/每组都走兜底），
    # 旧元数据里 `llm_intro=false` 只是三个布尔之一，调用方没有任何单一信号可以说
    # "这一版是降级稿，不要存、不要算钱"。这里给一个聚合判据，供 API 层**拒绝落盘**。
    _llm_groups_n = sum(1 for g in groups_info if g.get("llm"))
    info["llm_groups_ok"] = _llm_groups_n
    info["llm_sections_ok"] = (int(bool(info.get("llm_intro")))
                               + int(bool(info.get("llm_outlook"))) + _llm_groups_n)
    info["llm_degraded"] = bool(use_llm and llm is not None and info["llm_sections_ok"] == 0)
    # v1.42.2（D25）：**引用键归一化**。模型偶尔把 arXiv 号当引用键（`[[@2611.22215]]`），
    # 而锚点是 bibkey ⇒ 正文里全是死链（`qa tasks` 的 W53 会报"锚点不在库内"）。
    # 这里在落库前统一映射；找不到的键保持原样（不掩盖真问题）。
    sections = {"intro": intro, "timeline": timeline, "reps": reps_md, "outlook": outlook,
                "refs": refs}
    sections = {k: normalize_cites(v, papers) for k, v in sections.items()}
    intro, timeline, reps_md = sections["intro"], sections["timeline"], sections["reps"]
    outlook, refs = sections["outlook"], sections["refs"]
    markdown = normalize_cites(markdown, papers)
    if group_md:
        sections["groups"] = group_md
        info["groups"] = groups_info
    return CompileResult(slug=s["slug"], title=s["title"], markdown=markdown,
                         sections=sections, info=info, problems=problems,
                         allowed=sorted(allowed))




def normalize_cites(text: str, papers: list[dict]) -> str:
    """把模型写出的**库内不认识**的引用键映射回该篇的 `ckey`。

    为什么需要（v1.42.2 第四十二轮 D25）：模型经常把**arXiv 号**当引用键写
    （`[[@2611.22215]]`），而库里的锚点是 `bibkey`/`doc_id`（如 `liu2026communicate`）。
    结果是提案/正文里的引用**一条都点不回去**——`qa tasks` 的 W53 就报
    "锚点不在库内"，用户看到的是"综述里全是死链"。

    这里只做**保守替换**：键已在白名单里就原样保留；否则按 `arxiv` 字段（含去版本号）
    找回对应论文；仍找不到就不动（让 W53 继续报，不掩盖真问题）。
    """
    if not text:
        return text
    known = {str(p.get("ckey") or "") for p in papers}
    by_ax: dict[str, str] = {}
    for p in papers:
        ck = str(p.get("ckey") or "")
        if not ck:
            continue
        ax = str(p.get("arxiv") or p.get("id") or "").strip()
        if ax:
            by_ax.setdefault(ax, ck)
            by_ax.setdefault(re.sub(r"v\d+$", "", ax), ck)
    if not by_ax:
        return text

    def _repl(m: "re.Match[str]") -> str:
        k = m.group(1)
        if k in known:
            return m.group(0)
        kk = k.split(":", 1)[-1].strip()
        for cand in (kk, re.sub(r"v\d+$", "", kk)):
            if cand in by_ax:
                return f"[[@{by_ax[cand]}]]"
        return m.group(0)

    return RE_CIT.sub(_repl, text)


def propose_section(settings: Settings, s: dict, section: str, existing: str,
                    new_papers: list[dict], llm) -> tuple[str, list[dict]]:
    """增量提案：把新增文献融进指定小节，返回新正文 + problems。"""
    problems: list[dict] = []
    material = "\n".join(
        f"- [[@{p['ckey']}]] {p['title']} ({p['year'] or '?'}, {p['venue'] or '—'})"
        + (f"：{_clip(p.get('tldr') or '', 200)}" if p.get("tldr") else "")
        for p in new_papers)
    text = _llm_section(settings, llm, s, section, existing, material, problems)
    return text, problems
