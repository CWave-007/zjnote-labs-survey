"""手动分类 → 综述大纲（v1.18.0，R17-③ 两段式）。

为什么分两段（用户决策 4）：
  · 一步成文时，结构一旦跑偏只能整篇重生成，既费调用又难纠偏；
  · 先出大纲，用户能改名/剔除/确认，再成文——这正是"系统内部提示词引导 + LLM 发挥能力"的落点：
    提示词负责**约束**（只能用清单内论文、每篇只归一组、key 逐字不改），LLM 负责**组织与命名**。

硬约束（`validate_outline`，不过就红、不生成正文）：
  1. 每个 key 必须在本分类的论文清单里（防杜撰引用）；
  2. 每篇论文**只能出现在一个子主题**里（防重复计数）；
  3. 子主题 2–8 个，每个至少 1 篇；
  4. `leads`（代表论文）必须是该组内的 key。
"""
from __future__ import annotations

import json
import re

from labs_core import files as F
from labs_llm import prompts as P


SCOPE_LIMIT = 60


def pick_scope_papers(papers: list[dict], mode: str = "auto", keys=None,
                      limit: int = SCOPE_LIMIT) -> list[dict]:
    """按本次写作范围取论文集合（D2；唯一入口）。

    - ``all``：切片全部（显式高级选项，材料给 compact 清单，成本/耗时更高）；
    - ``sample``：超过 ``limit`` 时按年份排序后**确定性均匀抽样** ``limit`` 篇；
    - ``keys``：用户显式指定的 ckey 集合（保持切片顺序）；
    - ``auto``：≤limit 用 all，否则 sample（默认）。
    """
    ps = list(papers or [])
    m = str(mode or "auto").strip().lower()
    if m == "keys":
        ks = {str(k) for k in (keys or [])}
        if ks:
            picked = [p for p in ps if str(p.get("ckey")) in ks]
            if picked:
                return picked
        # keys 为空/全不匹配 → 退回默认（调用方会给出提示）
        m = "sample" if len(ps) > limit else "all"
    if m == "all" or len(ps) <= limit:
        return ps
    if limit <= 0:
        return ps
    ordered = sorted(ps, key=lambda p: (str(p.get("year") or ""), str(p.get("ckey") or "")))
    n = len(ordered)
    want = min(int(limit), n)
    if want >= n:
        return ordered
    if want == 1:
        return [ordered[-1]]
    idx = sorted({int(round(i * (n - 1) / (want - 1))) for i in range(want)})
    out = [ordered[i] for i in idx]
    if len(out) < want:
        chosen = {str(p.get("ckey")) for p in out}
        for p in ordered:
            if str(p.get("ckey")) not in chosen:
                out.append(p); chosen.add(str(p.get("ckey")))
            if len(out) >= want:
                break
    return out


def _material(papers: list[dict], limit: int | None = None, compact: bool = False) -> str:
    lines = []
    for p in (papers[:limit] if limit else papers):
        bits = [f"{p['ckey']}", str(p.get("year") or "—"),
                (p.get("title") or "")[: (70 if compact else 110)]]
        if not compact:
            tldr = (p.get("tldr") or "").strip().replace("\n", " ")
            if tldr:
                bits.append(tldr[:150])
        lines.append(" ｜ ".join(bits))
    return "\n".join(lines)


def _stamp(out: dict, sl: dict) -> dict:
    """给大纲打上**归属**（v1.21.0，R20-③）：它属于哪个切片、哪一版论文集。

    没有这两个字段，大纲会被拿到别的切片上套用而我们毫无察觉
    （用户看到"写作大纲 · MoE 推理与通信"出现在别的切片上，就是这么来的）。
    """
    out["papers"] = len(sl.get("papers") or [])
    out["slug"] = str(sl.get("slug") or "")
    try:
        from labs_survey import slices as _sl
        out["fingerprint"] = _sl.fingerprint(sl.get("papers") or [])
        # v1.53.7：大纲归属用**论文集集合指纹**；元数据变化不使大纲过期。
        out["set_fingerprint"] = _sl.papers_set_fingerprint(sl.get("papers") or [])
    except Exception:
        pass
    return out


def build_outline(settings, sl: dict, llm, *, use_llm: bool = True,
                  user_prompt: str = "", scope: str = "auto", scope_keys=None) -> dict:
    """为切片生成大纲（D2：材料/提示词/允许集合同一范围）。

    LLM 不可用时退化为"按年份分组"的确定性大纲（不编造）。
    返回的大纲带 ``scope={"mode","keys","count","total","limit"}``；调用方必须按
    ``scope["keys"]`` 作为允许集合校验/修复/成文，不能再拿整切片集合去校验抽样大纲。
    """
    all_papers = sl.get("papers") or []
    mode = str(scope or "auto").strip().lower()
    if mode not in ("auto", "all", "sample", "keys"):
        mode = "auto"
    if mode == "auto":
        mode = "sample" if len(all_papers) > SCOPE_LIMIT else "all"
    scoped = pick_scope_papers(all_papers, mode=mode, keys=scope_keys)
    if not scoped:
        scoped = list(all_papers); mode = "all"
    if mode == "keys" and len(scoped) == len(all_papers) and scope_keys:
        # 全选时等价 all；保持 keys 语义（用于回显）
        pass
    out = _stamp(_build_outline_inner(settings, sl, llm, use_llm=use_llm,
                                      user_prompt=user_prompt, papers=scoped,
                                      total=len(all_papers), scope_mode=mode), sl)
    out["scope"] = {"mode": mode, "keys": [str(p["ckey"]) for p in scoped],
                    "count": len(scoped), "total": len(all_papers), "limit": SCOPE_LIMIT}
    return out


def _build_outline_inner(settings, sl: dict, llm, *, use_llm: bool = True,
                         user_prompt: str = "", papers: list[dict] | None = None,
                         total: int | None = None, scope_mode: str = "all") -> dict:
    all_papers = sl.get("papers") or []
    papers = list(papers if papers is not None else all_papers)
    total = int(total if total is not None else len(all_papers))
    col = sl.get("collection") or {}
    meta = {"name": col.get("name") or sl.get("title") or sl.get("slug"),
            "note": col.get("note") or "", "prompt": col.get("prompt") or ""}
    prompt = (user_prompt or meta["prompt"] or "（无）").strip()
    if not (use_llm and llm is not None):
        return _fallback_outline(papers, meta)
    if scope_mode == "sample" and total > len(papers):
        scope_note = (f"从切片共 {total} 篇中按年份均匀抽样的 {len(papers)} 篇"
                      f"（本次写作范围；不是整切片）")
    elif scope_mode == "keys" and total > len(papers):
        scope_note = f"用户选定的 {len(papers)} 篇（切片共 {total} 篇；其余不纳入本次综述）"
    else:
        scope_note = f"切片全部 {total} 篇"
    text = P.SURVEY_OUTLINE.format(
        papers=len(papers), total=total, scope_note=scope_note,
        name=meta["name"], note=meta["note"] or "（无）",
        user_prompt=prompt,
        material=_material(papers, limit=None, compact=len(papers) > 120))
    # 走项目统一的 LLM 门面（`LLM.chat`）：它带路由/预算/长缓存/用量记账，
    # 直接调底层 HTTP 会绕过缓存与成本统计（E46 的老坑：接口"通了"但统计全空）。
    try:
        # thinking="off" 是**必须**的：survey_compile 路由默认 thinking=high，
        # 20 万字材料 + 长推理会把 max_tokens 全烧在思维链上，正文为空（实测 finish=length、
        # 报"模型返回空内容"）。大纲是结构化归纳，不需要长链推理。
        # v1.53.10：慢网/Windows 下单次大纲 >180s（translation 实测 264s）；给 300/360s，
        # 避免大纲超时写熔断后成文直接「冷却期」失败。仍保留 high 路由（成文首轮 180s）。
        res = llm.chat("survey_compile", [{"role": "user", "content": text}],
                       json_mode=True,
                       max_tokens=(4000 if len(papers) <= 60 else 16000),
                       temperature=0.2, thinking="off",
                       timeout=(300.0 if len(papers) <= 60 else 360.0),
                       deadline_s=(360.0 if len(papers) <= 60 else 420.0),
                       prompt_version=P.version_of("SURVEY_OUTLINE"),
                       cache_meta={"slug": sl.get("slug"), "part": "outline"})
        raw = getattr(res, "text", "") or ""
    except Exception as e:                                  # noqa: BLE001
        out = _fallback_outline(papers, meta)
        out["problem"] = f"LLM 调用失败（{type(e).__name__}: {str(e)[:80]}），已退化为按年份分组"
        return out
    data = _parse_json(raw or "")
    # v1.28.0（R27-⑥）：**原始输出必须留证**。
    # 事故：用户反复看到"大纲校验未通过：大纲没有任何子主题"，但库里只有 `groups=[]`，
    # 无法判断是"模型没给 groups"还是"我们没取到"（实测 v019：narrative 有 102 字、groups 为零）。
    raw_path = _save_raw(settings, sl.get("slug"), raw, data)
    if not data:
        out = _fallback_outline(papers, meta)
        out["problem"] = "LLM 输出不是可解析的 JSON，已退化为按年份分组"
        out["_raw_path"] = raw_path
        return out
    out = {"narrative": str(data.get("narrative") or "").strip(),
           "groups": [], "source": "llm", "prompt": prompt,
           "name": meta["name"], "note": meta["note"], "_raw_path": raw_path}
    # v1.28.0（R27-⑥）：**groups 键名不再写死**。换 provider 后模型常把子主题放在
    # subtopics / sections / themes；旧实现只认 `groups`，一个语义完全正确的大纲会被判"零子主题"。
    _raw_groups = None
    for _k in ("groups", "subtopics", "sub_topics", "sections", "themes", "clusters"):
        _v = data.get(_k)
        if isinstance(_v, list) and _v:
            _raw_groups = _v
            break
    if _raw_groups is None and isinstance(data.get("groups"), list):
        _raw_groups = data.get("groups")
    for g in _raw_groups or []:
        if not isinstance(g, dict):
            continue
        keys = [str(k) for k in (g.get("keys") or g.get("papers") or g.get("paper_keys") or [])]
        out["groups"].append({"title": str(g.get("title") or g.get("name") or "").strip()[:40],
                              "problem": str(g.get("problem") or "").strip()[:200],
                              "keys": keys,
                              "leads": [str(k) for k in (g.get("leads")
                                                         or g.get("representative") or [])]})
    if not out["groups"]:
        # 走到这里说明确实没取到子主题：把原文开头带进 problem，别让用户只看到一句空结论。
        out["problem"] = ("模型返回的 JSON 里找不到子主题字段（groups/subtopics/sections…）；"
                          f"原文片段：{(raw or '')[:400]}")
    else:
        # v1.53.11：**跨子主题重复论文自动归位**。Windows 真机实测模型把同一篇论文放进两个
        # 子主题 → 硬校验 `dup_key` 直接判"大纲未通过校验"，整条生成失败（用户看到的是
        # "大纲未通过校验"却不知改哪）。重复不编造新信息：保留**首次出现**的子主题，后续组
        # 删除该 key；被清空的组丢弃；只记 `_deduped` 供审计。
        _dedupe_outline_groups(out)
    return out


def _dedupe_outline_groups(out: dict) -> int:
    """跨组重复 key 归位：保留首次出现，后续删除；空组丢弃；leads 同步收敛。"""
    seen: set[str] = set()
    kept: list[dict] = []
    removed = 0
    for g in out.get("groups") or []:
        keys = []
        for k in g.get("keys") or []:
            if k in seen:
                removed += 1
                continue
            seen.add(k); keys.append(k)
        g["keys"] = keys
        g["leads"] = [k for k in (g.get("leads") or []) if k in keys]
        if keys:
            kept.append(g)
    out["groups"] = kept
    if removed:
        out["_deduped"] = int(removed)
    return removed


def _save_raw(settings, slug, raw: str, parsed: dict | None) -> str:
    """把大纲 LLM 的原始输出落盘（`data/qa/outline_raw/<slug>-<ts>.json`），返回路径。"""
    try:
        import time as _t
        from pathlib import Path as _P
        base = _P(getattr(settings, "data_dir", _P("data"))) / "qa" / "outline_raw"
        base.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if (c.isalnum() or c in "-_.") else "-" for c in str(slug or "unknown"))[:80]
        p = base / f"{safe}-{_t.strftime('%Y%m%dT%H%M%S')}.json"
        F.atomic_write_json(p, {"slug": slug, "raw": raw or "", "parsed": parsed,
                                "top_keys": sorted(parsed.keys())
                                if isinstance(parsed, dict) else []},
                            indent=1, newline=False)
        return str(p)
    except Exception:
        return ""


def _fallback_outline(papers: list[dict], meta: dict) -> dict:
    """确定性兜底：按年份三段分组（绝不编造子主题名）。"""
    years = sorted({str(p.get("year") or "") for p in papers if str(p.get("year") or "").isdigit()})
    groups: list[dict] = []
    if len(years) >= 3:
        cuts = [years[len(years) // 3], years[2 * len(years) // 3]]
        buckets = {"早期工作（≤%s）" % cuts[0]: [], "中期推进（%s–%s）" % (cuts[0], cuts[1]): [],
                   "近期进展（>%s）" % cuts[1]: []}
        for p in papers:
            y = str(p.get("year") or "")
            if not y.isdigit():
                continue
            if y <= cuts[0]:
                buckets[list(buckets)[0]].append(p)
            elif y <= cuts[1]:
                buckets[list(buckets)[1]].append(p)
            else:
                buckets[list(buckets)[2]].append(p)
    else:
        buckets = {"全部论文": list(papers)}
    for name, ps in buckets.items():
        if not ps:
            continue
        ps = sorted(ps, key=lambda x: str(x.get("year") or ""))
        groups.append({"title": name, "problem": "（按年份自动分组，未使用模型）",
                       "keys": [p["ckey"] for p in ps],
                       "leads": [ps[0]["ckey"]]})
    return {"narrative": "", "groups": groups, "source": "fallback", "prompt": "",
            "name": meta.get("name", ""), "note": meta.get("note", "")}


def _parse_json(raw: str) -> dict | None:
    t = (raw or "").strip()
    t = re.sub(r"^```(?:json)?|```$", "", t, flags=re.M).strip()
    try:
        return json.loads(t)
    except Exception:
        pass
    m = re.search(r"\{.*\}", t, re.S)              # 兜底：截取第一个大括号块
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            return None
    return None


def sanitize_outline(outline: dict, allowed: set[str]) -> tuple[dict, list[dict]]:
    """服务端大纲修复（D2/D3；唯一修复入口）：未知 key / 重复 / leads 越界 / 空组 / >8 组。

    只做"保守修复"：**不编造新 key**、不新增组；未知 key 直接移除并记录；重复保留首次出现；
    leads 只保留本组内 key；空组丢弃；>8 组时把多出的组并入第 8 组（论文不丢）。
    返回 `(sanitized, repairs)`；调用方必须再做 `validate_outline_detailed`。
    """
    allowed = {str(k) for k in (allowed or set())}
    base = dict(outline or {})
    repairs: list[dict] = []
    raw_groups = base.get("groups")
    if not isinstance(raw_groups, list):
        raw_groups = []
        if base.get("groups"):
            repairs.append({"kind": "bad_groups", "msg": "groups 不是数组，已丢弃"})
    seen: set[str] = set()
    groups: list[dict] = []
    for gi, g in enumerate(raw_groups):
        if not isinstance(g, dict):
            repairs.append({"kind": "bad_group", "msg": f"第 {gi + 1} 组不是对象，已丢弃"})
            continue
        title = str(g.get("title") or g.get("name") or "").strip()[:40] or f"第 {len(groups) + 1} 组"
        raw_keys = g.get("keys") or g.get("papers") or g.get("paper_keys") or []
        keys: list[str] = []
        for k0 in raw_keys:
            k = str(k0)
            if k not in allowed:
                repairs.append({"kind": "unknown_key", "group": gi, "title": title,
                                "key": k, "msg": f"子主题「{title}」引用了清单外的 key：{k}（已移除）"})
                continue
            if k in seen:
                repairs.append({"kind": "dup_key", "group": gi, "title": title,
                                "key": k, "msg": f"论文 {k} 重复出现在「{title}」（已移除重复）"})
                continue
            seen.add(k); keys.append(k)
        raw_leads = [str(x) for x in (g.get("leads") or [])]
        leads = [k for k in raw_leads if k in keys]
        if len(leads) != len(raw_leads):
            repairs.append({"kind": "lead_outside", "group": gi, "title": title,
                            "msg": f"子主题「{title}」的代表论文不在本组清单内（已移除）"})
        # 去重 leads
        leads = list(dict.fromkeys(leads))
        if not keys:
            repairs.append({"kind": "empty_group", "group": gi, "title": title,
                            "msg": f"子主题「{title}」移除无效/重复 key 后为空，已丢弃"})
            continue
        groups.append({"title": title,
                       "problem": str(g.get("problem") or "").strip()[:200],
                       "keys": keys, "leads": leads})
    if len(groups) > 8:
        keep = groups[:8]
        for ex in groups[8:]:
            keep[7]["keys"].extend(ex["keys"])
            keep[7]["leads"].extend(ex.get("leads") or [])
            repairs.append({"kind": "too_many_groups", "title": ex.get("title") or "",
                            "msg": f"子主题超过 8 个，已把「{ex.get('title') or '多出组'}」并入第 8 组"})
        keep[7]["leads"] = list(dict.fromkeys(
            [k for k in keep[7]["leads"] if k in set(keep[7]["keys"])]))
        groups = keep
    base["groups"] = groups
    base["narrative"] = str(base.get("narrative") or "").strip()
    return base, repairs


def validate_outline_detailed(outline: dict, allowed: set[str]) -> tuple[bool, list[dict]]:
    """大纲硬校验（**结构化**版本，v1.34.0 / 第 33 轮·P2）。

    返回 `(ok, problems)`，`problems` 每条是
    `{"group": <组下标，-1 表示全局>, "title": <组名>, "kind": <问题类>, "msg": <中文说明>, "key": <可选>}`。

    为什么要结构化：旧实现只返回一串中文，前端**无法告诉用户"是哪一组哪一篇错了"**、
    也没法点一下跳到那一组（用户 2026-11-14："不知道哪里能改、也不知道该怎么改"）。
    """
    problems: list[dict] = []
    groups = outline.get("groups") or []
    if not groups:
        return False, [{"group": -1, "title": "", "kind": "empty", "msg": "大纲没有任何子主题"}]
    if len(groups) > 8:
        problems.append({"group": -1, "title": "", "kind": "too_many_groups",
                         "msg": f"子主题 {len(groups)} 个（上限 8）"})
    seen: dict[str, str] = {}
    for i, g in enumerate(groups):
        title = g.get("title") or f"第 {i + 1} 组"
        keys = g.get("keys") or []
        if not keys:
            problems.append({"group": i, "title": title, "kind": "empty_group",
                             "msg": f"子主题「{title}」没有任何论文"})
        for k in keys:
            if k not in allowed:
                problems.append({"group": i, "title": title, "kind": "unknown_key", "key": k,
                                 "msg": f"子主题「{title}」引用了清单外的 key：{k}"})
            if k in seen:
                problems.append({"group": i, "title": title, "kind": "dup_key", "key": k,
                                 "msg": f"论文 {k} 同时出现在「{seen[k]}」与「{title}」"})
            else:
                seen[k] = title
        for k in g.get("leads") or []:
            if k not in keys:
                problems.append({"group": i, "title": title, "kind": "lead_outside",
                                 "key": k,
                                 "msg": f"子主题「{title}」的代表论文 {k} 不在本组清单内"})
    return (not problems), problems


def validate_outline(outline: dict, allowed: set[str]) -> tuple[bool, list[str]]:
    """大纲硬校验：引用键必须在白名单、每篇只归一组、组数 2–8、leads 属于本组。

    ⚠️ 输出**文字**保持不变（旧调用方与门禁都按文字断言）；结构化信息走
    `validate_outline_detailed()`（v1.34.0 起为唯一实现，本函数只是它的文字投影）。
    """
    ok, problems = validate_outline_detailed(outline, allowed)
    return ok, [p["msg"] for p in problems]


def render_markdown(outline: dict) -> str:
    """大纲 → markdown（存进 survey_runs.markdown，UI 直接渲染）。"""
    lines = [f"# 写作大纲 · {outline.get('name') or ''}", ""]
    if outline.get("narrative"):
        lines += ["## 叙事主线", "", outline["narrative"], ""]
    if outline.get("note"):
        lines += [f"> 分类说明：{outline['note']}", ""]
    lines.append("## 子主题")
    for i, g in enumerate(outline.get("groups") or []):
        leads = "、".join(f"`{k}`" for k in (g.get("leads") or []))
        lines.append("")
        lines.append(f"### {i + 1}. {g.get('title') or '（未命名）'}"
                     f"（{len(g.get('keys') or [])} 篇）")
        if g.get("problem"):
            lines.append(f"- 共同问题：{g['problem']}")
        if leads:
            lines.append(f"- 代表论文：{leads}")
        lines.append(f"- 论文：{'、'.join('`' + k + '`' for k in (g.get('keys') or []))}")
    if outline.get("source") == "fallback":
        lines += ["", f"> 说明：{outline.get('problem') or '未使用模型，按年份自动分组'}"]
    return "\n".join(lines) + "\n"
