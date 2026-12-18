"""综述切片：dom / sub(domain×tag) / theme(跨域 tag) / topic(题名聚类)。

切片完全由当下数据驱动 —— 新论文入库后重跑即自动跟随；
v0.1 的 topic 聚类逻辑（tf-idf + 确定性 k-means）经实战验证，原样继承。
"""
from __future__ import annotations

import time

import hashlib
import json
import math
import re
import sqlite3

from labs_core.config import Settings
from labs_core import files as F
from labs_core import store

_TOPIC_STOP = {
    "the", "a", "an", "of", "for", "and", "on", "in", "to", "with", "via", "by", "from", "at",
    "as", "is", "are", "be", "using", "based", "towards", "toward", "against", "into", "over",
    "under", "between", "through", "their", "its", "our", "your", "his", "her", "we", "they",
    "this", "that", "these", "those", "all", "each", "both", "such", "when", "what", "how",
    "why", "which", "who", "whom", "about", "after", "before", "during",
    "arxiv", "cs", "lg", "astro", "ph", "eess", "sy", "dc", "ni",
    "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
}
_TOPIC_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-]*")
_TOPIC_CAMEL = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")
_TOPIC_KEEP = {"moe", "llm", "llms", "gpu", "gpus", "ai", "cpo", "npo", "lpo", "ocs", "rdma",
               "nccl", "fp8", "pde", "si", "sic", "inn", "slo", "slos", "tco", "dsp", "pam",
               "wdm", "sdm", "tdm", "hbm", "nic", "dpu", "tpu", "tpu", "llmops"}


# ---------------------------------------------------------------------------
# 数据加载
# ---------------------------------------------------------------------------

# F-19：本模块的**模块级缓存**就地登记（谁写缓存谁声明），
# `core.meminfo` 按固定顺序把它们拼成报告用的 REGISTRY（输出与旧版逐字一致）。
CACHES: list[tuple[str, str, str]] = [
    ("zjnote.survey.slices", "_PAPERS_CACHE", "切片用论文全量缓存"),
]


def load_papers(settings: Settings) -> list[dict]:
    """归一化论文记录（含 note.md 抽取的 TL;DR/核心贡献）。

    v1.28.0（R27-⑪）：**引用键必须唯一**（纵深防御）。
    旧实现只校验字符集与长度，于是"同一作者+同年+同一首词"的两篇会拿到同一个键
    （实测 3 组/6 篇），导致：兜底大纲必然校验失败、正文 `[[@key]]` 指向不可判定、
    切片篇数与唯一键数对不上。历史数据已由 `scripts/ckey_dedupe.py` 迁移；
    这里再兜一层——若将来又出现撞键（新入库论文），**第二篇起**自动加 6 位哈希后缀，
    保留"文档 id 字典序最小者用原键"的确定性规则（与迁移脚本口径一致）。
    """
    rows = []
    for domain, pdir, meta in F.iter_documents(settings):
        pid = str(meta.get("id") or pdir.name)
        bibkey = (meta.get("bibkey") or "").strip()
        # 引用键必须能被解析器逐字匹配：v0.1 对作者极多的论文生成过上百字符的"人名串联"
        # 假 bibkey（实测 14 例），这类键既不可读也无法在正文里安全引用 → 回退 domain/id。
        ckey = bibkey if (re.fullmatch(r"[A-Za-z0-9._/-]{1,64}", bibkey)) else f"{domain}/{pid}"
        if len(ckey) > 120:          # 极少数论文的 id 本身就超长 → 截断 + 短哈希，保证可解析且唯一
            import hashlib as _h
            ckey = f"{domain}/{pid[:96]}-{_h.sha1(pid.encode()).hexdigest()[:6]}"
        note_path = pdir / "note.md"
        note = note_path.read_text(encoding="utf-8", errors="replace") if note_path.exists() else ""
        tags = meta.get("tags") or []
        if isinstance(tags, str):
            tags = [t.strip() for t in re.split(r"[,;]", tags) if t.strip()]
        rows.append({
            "doc_id": F.doc_id(domain, pid),
            "domain": domain,
            "id": pid,
            "title": str(meta.get("title") or pid),
            "authors": meta.get("authors") or [],
            "year": str(meta.get("year") or "").strip(),
            "venue": str(meta.get("venue") or ""),
            "doi": str(meta.get("doi") or ""),
            "tags": [str(t).strip() for t in tags if str(t).strip()],
            "bibkey": bibkey,
            "ckey": ckey,
            # v1.42.2（第四十二轮 D25）：把 arXiv 号带进记录，供引用键归一化使用
            # （模型常把 arXiv 号当引用键写，而库里的锚点是 bibkey/doc_id）。
            "arxiv": str(meta.get("arxiv") or ""),
            "status": str(meta.get("status") or ""),
            "added": str(meta.get("added") or ""),
            "note": note,
            "tldr": F.clean_section(F.section(note, ["TL;DR", "TLDR"]), 240),
            "contribution": (F.section(note, ["核心贡献"]).splitlines() or [""])[0].lstrip("-* ").strip(),
            "limitation": F.clean_section(F.section(note, ["存疑与局限"]), 200),
        })
    _dedupe_ckeys(rows)
    return rows


def _dedupe_ckeys(rows: list[dict]) -> None:
    """原地把重复的 `ckey` 改成 `ckey-<sha1(doc_id)[:6]>`（字典序最小者保留原键）。"""
    import hashlib as _h
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(str(r.get("ckey") or ""), []).append(r)
    for ckey, items in by.items():
        if not ckey or len(items) < 2:
            continue
        items.sort(key=lambda x: str(x.get("doc_id") or ""))
        for it in items[1:]:
            it["ckey"] = f"{ckey}-{_h.sha1(str(it.get('doc_id') or '').encode()).hexdigest()[:6]}"


def domain_display(settings: Settings, slug: str) -> str:
    reg = settings.domains_dir / "registry.md"
    if reg.exists():
        for line in reg.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith(f"| `{slug}`"):
                cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
                if len(cells) >= 2 and cells[1]:
                    return cells[1]
    return slug


# ---------------------------------------------------------------------------
# 切片
# ---------------------------------------------------------------------------

def _tax_title(path: str) -> str:
    """taxonomy 路径 → 中文标题（`computer_science/ml.efficiency` → 计算机科学与技术 › 模型效率与系统）。"""
    try:
        from labs_taxonomy import taxonomy as _tax
        # 三段路径（discipline/field/topic）→ 取末段当 topic slug 再查
        node = _tax.path_of(path.split("/")[-1]) if path.count("/") >= 2 else None
        node = node or (_tax.path_of(path) if "/" not in path else None)
        if node:
            return f"{node.get('discipline_name')} › {node.get('topic_name') or node.get('field_name')}"
        for d in _tax.disciplines():
            if d["slug"] == path:
                return d.get("name") or path
            for f in d.get("fields") or []:
                if f"{d['slug']}/{f['slug']}" == path:
                    return f"{d.get('name')} › {f.get('name')}"
    except Exception:
        pass
    return path


_PAPERS_CACHE: dict[str, tuple[float, list[dict]]] = {}
PAPERS_CACHE_TTL = 180.0


def load_papers_cached(settings: Settings, ttl: float = PAPERS_CACHE_TTL) -> list[dict]:
    """带 TTL 的 `load_papers()`（v1.34.0 / P2）。

    为什么需要：`load_papers()` 要读 1438 份 meta.json + note.md（实测 ≈9 s）。
    大纲编辑面板（`GET /survey/outline/context`）每次打开都要论文清单，
    直接调它就是"点一下等 9 秒"。缓存在**导入/切片刷新**时被显式清掉（`invalidate_papers_cache`），
    所以正确性只依赖"写路径要调 refresh/register"——这条在本库已经是既有约定。
    """
    key = str(settings.data_dir)
    now = time.time()
    hit = _PAPERS_CACHE.get(key)
    if hit and (now - hit[0]) < ttl:
        return hit[1]
    t0 = time.time()
    papers = load_papers(settings)
    _PAPERS_CACHE[key] = (now, papers)
    try:
        import sys as _sys
        if _sys.stderr.isatty():
            print(f"[slices] load_papers 重新读取：{round(time.time() - t0, 1)}s / "
                  f"{len(papers)} 篇", file=_sys.stderr, flush=True)
    except Exception:
        pass
    return papers


def invalidate_papers_cache() -> None:
    """清空 `load_papers` 缓存（导入、切片重建、论文增删改后必须调用）。"""
    _PAPERS_CACHE.clear()


def build_slices(settings: Settings, papers: list[dict], spec: dict,
                 ignore_tags: set[str] | None = None,
                 with_legacy: bool | None = None) -> list[dict]:
    """构建切片列表。v1.19.0（R18-③）：**默认只产出 tax / col 两类**。

    旧的三类（dom 按文件夹 / sub 按标签 / theme 跨域 / topic 标题聚类）只保留代码路径，
    默认不产出——用户要求"彻底全量切换成新逻辑"。需要复算归档时用
    `zjnote survey slices --with-legacy`（或传 `with_legacy=True`）。
    """
    if with_legacy is None:
        try:
            with_legacy = bool(settings.survey.get("with_legacy_slices", False))
        except Exception:
            with_legacy = False
    ignore = ignore_tags or set()
    slices: list[dict] = []
    domains: dict[str, list[dict]] = {}
    for p in papers:
        domains.setdefault(p["domain"], []).append(p)
    # ---- 旧逻辑（默认不产出；仅 --with-legacy 归档复算时生成）----
    if with_legacy:
        _legacy_slices(settings, slices, domains, spec, ignore)

    # ---------------------------------------------------------------- taxonomy 切片
    # v1.13.0（T12/W20）建立；**v1.18.0（R17-③）改为读 `doc_tax`**。
    # 为什么改：旧实现拿"文件夹 domain"经 `legacy_domains` 硬映射到方向，
    # 于是 708 篇光互连论文**全部**落进 `optics.cpo`、585 篇 model-perf 全部落进 `ml.efficiency`
    # ——那不是分类，是改了个名字。现在每篇论文都有真实分类（doc_tax，覆盖率 87.8%），
    # 切片按它聚合；没有 doc_tax 的论文退回旧映射（保证老库也能出切片）。
    try:
        from labs_taxonomy import taxonomy as _tax
        from labs_survey import classify as _clf
        from labs_core import store as _store

        tax_rows = _clf.load_tax(settings)
        node_map: dict[str, list[dict]] = {}
        for p in papers:
            row = tax_rows.get(p.get("doc_id") or "") or {}
            topics = [t for t in (row.get("topics") or []) if t]
            if not topics and row.get("topic"):
                topics = [row["topic"]]
            if not topics:                       # 没有分类 → 退回旧映射（老库兼容）
                dom = str(p.get("domain") or "")
                topic = _tax.map_legacy(dom) if "/" not in dom else ""
                if topic and topic != "unclassified":
                    topics = [topic]
            keys: list[str] = []
            for t in topics:
                node = _tax.path_of(t)
                if not node:
                    continue
                keys += [f"tax--{node['discipline']}", f"tax--{node['field_path']}",
                         f"tax--{node['path']}"]
            for k in dict.fromkeys(keys):
                node_map.setdefault(k, []).append(p)
        min_papers = int(spec.get("min_branch_papers", 6))
        for key, ps in sorted(node_map.items(), key=lambda x: -len(x[1])):
            if len(ps) < min_papers:
                continue
            slug = key.replace("tax--", "tax__").replace("/", "-")
            slices.append({"slug": slug, "kind": "tax", "domain": "", "key": key[5:],
                           "title": f"{_tax_title(key[5:])} · 学科切片综述",
                           "papers": ps, "max_rep": int(spec.get("max_rep_branch", 40))})
    except Exception:
        pass

    # ---------------------------------------------------------- 手动分类切片（col--）
    # v1.18.0（R17-③）：用户手动命名的研究分类直接可写综述（两段式：先大纲、后成文）。
    try:
        from labs_survey import collect as _collect
        by_doc = {p["doc_id"]: p for p in papers}
        # ⚠ 第四十四轮修（门禁卡点，有 faulthandler 栈证据）：旧实现对**每个分类**各调一次
        # `collect.docs_of()`（各自开一个连接、各扫一批行）。分类有 30+ 个时就是 30+ 次
        # 1.5 GB 库的连接/查询，在 9p 上直接把 `qa tasks` 卡到超时。
        # 这里改成**一次性批量取成员表**（一条 SQL），再在内存里分组。
        _by_col: dict[str, list[str]] = {}
        try:
            from labs_core import store as _st
            _c = _st.connect(settings)
            try:
                for _row in _c.execute("SELECT slug, doc_id FROM collection_docs"):
                    _by_col.setdefault(str(_row["slug"]), []).append(str(_row["doc_id"]))
            finally:
                _c.close()
        except Exception:
            _by_col = {}
        for c in _collect.list_collections(settings):
            dids = _by_col.get(c["slug"]) or _collect.docs_of(settings, c["slug"])
            ps = [by_doc[d] for d in dids if d in by_doc]
            if not ps:
                continue
            slices.append({
                "slug": f"col--{c['slug']}", "kind": "col", "domain": "", "key": c["slug"],
                "title": f"{c['name']} · 我的分类综述",
                "papers": ps, "max_rep": int(spec.get("max_rep_branch", 40)),
                "collection": {"slug": c["slug"], "name": c["name"],
                               "note": c.get("note") or "", "prompt": c.get("prompt") or ""},
            })
    except Exception:
        pass

    # ---- 旧逻辑之二：跨域主题（按 tag）与主题聚类（按标题关键词）----
    # v1.19.0（R18-③）：同样只在 `with_legacy=True` 时生成。
    if with_legacy:
        themes: dict[str, list[dict]] = {}
        for p in papers:
            for t in p["tags"]:
                if t in ignore:
                    continue
                themes.setdefault(t, []).append(p)
        for t, tp in sorted(themes.items(), key=lambda x: -len(x[1])):
            if len(tp) < int(spec.get("min_theme_papers", 12)):
                continue
            if len({p["domain"] for p in tp}) < 2:
                continue
            slices.append({"slug": f"theme--{t}", "kind": "theme", "domain": "", "key": t,
                           "title": f"跨域主题 · {t}", "papers": tp,
                           "max_rep": int(spec.get("max_rep_theme", 30))})
        for d, ps in sorted(domains.items()):
            slices.extend(topic_slices(settings, d, ps, spec))
    return slices


def _legacy_slices(settings: Settings, slices: list[dict], domains: dict[str, list[dict]],
                   spec: dict, ignore: set[str]) -> None:
    """旧分类逻辑（v1.18 之前）：dom / sub / theme / **不**含 topic。

    v1.19.0（R18-③）起只在 `with_legacy=True` 时调用；页面上已不再出现。
    `topic--` 那一段（标题关键词聚类）仍在 `_topic_slices` 里，由调用方决定是否启用。
    """
    for d, ps in sorted(domains.items(), key=lambda x: -len(x[1])):
        slices.append({"slug": f"dom--{d}", "kind": "dom", "domain": d, "key": d,
                       "title": f"{domain_display(settings, d)} · 研究进展综述",
                       "papers": ps, "max_rep": int(spec.get("max_rep_domain", 30))})
    for d, ps in sorted(domains.items()):
        tags: dict[str, list[dict]] = {}
        for p in ps:
            for t in p["tags"]:
                if t in ignore or t == d:
                    continue
                tags.setdefault(t, []).append(p)
        for t, tp in sorted(tags.items(), key=lambda x: -len(x[1])):
            if len(tp) < int(spec.get("min_branch_papers", 6)):
                continue
            slices.append({"slug": f"sub--{d}--{t}", "kind": "sub", "domain": d, "key": t,
                           "title": f"{domain_display(settings, d)} › {t}",
                           "papers": tp, "max_rep": int(spec.get("max_rep_branch", 40))})


def _topic_features(title: str) -> list[str]:
    toks: list[str] = []
    for chunk in _TOPIC_WORD.findall(title or ""):
        c = chunk.strip("-")
        if not c:
            continue
        low = c.lower()
        if low in _TOPIC_KEEP:
            toks.append(low)
            continue
        if "-" in c:
            toks.append(low)
        else:
            toks.extend(w.lower() for w in _TOPIC_CAMEL.findall(c))
    toks = [w for w in toks if w and (w in _TOPIC_KEEP or len(w) >= 3)
            and w not in _TOPIC_STOP and not re.fullmatch(r"v?\d+", w)]
    grams = list(toks)
    grams += [f"{toks[i]}~{toks[i+1]}" for i in range(len(toks) - 1)]
    return grams


def topic_slices(settings: Settings, domain: str, ps: list[dict], spec: dict) -> list[dict]:
    n = len(ps)
    min_size = max(2, int(spec.get("topic_min_size", 8)))
    max_clusters = max(1, int(spec.get("topic_max_clusters", 12)))
    if n < min_size * 2:
        return []
    docs = sorted(ps, key=lambda p: (p["domain"], p["id"]))
    feats = [_topic_features(p["title"]) for p in docs]
    df: dict[str, int] = {}
    for fs in feats:
        for t in set(fs):
            df[t] = df.get(t, 0) + 1
    min_df = max(3, int(0.02 * n))
    max_df = max(min_df, int(0.25 * n))
    vocab = {t for t, c in df.items() if min_df <= c <= max_df}
    if len(vocab) < 2:
        return []
    idf = {t: math.log((n + 1) / (df[t] + 1)) + 1.0 for t in vocab}
    vec = []
    for fs in feats:
        v: dict[str, float] = {}
        for t in fs:
            if t in vocab:
                v[t] = v.get(t, 0.0) + idf[t]
        vec.append(v)

    def cos(a: dict, b: dict) -> float:
        if not a or not b:
            return 0.0
        small, big = (a, b) if len(a) <= len(b) else (b, a)
        num = sum(w * big.get(t, 0.0) for t, w in small.items())
        na = sum(x * x for x in a.values()) ** 0.5
        nb = sum(x * x for x in b.values()) ** 0.5
        return num / (na * nb + 1e-12)

    k = min(max_clusters, max(2, n // min_size))
    valid = [i for i in range(n) if vec[i]]
    if len(valid) < min_size:
        return []
    k = max(1, min(k, len(valid)))
    init0 = max(valid, key=lambda i: (sum(v * v for v in vec[i].values()), -i))
    init_idx = [init0]
    while len(init_idx) < k:
        worst, worst_d = -1, -1.0
        for i in valid:
            if i in init_idx:
                continue
            d = min(1.0 - cos(vec[i], vec[c]) for c in init_idx)
            if d > worst_d:
                worst, worst_d = i, d
        if worst < 0:
            break
        init_idx.append(worst)
    centers = [vec[i] for i in init_idx]

    def assign_step(cents):
        out = []
        for i in range(n):
            best, best_s = -1, 0.0
            for ci, cen in enumerate(cents):
                sc = cos(vec[i], cen)
                if sc > best_s + 1e-12:
                    best, best_s = ci, sc
            out.append(best)
        return out

    assign = [0] * n
    for _ in range(30):
        prev = assign
        assign = assign_step(centers)
        if assign == prev:
            break
        groups: dict[int, list[int]] = {}
        for i, c in enumerate(assign):
            if c >= 0:
                groups.setdefault(c, []).append(i)
        order = sorted(range(len(centers)), key=lambda c: -len(groups.get(c, [])))
        remap = {old: new for new, old in enumerate(order)}
        new_centers = []
        for c in order:
            memb = groups.get(c, [])
            if not memb:
                new_centers.append(centers[c])
                continue
            cen: dict[str, float] = {}
            for i in memb:
                for t, w in vec[i].items():
                    cen[t] = cen.get(t, 0.0) + w
            for t in cen:
                cen[t] /= len(memb)
            new_centers.append(cen)
        centers = new_centers
        assign = [remap[c] if c >= 0 else -1 for c in assign]

    def cluster_sizes(a):
        cs: dict[int, int] = {}
        for c in a:
            if c >= 0:
                cs[c] = cs.get(c, 0) + 1
        return cs

    sizes = cluster_sizes(assign)
    big = sorted([c for c, s in sizes.items() if s >= min_size])
    if big:
        def best_of(v):
            return sorted(big, key=lambda c: (-cos(v, centers[c]), -sizes.get(c, 0), c))[0]
        for i in range(n):
            if assign[i] < 0 or sizes.get(assign[i], 0) < min_size:
                assign[i] = best_of(vec[i])
        sizes = cluster_sizes(assign)

    out = []
    used: set[str] = set()
    final_groups: dict[int, list[int]] = {}
    for i, c in enumerate(assign):
        final_groups.setdefault(c, []).append(i)
    for c, memb in sorted(final_groups.items(), key=lambda x: -len(x[1])):
        if len(memb) < min_size:
            continue
        label = ""
        for t, _ in sorted(centers[c].items(), key=lambda x: -x[1]):
            tlab = re.sub(r"[^a-z0-9\-]+", "-", t.lower()).strip("-")
            if tlab and tlab not in used:
                label = tlab
                break
        if not label:
            label = f"t{c}"
        used.add(label)
        out.append({
            "slug": f"topic--{domain}--{label}", "kind": "topic", "domain": domain, "key": label,
            "title": f"{domain_display(settings, domain)} · 主题聚类：{label.replace('~', ' ')}",
            "papers": [docs[i] for i in memb], "max_rep": int(spec.get("max_rep_topic", 30)),
        })
    return out


# ---------------------------------------------------------------------------
# 指纹与注册
# ---------------------------------------------------------------------------

def fingerprint(papers: list[dict]) -> str:
    h = hashlib.sha1()
    for p in sorted(papers, key=lambda x: (x["domain"], x["id"])):
        h.update(f"{p['doc_id']}:{len(p['note'])}:{p['added']}:{p['title'][:40]}\n".encode())
    return h.hexdigest()


def _ckey_set_hash(keys) -> str:
    norm = sorted({str(k) for k in keys if str(k)})
    return hashlib.sha1("\n".join(norm).encode()).hexdigest()


def papers_set_fingerprint(papers: list[dict]) -> str:
    """**论文集集合指纹**（v1.53.7）：只由排序后的 ckey 集合决定。

    服务大纲兼容性：增/删论文才变化；note/title/added 等元数据变化不影响。
    旧 `fingerprint()` 含元数据，保留给版本输入/审计，不再用于判「大纲旧论文集」。
    """
    return _ckey_set_hash((p.get("ckey") or p.get("doc_id") or "") for p in papers)


def outline_set_fingerprint(outline: dict) -> str:
    """从大纲 groups 里的 keys 算集合指纹（兼容旧大纲：它们没存 set_fingerprint）。"""
    try:
        keys = {str(k) for g in (outline.get("groups") or []) for k in (g.get("keys") or [])}
    except Exception:                                            # noqa: BLE001
        keys = set()
    return _ckey_set_hash(keys) if keys else ""


def spec_hash(spec: dict) -> str:
    keys = sorted(k for k in spec if not k.startswith("_"))
    payload = "|".join(f"{k}={spec[k]}" for k in keys)
    return hashlib.sha1(payload.encode()).hexdigest()[:12]


def refresh(settings: Settings) -> dict:
    """重建并注册**全部**切片（v1.18.0，R17-⑤）。

    为什么需要：切片表 `survey_slices` 过去只在 `zjnote survey slices` / 编译时更新，
    于是"新建手动分类 → 综述页看不到 `col--` 切片"（门禁 V40 当场抓到，用户会以为功能没做完）。
    这里把"建/删分类、加/移论文"之后的重建收敛成一个入口，各写接口调用它即可。
    """
    try:
        # v1.53.9：离线 demo 库的种子分类（幂等；真实库无 `seed-collections.json` 时是
        # 一次 `Path.is_file()`，零开销）。`zjnote survey slices` / boot refresh 都能看到 col--demo。
        try:
            from labs_core import seed_collections as _seed_col
            _seed_col.import_seed_collections(settings)
        except Exception:                                  # noqa: BLE001 - 种子导入失败不阻断刷切片
            pass
        invalidate_papers_cache()
        papers = load_papers(settings)
        all_slices = build_slices(settings, papers, settings.survey)
        return register(settings, all_slices, settings.survey)
    except Exception as e:                              # noqa: BLE001
        return {"error": f"{type(e).__name__}: {str(e)[:120]}"}


def current_slice(settings: Settings, slug: str,
                  conn: sqlite3.Connection | None = None) -> dict | None:
    """读 `survey_slices` 里**这一行**（fingerprint / papers_cnt / churn_*）。

    v1.33.0（第 32 轮）：成文时用它当"当前论文集"的参照系（毫秒级，不触发 `load_papers()`）。
    """
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        r = conn.execute("SELECT slug, fingerprint, set_fingerprint, papers_cnt, base_papers,"
                         " churn_sym, churn_pct, churn_new, updated_at FROM survey_slices"
                         " WHERE slug=?", (slug,)).fetchone()
        return dict(r) if r else None
    except Exception:
        return None
    finally:
        if own:
            conn.close()


def outline_stale(settings: Settings, slug: str, outline: dict,
                  conn: sqlite3.Connection | None = None) -> dict:
    """这份大纲还能不能用来成文？（**唯一判定处**，v1.33.0 / 第 32 轮·A；v1.53.7 修订）

    返回 `{stale, reason, stale_kind, cur_papers, outline_papers, cur_set_fingerprint,
    outline_set_fingerprint, ...}`；`stale=True` 时 `reason` 是给用户看的中文原因。

    v1.53.7 修复：
      · 「旧论文集」改按 **论文集集合指纹**（ckey 集合）判定；旧 `fingerprint` 含 note 长度/
        added/标题前 40 字，元数据一变就误报「旧论文集」（用户现场：没有新增论文却提示旧论文集）。
      · 兼容旧大纲：没存 `set_fingerprint` 时从 groups.keys 现算；旧表没回填时退回旧口径。
      · 真过期（增/删论文）时，若大纲比切片表新（created_at 正常传入）则自愈并 register。
    """
    cur = current_slice(settings, slug, conn) or {}
    cur_fp = str(cur.get("fingerprint") or "")
    cur_set = str(cur.get("set_fingerprint") or "")
    out_fp = str((outline or {}).get("fingerprint") or "")
    out_set = str((outline or {}).get("set_fingerprint") or "") or outline_set_fingerprint(outline or {})
    out_slug = str((outline or {}).get("slug") or "")
    info = {"stale": False, "reason": "", "stale_kind": "",
            "cur_papers": cur.get("papers_cnt"),
            "outline_papers": (outline or {}).get("papers"),
            "cur_fingerprint": cur_fp, "outline_fingerprint": out_fp,
            "cur_set_fingerprint": cur_set, "outline_set_fingerprint": out_set}
    if out_slug and out_slug != slug:
        info.update(stale=True, stale_kind="wrong_slug",
                    reason=f"这份大纲属于「{out_slug}」，不能用于「{slug}」——请对当前切片重新生成大纲")
        return info
    # v1.53.7：切片已不存在（分类被删/重命名）→ 孤儿大纲必须明确提示，不能显示为可用。
    if not cur:
        info.update(stale=True, stale_kind="missing_slice",
                    reason="当前切片已不存在（分类可能已被删除）——请回到综述页重新选择切片并生成大纲")
        return info
    # ---- 口径 1：论文集集合指纹（v1.53.7 主口径） ----
    if cur_set and out_set:
        if out_set != cur_set:
            _op, _cp = info['outline_papers'], info['cur_papers']
            if _op and _cp and int(_op) == int(_cp):
                _why = (f"这份大纲的论文集已变化（篇数仍为 {_cp} 篇，但成员与生成时不同 —— "
                        f"常见于分类/标签调整，不是新增论文）—— 请重新生成大纲")
            else:
                _why = (f"这份大纲是旧论文集（{_op or '?'} 篇）写的，"
                        f"当前切片已是 {_cp or '?'} 篇 —— 请重新生成大纲")
            info.update(stale=True, stale_kind="paper_set", reason=_why)
            return info
        info.update(stale=False, reason="", stale_kind="")
        return info
    # ---- 口径 2（迁移前旧表 / 无 groups 异常大纲）：旧 metadata 指纹 + 自愈 ----
    if out_fp and cur_fp and out_fp != cur_fp:
        live_fp = live_set = ""
        try:
            _row_at = str(cur.get("updated_at") or "")
            _out_at = str((outline or {}).get("created_at") or "")
            _fresh_outline = bool(_row_at and _out_at and _out_at >= _row_at)
            if not _fresh_outline:
                raise RuntimeError("skip-heal")
            papers = load_papers(settings)
            tgt = next((x for x in build_slices(settings, papers, settings.survey)
                        if x["slug"] == slug), None)
            if tgt is not None:
                live_fp = fingerprint(tgt["papers"])
                live_set = papers_set_fingerprint(tgt["papers"])
                same = (live_set == out_set) if (live_set and out_set) else (live_fp == out_fp)
                if same:
                    register(settings, [tgt], settings.survey, conn=conn)
                    info.update(stale=False, reason="", cur_fingerprint=live_fp,
                                cur_set_fingerprint=live_set, healed=True,
                                cur_papers=len(tgt["papers"]))
                    return info
        except Exception:
            live_fp = ""
        if live_fp and live_fp != out_fp:
            info["outline_papers"] = info["outline_papers"] or 0
        info.update(stale=True, stale_kind="paper_set_legacy",
                    reason=(f"这份大纲是旧论文集（{info['outline_papers'] or '?'} 篇）写的，"
                            f"当前切片已是 {info['cur_papers'] or '?'} 篇 —— 请重新生成大纲"))
    return info


def churn_vs_baseline(conn: sqlite3.Connection, slug: str,
                      keys: set[str]) -> tuple[int, int, float | None, int]:
    """当前论文集 vs "当前选用版本编译时的论文集" → (基线篇数, 对称差, 变更率%)。

    v1.28.0（R27-⑦）：这是用户要的"红/黄/绿点"的唯一口径。
    旧字段 `survey_slices.stale` **不能**用于这件事：`register()` 每次都把 `fingerprint`
    覆写成"当前"，于是下一次调用必然算出 `stale=0`——它测的是"与上次登记相比变没变"，
    不是"与当前版本相比差多少"，而且自我抹除（实测 34 个切片里 27 个长期显示 stale=0）。
    """
    r = conn.execute(
        "SELECT paper_keys_json FROM survey_runs WHERE slug=? AND chosen=1"
        " AND COALESCE(mode,'')!='outline' ORDER BY seq DESC LIMIT 1", (slug,)).fetchone()
    if not r:
        return 0, 0, None, 0
    try:
        base = set(json.loads(r["paper_keys_json"] or "[]"))
    except Exception:
        base = set()
    if not base:
        return 0, 0, None, 0
    kset = set(keys)
    sym = len(base ^ kset)
    # v1.32.0：**新增未纳入** = 当前有、基线没有（用户在切片行要看的那个红数字）
    new_n = len(kset - base)
    return len(base), sym, round(100.0 * sym / max(1, len(base)), 2), new_n


def register(settings: Settings, slices: list[dict], spec: dict,
             conn: sqlite3.Connection | None = None) -> dict:
    """把切片写入 survey_slices；标记 stale（指纹变化 = 需要重编）。"""
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        sh = spec_hash(spec)
        added = changed = 0
        for s in slices:
            fp = fingerprint(s["papers"])
            sfp = papers_set_fingerprint(s["papers"])
            row = conn.execute("SELECT fingerprint, set_fingerprint, spec_hash FROM survey_slices"
                               " WHERE slug=?", (s["slug"],)).fetchone()
            stale = 1
            if row and row["spec_hash"] == sh and (
                    (row["set_fingerprint"] and row["set_fingerprint"] == sfp)
                    or (not row["set_fingerprint"] and row["fingerprint"] == fp)):
                stale = 0
            if row is None:
                added += 1
            elif stale:
                changed += 1
            # v1.28.0（R27-⑦）：**趁这里还在算切片，把红黄绿点一起算好存库**。
            # `load_papers()` 实测 67 s，界面绝不能再现算；而"论文集合变化"正是本函数被调用的时机。
            base_n, sym, pct, new_n = churn_vs_baseline(conn, s["slug"],
                                                        {p["ckey"] for p in s["papers"]})
            conn.execute(
                "INSERT OR REPLACE INTO survey_slices(slug, kind, domain, key, title, spec_hash,"
                " fingerprint, set_fingerprint, papers_cnt, stale, updated_at, base_papers,"
                " churn_sym, churn_pct, churn_at, churn_new)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (s["slug"], s["kind"], s["domain"], s["key"], s["title"], sh, fp, sfp,
                 len(s["papers"]), stale, store.now(), base_n, sym, pct, store.now(), new_n))
        conn.commit()
        # v1.22.0（R21-③）：切片列表有 20 s 记忆（见 runs.list_slugs），**写切片必须立刻失效**，
        # 否则"新建分类 → 加入论文 → 综述页"会看不到新切片（门禁 V40c 就是这么红的）。
        try:
            from labs_core import memo
            memo.invalidate("survey:slugs")
        except Exception:
            pass
        return {"slices": len(slices), "added": added, "stale": changed}
    finally:
        if own:
            conn.close()


def stale_slugs(settings: Settings, conn: sqlite3.Connection | None = None) -> list[str]:
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        return [r[0] for r in conn.execute(
            "SELECT slug FROM survey_slices WHERE stale=1 ORDER BY papers_cnt DESC").fetchall()]
    finally:
        if own:
            conn.close()
