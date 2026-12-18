"""labs-survey 契约测试：**独立安装**后必须成立的行为契约。

判据（每一条都是可判定的）：
  1. 独立性：主仓 `zjnote` 不可导入（证明本仓不靠主仓活着，也没偷偷 import 它）；
  2. 切片：合成语料 → `col--` / `dom--` 切片的**入选 doc 集合**正确，
     `fingerprint` / `spec_hash` 同输入同值、改输入就变；
  3. 合并/去重：两段产物合并后重复的引用只保留一份，编号按**首次出现序**（稳定排序规则）；
  4. 版本对比：`compare.diff` 的 新增 / 删除 / 改动 三态各命中，完全相同的节不进 diff；
  5. 大纲持久化：写入后能读回，落盘位置必须在 tmp 库根内（不写用户目录）；
  6. 分类：黄金 topic slug + 置信度逐字断言，且重跑不回头改派存量（幂等）；
  7. 骨架编译：**零 LLM** 也能出稿（`use_llm=False`），引言/参考文献逐字黄金值 + 白名单硬门；
  8. 大纲兜底分组：确定性（不编造子主题），并带 dup-key 校验。

黄金值来源：在 labs-survey 独立安装（labs-core / labs-llm / labs-taxonomy + 本仓 editable）上
实跑取得，签入本文件作为回归门。全仓不联网、不调 LLM、不读写用户真实知识库
（一切路径都在 pytest 的 `tmp_path` 下）。
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

import pytest

from fixtures import make_settings, insert_doc

# ---------------------------------------------------------------------------
# 合成语料（确定性：标题/年份/标签/笔记全写死）
# ---------------------------------------------------------------------------

# 四篇论文的笔记正文。`load_papers()` 从 note.md 抽 TL;DR / 核心贡献 / 存疑与局限，
# 长度进 fingerprint，因此这条常量必须逐字稳定。
NOTE = ("## TL;DR\n\n"
        "本工作把分页思想用于 KV 缓存管理，显著降低显存碎片并提升长上下文吞吐。"
        "调度策略与批次重组协同设计，实测吞吐提升约 2.1 倍，显存占用下降约 30%。\n\n"
        "## 核心贡献\n\n- 提出分页式 KV 缓存\n\n## 存疑与局限\n\n- 未讨论多机扩展\n")

CORPUS = [
    ("Paged Attention for LLM Serving", 2022, ["kv-cache"]),
    ("Chunked Prefill Scheduling", 2023, ["kv-cache", "scheduling"]),
    ("Continuous Batching Revisited", 2024, ["scheduling"]),
    ("Multi-node KV Cache Offload", 2025, ["offload"]),
]

COLLECTION = "KV Cache Serving"
COL_SLUG = "kv-cache-serving"
SLICE_SLUG = f"col--{COL_SLUG}"


def _add_doc(settings, conn, i: int) -> str:
    """造第 i 篇论文：meta.json（真源）+ documents 行 + note.md。"""
    title, year, tags = CORPUS[i]
    meta = {"title": title, "authors": ["Wei Zhang"], "year": str(year), "venue": "ACM SoCC",
            "doi": "", "arxiv": f"2401.0000{i}", "bibkey": f"zhang{year}key{i}",
            "type": "paper", "pub_type": "conference", "status": "read",
            "added": f"2026-01-0{i + 1}", "tags": tags}
    doc_id = f"ml.serving/variant-{i}"
    insert_doc(conn, settings, doc_id=doc_id, meta=meta)
    pdir = pathlib.Path(settings.library_root) / "papers" / "ml.serving" / f"variant-{i}"
    (pdir / "note.md").write_text(NOTE, encoding="utf-8")
    return doc_id


def _library(tmp_path, n: int = 4):
    """建一个 tmp 库 + n 篇合成论文 + 一个手动分类，返回 (settings, conn, papers, slices)。"""
    from labs_survey import collect, slices as slices_mod

    s, conn = make_settings(tmp_path)
    for i in range(n):
        _add_doc(s, conn, i)
    papers = slices_mod.load_papers(s)
    collect.create(s, COLLECTION, doc_ids=[p["doc_id"] for p in papers])
    all_sl = slices_mod.build_slices(s, papers, s.survey)
    col = [x for x in all_sl if x["slug"] == SLICE_SLUG]
    assert col, f"手动分类没产出切片：{[x['slug'] for x in all_sl]}"
    return s, conn, papers, all_sl


# ---------------------------------------------------------------------------
# 1. 独立性
# ---------------------------------------------------------------------------

def test_main_repo_not_importable():
    """本仓必须能脱离主仓工作：`zjnote` 既不在解释器里、也不许被 import 进来。"""
    assert importlib.util.find_spec("zjnote") is None, \
        "测试环境里存在主仓 zjnote，独立性验证无效"

    # 把本仓的关键模块全 import 一遍，然后确认没有任何 zjnote 模块被顺带拉进来。
    import labs_survey  # noqa: F401
    import labs_survey.classify  # noqa: F401
    import labs_survey.collect  # noqa: F401
    import labs_survey.compare  # noqa: F401
    import labs_survey.compile  # noqa: F401
    import labs_survey.merge  # noqa: F401
    import labs_survey.outline  # noqa: F401
    import labs_survey.outline_store  # noqa: F401
    import labs_survey.runs  # noqa: F401
    import labs_survey.slices  # noqa: F401
    import labs_survey.triggers  # noqa: F401

    leaked = sorted(m for m in sys.modules if m == "zjnote" or m.startswith("zjnote."))
    assert leaked == [], f"本仓偷偷依赖了主仓：{leaked}"
    assert labs_survey.__version__.count(".") == 2


# ---------------------------------------------------------------------------
# 2. 切片：入选集合 + 指纹稳定性
# ---------------------------------------------------------------------------

def test_slices_doc_set_and_fingerprint(tmp_path):
    """切片由数据驱动：入选 doc 集合 = 分类成员；指纹同输入同值、改输入就变。"""
    from labs_survey import slices as slices_mod

    s, _conn, papers, all_sl = _library(tmp_path, n=3)
    sl = next(x for x in all_sl if x["slug"] == SLICE_SLUG)

    # 入选 doc 集合逐字相等（顺序也稳定：按分类成员加入序）
    assert [p["doc_id"] for p in sl["papers"]] == [
        "ml.serving/variant-0", "ml.serving/variant-1", "ml.serving/variant-2"]
    # 标题与 kind 也是契约的一部分（页面/版本列表直接展示）
    assert sl["kind"] == "col" and sl["key"] == COL_SLUG
    assert sl["title"] == "KV Cache Serving · 我的分类综述"

    # 默认只产 tax/col（旧 dom/sub/theme 需显式 with_legacy=True）
    assert [x["slug"] for x in all_sl] == [SLICE_SLUG]
    legacy = slices_mod.build_slices(s, papers, s.survey, with_legacy=True)
    assert [x["slug"] for x in legacy] == ["dom--ml.serving", SLICE_SLUG]

    # 黄金值：3 篇合成语料的论文集指纹（doc_id + note 长度 + added + title[:40] 的 sha1）
    fp3 = slices_mod.fingerprint(sl["papers"])
    assert fp3 == "8f2078e8108b3fd4f16eafcdc70823ddd8d156bc"   # 这条断言在证明"指纹可复现"
    # 重新从磁盘 load 一遍再算，必须同值（不是靠内存里的旧对象）
    again = slices_mod.build_slices(s, slices_mod.load_papers(s), s.survey)
    assert slices_mod.fingerprint(next(x for x in again
                                       if x["slug"] == SLICE_SLUG)["papers"]) == fp3

    # spec_hash 只看非私有键，且**与键顺序无关**（同一份 spec 两种写法同值）
    assert slices_mod.spec_hash({"a": 1, "b": 2}) == slices_mod.spec_hash({"b": 2, "a": 1})
    assert slices_mod.spec_hash({"a": 1, "b": 2}) == "8fad7540126b"        # 黄金值
    assert slices_mod.spec_hash({"a": 1, "b": 3}) != "8fad7540126b"        # 改输入就变
    # 私有键（_ 前缀）不参与指纹 → 同一 slice 的 spec_hash 不受临时字段影响
    assert slices_mod.spec_hash({"_cache": 1, "a": 1, "b": 2}) == "8fad7540126b"
    assert slices_mod.spec_hash(s.survey) == "abd922af1c09"                # settings.survey 黄金值

    # 登记：首次登记一律标 stale（新切片还得先编译一次），再登记同值则不 stale（幂等）
    assert slices_mod.register(s, legacy, s.survey) == {"slices": 2, "added": 2, "stale": 0}
    assert slices_mod.stale_slugs(s) == ["dom--ml.serving", SLICE_SLUG]
    assert slices_mod.register(s, legacy, s.survey) == {"slices": 2, "added": 0, "stale": 0}
    assert slices_mod.stale_slugs(s) == []
    row = slices_mod.current_slice(s, SLICE_SLUG)
    assert row["papers_cnt"] == 3 and row["fingerprint"] == fp3

    # 加一篇论文（改输入）→ 指纹必须变，且已登记的切片被标 stale
    doc_id = _add_doc(s, _conn, 3)
    from labs_survey import collect
    collect.add_docs(s, COL_SLUG, [doc_id])
    slices_mod.invalidate_papers_cache()
    papers4 = slices_mod.load_papers(s)
    sl4 = next(x for x in slices_mod.build_slices(s, papers4, s.survey)
               if x["slug"] == SLICE_SLUG)
    assert len(sl4["papers"]) == 4 and doc_id in {p["doc_id"] for p in sl4["papers"]}
    assert slices_mod.fingerprint(sl4["papers"]) != fp3, "论文集变了，指纹必须随之改变"
    assert slices_mod.register(s, [sl4], s.survey) == {"slices": 1, "added": 0, "stale": 1}
    row = slices_mod.current_slice(s, SLICE_SLUG)
    assert row["papers_cnt"] == 4 and row["fingerprint"] != fp3


# ---------------------------------------------------------------------------
# 3. 合并 / 去重 + 稳定排序
# ---------------------------------------------------------------------------

def test_merge_dedup_and_stable_order(tmp_path):
    """两段产物合并后，重复引用只保留一份；编号按正文**首次出现序**（稳定排序规则）。"""
    from labs_survey import compile as compile_mod, merge, runs

    s, _conn, _papers, all_sl = _library(tmp_path, n=4)
    sl4 = next(x for x in all_sl if x["slug"] == SLICE_SLUG)
    # A = 4 篇产物；B = 前 3 篇产物。B 引用的 key 全部也在 A 里 → 合并后必然重复
    a = compile_mod.compile_slice(s, sl4, llm=None, use_llm=False)
    sl3 = dict(sl4)
    sl3["papers"] = sl4["papers"][:3]
    b = compile_mod.compile_slice(s, sl3, llm=None, use_llm=False)
    assert a.sections["refs"] != b.sections["refs"], "两段产物本应不同"

    merged = a.markdown + "\n\n" + b.markdown          # 两段文本合并（重复小节：参考文献）
    nc = runs.number_citations(s, merged)
    keys = [r["key"] for r in nc["refs"]]

    # 去重：4 个 key 只保留一份（不是 8 条），编号连续 1..4
    assert len(keys) == len(set(keys)) == 4
    assert [r["n"] for r in nc["refs"]] == [1, 2, 3, 4]
    assert nc["citations"] == 4
    # 稳定排序规则：按"正文首次出现序"——发展脉络先按年份倒序，故 2025→2022
    assert keys == ["zhang2025key3", "zhang2024key2", "zhang2023key1", "zhang2022key0"]
    # 合并不改变正文里重复出现的同一 key：两处都指向同一个编号 [[1]]
    assert nc["markdown"].count("[[1]]") == merged.count("[[@zhang2025key3]]")

    # 组稿（merge 的唯一文本出口）：重复小节只出现一次，标题顺序恒为固定模板序
    sections = {"intro": "引", "groups": "组", "timeline": "脉", "reps": "代",
                "outlook": "望", "refs": "参"}
    md = merge._assemble_markdown("标题T", sections, 4, 4)
    headings = [ln for ln in md.splitlines() if ln.startswith("#")]
    assert headings == ["# 标题T", "## 一、引言", "## 二、子主题（按大纲）",
                        "## 三、发展脉络（按年份）", "## 四、代表研究",
                        "## 五、小结与研究展望", "## 参考文献"]
    assert md.count("## 二、子主题（按大纲）") == 1     # 重复的小节不会被拼两遍
    assert md.count("## 参考文献") == 1
    # 没有 groups 时编号整体前移一位（两套模板必须与 compile_slice 逐字一致）
    md_flat = merge._assemble_markdown("标题T", {k: v for k, v in sections.items()
                                                 if k != "groups"}, 4, 4)
    flat = [ln for ln in md_flat.splitlines() if ln.startswith("## ")]
    assert flat == ["## 一、引言", "## 二、发展脉络（按年份）", "## 三、代表研究",
                    "## 四、小结与研究展望", "## 参考文献"]
    assert "子主题" not in md_flat


# ---------------------------------------------------------------------------
# 4. 版本对比：新增 / 删除 / 改动
# ---------------------------------------------------------------------------

def test_compare_diff_hits_all_three_states(tmp_path):
    """两份合成产物 compare：改动/删除/新增三态各命中，未变的节不进 diff。"""
    from labs_survey import compare as compare_mod

    # 改动（甲→甲改）、删除（三、小结只在 a）、新增（四、附录只在 b）、不变（二、主体）
    a_md = "## 一、引言\n\n甲。\n\n## 二、主体\n\n乙。\n\n## 三、小结\n\n丙。\n"
    b_md = "## 一、引言\n\n甲改。\n\n## 二、主体\n\n乙。\n\n## 四、附录\n\n新增内容。\n"
    d = compare_mod.diff(a_md, b_md)
    by = {x["section"]: x for x in d}

    # 顺序稳定：先按 a 的小节顺序，再补 b 独有的
    assert [x["section"] for x in d] == ["一、引言", "三、小结", "四、附录"]
    # 改动：一进一出
    assert (by["一、引言"]["added"], by["一、引言"]["removed"]) == (1, 1)
    assert "甲改。" in " ".join(by["一、引言"]["diff"])
    # 删除：只有出
    assert (by["三、小结"]["added"], by["三、小结"]["removed"]) == (0, 1)
    # 新增：只有进
    assert (by["四、附录"]["added"], by["四、附录"]["removed"]) == (1, 0)
    # 完全相同的节不出现（否则"对比"会把噪声当变更）
    assert "二、主体" not in by
    # 同一份文本自比 → 零差异（幂等）
    assert compare_mod.diff(a_md, a_md) == []

    # 真实产物也走同一条路径：4 篇 vs 3 篇编译稿必须报出差异
    s, _conn, _papers, all_sl = _library(tmp_path, n=4)
    from labs_survey import compile as compile_mod
    sl4 = next(x for x in all_sl if x["slug"] == SLICE_SLUG)
    a4 = compile_mod.compile_slice(s, sl4, llm=None, use_llm=False)
    sl3 = dict(sl4)
    sl3["papers"] = sl4["papers"][:3]
    b3 = compile_mod.compile_slice(s, sl3, llm=None, use_llm=False)
    real = compare_mod.diff(a4.markdown, b3.markdown)
    assert [x["section"] for x in real] == ["二、发展脉络（按年份）", "三、代表研究",
                                            "四、小结与研究展望", "参考文献"]
    assert all(x["removed"] >= 1 for x in real)      # 少一篇 ⇒ 每节都只有删/或删多于增
    # 指标是可复算的：同输入两次数值逐字相同
    m1 = compare_mod.metrics(a4.markdown, a4.allowed, sl4["papers"])
    m2 = compare_mod.metrics(a4.markdown, a4.allowed, sl4["papers"])
    assert m1 == m2
    assert (m1["refs"], m1["rep_count"], m1["out_of_whitelist"]) == (4, 4, 0)


# ---------------------------------------------------------------------------
# 5. 大纲持久化（落盘必须在 tmp 库根内）
# ---------------------------------------------------------------------------

def test_outline_persistence_roundtrip(tmp_path):
    """大纲写入后能读回；快照落盘在 tmp 库根内，绝不写用户目录。"""
    from labs_survey import outline_store

    s, _conn, _papers, _sl = _library(tmp_path, n=3)
    root = pathlib.Path(s.library_root)
    outline = {"narrative": "主线", "source": "user",
               "groups": [{"title": "G1", "problem": "P", "keys": ["zhang2022key0"],
                           "leads": ["zhang2022key0"]}]}

    saved = outline_store.save(s, slug=SLICE_SLUG, title="T", outline=outline, valid=True,
                               problems=[], papers=3, fingerprint="fp-golden",
                               source="user")
    assert saved["ok"] is True and saved["source"] == "user"

    got = outline_store.get(s, SLICE_SLUG)
    assert got is not None
    assert got["outline"] == outline                        # 结构逐字往返
    assert (got["slug"], got["valid"], got["papers"]) == (SLICE_SLUG, True, 3)
    assert got["fingerprint"] == "fp-golden" and got["source"] == "user"

    # 落盘位置：库根内、且目录就是 settings.surveys_dir/outlines/<slug>/
    snap = pathlib.Path(got["path"])
    assert snap.is_file()
    assert snap == pathlib.Path(saved["path"])
    assert root in snap.parents, f"大纲快照写到了库根外：{snap}"
    assert outline_store.outlines_dir(s).is_relative_to(root)
    assert snap.parent == outline_store.outlines_dir(s) / SLICE_SLUG
    payload = json.loads(snap.read_text(encoding="utf-8"))
    assert payload["outline"] == outline and payload["slug"] == SLICE_SLUG

    # 覆盖写：同切片再存一次 → 表里仍是"当前一份"（不新增版本行）
    outline2 = {**outline, "narrative": "主线 v2"}
    outline_store.save(s, slug=SLICE_SLUG, title="T2", outline=outline2, valid=True,
                       problems=[], papers=3, source="llm")
    got2 = outline_store.get(s, SLICE_SLUG)
    assert got2["outline"] == outline2 and got2["title"] == "T2"

    # 空库没有 legacy run 行 → 旧库兼容路径必须老实返回 None（不是伪造一份）
    assert outline_store.legacy_current(s, "col--not-exist") is None


def test_outline_validation_flags_dup_key(tmp_path):
    """同一篇论文出现在两个子主题 = 重复计数，必须被硬校验拦下（结构可定位到组）。"""
    from labs_survey import outline as outline_mod

    bad = {"groups": [{"title": "G1", "keys": ["k1"], "leads": []},
                      {"title": "G2", "keys": ["k1", "zzz"], "leads": ["nope"]}]}
    ok, problems = outline_mod.validate_outline(bad, {"k1"})
    assert ok is False
    assert problems == ["论文 k1 同时出现在「G1」与「G2」",
                       "子主题「G2」引用了清单外的 key：zzz",
                       "子主题「G2」的代表论文 nope 不在本组清单内"]
    _ok, detailed = outline_mod.validate_outline_detailed(bad, {"k1"})
    assert [(p["group"], p["kind"]) for p in detailed] == [
        (1, "dup_key"), (1, "unknown_key"), (1, "lead_outside")]
    # 没有子主题 → 直接判红（不许"空大纲通过"）
    assert outline_mod.validate_outline({"groups": []}, set()) == (False, ["大纲没有任何子主题"])


# ---------------------------------------------------------------------------
# 6. 分类：黄金 topic slug + 置信度（零 LLM，纯关键词打分）
# ---------------------------------------------------------------------------

_TAX_DOCS = [
    ("ml.serving/paged",
     "PagedAttention: Efficient Memory Management for Large Language Model Serving"),
    ("optics.cpo/cpo-800g", "Co-Packaged Optics for 800G Datacenter Interconnect"),
    ("ml.moe/moe-infer", "Mixture-of-Experts Inference with Expert Parallelism on GPUs"),
]


def _tax_library(tmp_path):
    """三条不同门类的合成文献（含第 1 页正文，分类会读它 → 模拟真实入库）。"""
    s, conn = make_settings(tmp_path)
    for i, (doc_id, title) in enumerate(_TAX_DOCS):
        meta = {"title": title, "authors": ["Wei Zhang"], "year": "2024", "venue": "ACM SoCC",
                "doi": "", "arxiv": f"2401.0001{i}", "bibkey": f"zhang2024tax{i}",
                "type": "paper", "pub_type": "conference", "status": "read",
                "added": "2026-02-01", "tags": ["x"]}
        insert_doc(conn, s, doc_id=doc_id, meta=meta)
        pdir = pathlib.Path(s.library_root) / "papers" / doc_id
        (pdir / "note.md").write_text("## TL;DR\n\n关于该主题的摘要。\n", encoding="utf-8")
        conn.execute(
            "INSERT OR REPLACE INTO page_layout(doc_id, page, lines_json) VALUES(?,?,?)",
            (doc_id, 1, json.dumps([{"t": "Abstract: " + title + ". We study memory management "
                                          "and scheduling for transformer serving on GPUs."}])))
    conn.commit()
    return s, conn


def test_classify_golden_topic_and_confidence(tmp_path):
    """给定标题/首段正文，分类结果与置信度必须稳定（纯打分，无模型、无随机）。"""
    from labs_survey import classify

    s, _conn = _tax_library(tmp_path)
    stats = classify.classify_all(s, write_meta=False)
    assert (stats["total"], stats["updated"], stats["with_topic"]) == (3, 3, 3)
    assert (stats["unclassified"], stats["coverage"]) == (0, 1.0)
    # 黄金值：三个方向各命中 1 篇（逐字）
    assert stats["by_topic"] == {"ml.training": 1, "ml.serving": 1, "optics.cpo": 1}

    tax = classify.load_tax(s)
    # 黄金值：topic slug / 学科 / 领域 / 置信度 / 状态 —— 逐字断言
    assert {k: (v["topic"], v["discipline"], v["field"], v["status"])
            for k, v in tax.items()} == {
        "ml.serving/paged": ("ml.serving", "computer_science", "machine_learning", "classified"),
        "optics.cpo/cpo-800g": ("optics.cpo", "electronics", "photonics", "classified"),
        "ml.moe/moe-infer": ("ml.training", "computer_science", "machine_learning", "classified"),
    }
    assert tax["ml.serving/paged"]["confidence"] == pytest.approx(0.718, abs=1e-9)
    assert tax["optics.cpo/cpo-800g"]["confidence"] == pytest.approx(0.706, abs=1e-9)
    assert tax["ml.moe/moe-infer"]["confidence"] == pytest.approx(0.614, abs=1e-9)
    assert tax["ml.serving/paged"]["topics"] == ["ml.serving"]

    # 幂等：同一输入重跑不回头改派存量（否则"分类"会天天漂移）
    stats2 = classify.classify_all(s, write_meta=False)
    assert (stats2["updated"], stats2["skipped_assigned"]) == (0, 3)

    # 手动指定不被自动分类覆盖（手改优先是产品承诺）
    res = classify.set_manual(s, "ml.serving/paged", topic="ml.serving")
    assert res["ok"] is True and res["topic"] == "ml.serving"
    assert classify.load_tax(s)["ml.serving/paged"]["source"] == "manual"
    stats3 = classify.classify_all(s, write_meta=False)
    assert stats3["skipped_manual"] == 1 and stats3["updated"] == 0


# ---------------------------------------------------------------------------
# 7. 骨架编译（零 LLM）：逐字黄金值 + 白名单硬门
# ---------------------------------------------------------------------------

def test_compile_skeleton_matches_golden(tmp_path):
    """`use_llm=False` 也能出完整稿：结构、引言、参考文献全部逐字可复现。"""
    from labs_survey import compile as compile_mod

    s, _conn, _papers, all_sl = _library(tmp_path, n=4)
    sl4 = next(x for x in all_sl if x["slug"] == SLICE_SLUG)
    res = compile_mod.compile_slice(s, sl4, llm=None, use_llm=False)

    # 没有 LLM 时如实标记降级（不能把骨架稿冒充模型稿）
    assert res.info == {"papers_total": 4, "rep_count": 4, "llm_intro": False,
                        "llm_outlook": False, "mode": "full", "ref_count": 4,
                        "llm_groups_ok": 0, "llm_sections_ok": 0, "llm_degraded": False}
    assert res.allowed == ["zhang2022key0", "zhang2023key1", "zhang2024key2", "zhang2025key3"]
    assert res.problems == []

    # 逐字黄金值①：兜底引言（刻意不带"共 N 篇/领域："这类元数据句，否则自己触硬门槛）
    assert res.sections["intro"] == (
        "下面按时间顺序梳理 **KV Cache Serving · 我的分类综述** 这条线上的工作，"
        "再逐篇列出较有代表性的方法与结论；正文引用都来自本库，点引用徽标可看要点并跳回原文。"
        "（本段为程序骨架，未使用模型串联——模型不可用时不会替你编造综述。）")

    # 逐字黄金值②：参考文献表按"正文首次出现序"，且每条是 GB/T 7714 串
    assert res.sections["refs"].splitlines() == [
        "- [[@zhang2025key3]] Zhang W. Multi-node KV Cache Offload[J]. ACM SoCC, 2025.",
        "- [[@zhang2024key2]] Zhang W. Continuous Batching Revisited[J]. ACM SoCC, 2024.",
        "- [[@zhang2023key1]] Zhang W. Chunked Prefill Scheduling[J]. ACM SoCC, 2023.",
        "- [[@zhang2022key0]] Zhang W. Paged Attention for LLM Serving[J]. ACM SoCC, 2022.",
    ]
    # 章节结构与标题编号（有 groups 与无 groups 两套模板，此处是"无 groups"那套）
    assert [ln for ln in res.markdown.splitlines() if ln.startswith("## ")] == [
        "## 一、引言", "## 二、发展脉络（按年份）", "## 三、代表研究",
        "## 四、小结与研究展望", "## 参考文献"]
    assert res.info["llm_degraded"] is False          # 显式 use_llm=False 不算"降级"

    # 白名单硬门：正文里的引用键必须全在切片内（切片外引用会进 problems）
    vr = compile_mod.validate_refs(res.markdown, set(res.allowed))
    assert (vr["ok"], vr["out_of_whitelist"], vr["unique"]) == (True, [], 4)

    # 逐字黄金值③：库外引用 → 整句删除并记 problems（不是静默丢弃）
    problems: list[dict] = []
    cleaned = compile_mod.sanitize_llm(
        "第一句 [[@zhang2022key0]] 有效。第二句 [[@ghost]] 越界。",
        {"zhang2022key0"}, "t", problems)
    assert cleaned == "第一句 [[@zhang2022key0]] 有效。"
    assert [{k: v for k, v in p.items() if k != "at"} for p in problems] == [
        {"where": "t", "bad_keys": ["ghost"],
         "dropped_sentences": ["第二句 [[@ghost]] 越界。"]}]

    # 逐字黄金值④：arxiv 号当引用键 → 归一化回 ckey（否则正文全是死链）
    assert compile_mod.normalize_cites(
        "见 [[@2401.00000]] 与 [[@zhang2023key1]]", _papers) == \
        "见 [[@zhang2022key0]] 与 [[@zhang2023key1]]"


# ---------------------------------------------------------------------------
# 8. 大纲兜底分组（无 LLM 时的确定性行为）
# ---------------------------------------------------------------------------

def test_outline_fallback_is_deterministic(tmp_path):
    """模型不可用时只做"按年份分组"：不编造子主题名，分组结果逐字稳定。"""
    from labs_survey import outline as outline_mod

    _s, _conn, _papers, all_sl = _library(tmp_path, n=4)
    sl4 = next(x for x in all_sl if x["slug"] == SLICE_SLUG)
    out = outline_mod._fallback_outline(sl4["papers"], {"name": "KV Cache Serving"})
    assert out["source"] == "fallback" and out["narrative"] == ""
    assert [(g["title"], g["keys"]) for g in out["groups"]] == [
        ("早期工作（≤2023）", ["zhang2022key0", "zhang2023key1"]),
        ("中期推进（2023–2024）", ["zhang2024key2"]),
        ("近期进展（>2024）", ["zhang2025key3"]),
    ]
    # leads 取本组年份最早的一篇（不是随机/最近）
    assert [g["leads"] for g in out["groups"]] == [
        ["zhang2022key0"], ["zhang2024key2"], ["zhang2025key3"]]
    # 兜底大纲必须能通过自身硬校验（自洽），且渲染出可读 markdown
    assert outline_mod.validate_outline(out, {p["ckey"] for p in sl4["papers"]}) == (True, [])
    md = outline_mod.render_markdown({**out, "name": "KV Cache Serving"})
    assert md.startswith("# 写作大纲 · KV Cache Serving\n")
    assert "### 1. 早期工作（≤2023）（2 篇）" in md
    assert md.endswith("\n")

    # 两份相同输入 → 逐字相同（确定性，无随机/时间依赖）
    out2 = outline_mod._fallback_outline(sl4["papers"], {"name": "KV Cache Serving"})
    assert json.dumps(out2, ensure_ascii=False, sort_keys=True) == \
        json.dumps(out, ensure_ascii=False, sort_keys=True)
    # build_outline 在"无 llm"时不落盘原始输出、也不编造 narrative
    built = outline_mod.build_outline(_s, sl4, llm=None, use_llm=False)
    assert built["source"] == "fallback" and built["slug"] == SLICE_SLUG
    assert built["papers"] == 4 and built["fingerprint"]


# ---------------------------------------------------------------------------
# 9. 归档 / legacy 基线 / 建议引擎（都不许碰用户目录、不联网）
# ---------------------------------------------------------------------------

_LEGACY_MD = ("---\nslug: dom--ml.serving\n---\n\n"
              "## 一、引言\n\n历史正文 [[@zhang2022key0]]。\n")


def test_legacy_archive_triggers_stay_in_library_root(tmp_path):
    """旧正文基线冻结、旧切片归档、建议引擎：全部在库根内工作，且结果可复算。"""
    from labs_survey import archive, legacy, slices as slices_mod, triggers

    s, _conn, papers, _sl = _library(tmp_path, n=3)
    root = pathlib.Path(s.library_root)
    # 先登记（带 legacy），否则"旧正文 → 版本行"没有切片可挂
    all_sl = slices_mod.build_slices(s, papers, s.survey, with_legacy=True)
    assert slices_mod.register(s, all_sl, s.survey) == {"slices": 2, "added": 2, "stale": 0}

    # ---- legacy：把 notes/surveys/*.md 原样冻进 _baseline/<date>/（逐文件 sha256）----
    surveys = pathlib.Path(s.surveys_dir)
    surveys.mkdir(parents=True, exist_ok=True)
    (surveys / "dom--ml.serving.md").write_text(_LEGACY_MD, encoding="utf-8")
    snap = legacy.snapshot(s, date="2026-01-01")
    assert (snap["files"], snap["registered"], snap["skipped_no_slice"]) == (1, 1, [])
    assert pathlib.Path(snap["dir"]) == surveys / "_baseline" / "2026-01-01"
    assert root in pathlib.Path(snap["dir"]).parents, f"基线写到了库根外：{snap['dir']}"
    # 逐字复制：黄金 sha256（同一份正文 + MANIFEST 三件套都在库根内）
    manifest = json.loads((pathlib.Path(snap["dir"]) / "manifest.json").read_text(encoding="utf-8"))
    assert [(f["file"], f["sha256"], f["bytes"]) for f in manifest["files"]] == [
        ("dom--ml.serving.md",
         "b8af8be20337ed3231449730bd32be6553f354003a83a86a14b0a2cffc3bc6bc", 83)]
    assert (pathlib.Path(snap["dir"]) / "MANIFEST.sha256").is_file()
    assert legacy.report(s, date="2026-01-01")["exists"] is True
    assert legacy.report(s, date="2020-01-01") == {"date": "2020-01-01", "exists": False}
    # frontmatter 必须被剥掉（否则正文里会带上 slug/日期两行）
    assert legacy.re_strip_frontmatter(_LEGACY_MD) == "## 一、引言\n\n历史正文 [[@zhang2022key0]]。\n"

    # ---- triggers：建议引擎读表算建议，不联网、不写库外文件 ----
    assert triggers.list_advice(s) == []
    advice = triggers.analyze(s)
    by_kind = {a["slug"]: a["trigger_kind"] for a in advice}
    assert by_kind == {"dom--ml.serving": "stale", "col--kv-cache-serving": "new_papers"}
    assert len(triggers.list_advice(s)) == 2                     # 落库（表内，不是文件）
    assert triggers.dismiss(s, "no-such-id") is False
    assert triggers.dismiss(s, advice[0]["advice_id"]) is True
    assert len(triggers.list_advice(s)) == 1
    assert triggers.one_liner({"slug": "s", "detail": {"title": "T", "reason": "r"}}) == \
        "建议重新梳理《T》：r"

    # ---- archive：旧切片搬进归档表，正文清单导出到库根内 ----
    moved = archive.archive_legacy(s, apply=True)
    assert (moved["ok"], moved["moved"], moved["remaining"]) == (True, 1, {"col": 1})
    assert [i["slug"] for i in moved["items"]] == ["dom--ml.serving"]
    # 归档表还在 → 清单一列（表头逐字）
    exported = archive.export_manifest(s, tag="vX")
    tsv = pathlib.Path(exported["path"])
    assert tsv.is_file() and root in tsv.parents
    lines = tsv.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "# slug\tkind\tpapers\truns\tfile_sha256\tfile"
    assert lines[1].split("\t")[:3] == ["dom--ml.serving", "dom", "3"]
    # 幂等：再归档一次没有可搬的了
    assert archive.archive_legacy(s, apply=True)["moved"] == 0
