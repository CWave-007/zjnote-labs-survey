# labs-survey

> 文献调研流水线：把库内语料切成主题切片 → 生成并校验大纲 → 分节并行编译 → 合并去重 →
> 多版本管理、候选对比与增量提案。核心承诺是「引用只来自本切片白名单，库外引用整句删除并留痕」。
> 版本 `1.54.0` · 包名 `labs_survey` · 13 个模块（约 5,541 行）· 依赖 `labs-core`、`labs-llm`、`labs-taxonomy` · 许可 MIT
> 子仓：<https://github.com/CWave-007/zjnote-labs-survey> ｜ 主仓：<https://github.com/CWave-007/zjnote>

## 1. 定位与在 zjnote 中的位置

本仓负责综述的「切片 → 大纲 → 成文 → 版本 → 增量修改」：`slices` 从库内数据构建 `tax--`/`col--`
切片并追踪 churn；`outline`/`outline_store` 生成、校验并持久化大纲；`compile` 产出带引用正文；
`runs`/`merge`/`compare` 管理版本、提案与对比；`classify`/`collect` 提供分类与手动分类；
`triggers`/`archive`/`legacy` 负责重构建议、旧切片归档与旧正文基线。

- **依赖**：`labs-core`（库根/SQLite/文件/引用格式化）、`labs-llm`（大纲/成文/提案调用）、
  `labs-taxonomy`（学科分类与 `tax--` 切片）；无第三方运行时依赖。
- **被依赖**：`labs-ingest`（分类与入库后切片刷新）；主仓综述页与任务编排调用本仓。
- **主仓同源模块**：`zjnote/survey/`、`zjnote/ingest/classify.py`、`zjnote/collect.py`。
- **独立安装后能做**：对 zjnote 库根建切片、生成/校验大纲、零模型或接模型成文、管理版本与候选、
  做章节级增量提案与应用。无模型时仍能产出确定性骨架与按年份兜底大纲（会明确标记降级）。

## 2. 开源参考与依据

### 2.1 设计依据：两段式大纲 + 骨架底 + 白名单硬门

设计契约记录在 `docs/user/survey.md` 与 `docs/user/architecture.html`：

- **两段式**（`outline.py` 注释）：一步成文时结构跑偏只能整篇重生成；先出大纲，人能改名、剔除、
  确认，再成文。提示词只负责「约束」（只能用清单内论文、每篇只归一组、key 逐字不改），
  LLM 负责组织与命名。
- **骨架 A**（`compile.py` 注释）：发展脉络、代表研究、参考文献由库内 `note.md` 与元数据确定性汇编；
  只有引言/子主题/小结由 LLM 串联。模型不可用、超预算或解析失败时自动退化为骨架并显式标记，
  绝不产出空文档，也不把骨架稿冒充模型稿。
- **白名单硬门**：任何进入正文的 `[[@key]]` 必须在本切片论文集合内；模型写出库外 key 时，
  整句删除并把 `bad_keys` / `dropped_sentences` 记入 `problems`（不是静默丢弃）。
- **引用格式**：参考文献由 `labs_core.cite.render_one(..., 'gbt7714')` 按 GB/T 7714 生成；
  编号按正文首次出现序，重复 key 只保留一条。
- **不使用外部综述生成框架**：本仓没有接入 LangChain/LlamaIndex 等编排库；链路全部由仓内状态机 +
  `labs-llm` 的 `chat`/`chat_json` 门面实现；模型仅通过配置路由调用。

### 2.2 大纲：校验、修复、兜底与范围

- 硬校验（`validate_outline` / `validate_outline_detailed`）：每篇论文只能出现在一个子主题；
  key 必须在允许集合；`leads` 必须在本组；无空组；最多 8 组；没有子主题直接判红。
- 服务端修复（`sanitize_outline`）：去未知 key、跨组重复保留首次、修 `leads`、丢空组、
  >8 组并入第 8 组，并记录 `repairs`；**不编造新 key**。调用方修复后必须再用校验复核。
- 确定性兜底（`_fallback_outline`）：模型不可用或输出不可解析时按年份分三段，不编造子主题名，
  标 `source="fallback"`，可自洽通过校验。
- 范围模型（v1.54.0）：`SCOPE_LIMIT=60`；`pick_scope_papers` 在切片超过 60 篇时按年份排序
  **确定性均匀抽样** 60 篇（`sample`），也可 `all` 或显式 `keys`；大纲、校验、成文与材料按同一
  `scope` 集合；`build_outline` 把 `scope={mode,keys,count,total,limit}` 写入大纲。
- 原始输出留证：模型原始 JSON 落盘（`_save_raw`），解析失败时可回看原文；跨组重复自动归位
  （`_dedupe_outline_groups`）并留痕。
- 过期判定单一实现：`slices.outline_stale()` 用论文集集合指纹（ckey 集合）判断大纲是否仍适用；
  增/删论文才过期，仅元数据变化不误报。

### 2.3 版本与增量：文件是真源，血缘可追溯

- `runs` 把每次编译落成不可变 `run`：正文 `.md` + manifest `.json`（sections/metrics/problems/
  输入指纹/`parent_run`），DB 只做索引；`chosen` 决定当前版本，`pinned` 保护版本（上限 4），
  `prune` 按 `keep_runs` 淘汰但仍保留审计行；迁库后旧绝对路径可重定位，找不到就报 missing。
- **版本血缘**：`mode` 取 `full` / `incremental` / `candidate` / `legacy`；增量应用写入
  `parent_run` 指向基线 run，构成以 run 为节点的版本图（线性版本 + 来源指针；不是图数据库）。
  回滚 = 用 `runs.choose` 把当前版本切回旧 run，旧正文与 manifest 仍在；删除受保护版本需显式
  `force`，批量清理需 `dry_run`/`confirm` 并先写审计日志（审计写失败即中止）。
- **增量提案**（`merge`）：只为受影响的小节生成 LLM 提案（当前是引言与小结）；发展脉络、代表研究、
  参考文献由数据确定性重算，不走「提案」。`decide` 支持接受/拒绝/改写文本；`apply` 只消费当前
  基线上已接受的提案，过期提案/待裁决提案会明确报错；若提案文本比当前章节短于 40%，视为疑似截断
  并跳过（记入 `skipped`）；未改动章节逐字继承，最后按与 `compile_slice` 相同的标题模板重建
  markdown，保证页面读的 sections 与导出读的 markdown 一致。
- **候选与对比**（`compare`）：可对同一切片生成 N 个候选（`mode="candidate"`，不替换当前版本，
  可跨 provider，模型名从 provider 声明中选取）；`diff` 用 `difflib.unified_diff` 做章节级差异，
  相同节不进 diff；指标全部可复算，不依赖 LLM 打分。
- 重构建议（`triggers`）：`new_papers` / `venue` / `milestone` / `stale` 四类可解释触发；
  旧正文基线（`legacy`）按日冻结并逐文件 sha256；旧切片（`archive`）搬入归档表并导出清单。

### 2.4 评分与评测口径

- `compare.metrics` 输出引用覆盖、白名单违规、未锚定比例、参考文献数、词数、引用密度、代表块覆盖等；
  `score_v2` 为四维评分（论证锚定 30 / 主线深度 25 / 覆盖取舍 25 / 时效与结构 20）+ 硬门槛
  （无引言、引言元数据句、白名单外引用、子主题过短等触硬门槛时分数上限 40）。
- 切句保护 `[[@key]]`、小数、缩写，修复「引用 88 但未编 100%」的误报。
- 没有引入外部综述评测基准；证据来自契约测试黄金值（`tests/test_contract.py`，10 例）与主仓回归
  （`tests/test_v154_survey_outline.py` 6 例、`test_v154_survey_metrics.py` 3 例、
  `test_v154_survey_candidate.py` 1 例、`test_v1537_survey_reliability.py` 等）。
- `docs/user/survey.md` 记录了 v1.54.0 的实测样例与已知限制（如 60 篇 8 组成文约 133.5 s，
  旧串行 >6 分钟；全量 828 篇未做端到端实测）；这些是开发机实测，不代表任意库规模。

## 3. 机制与正确性保障

- **切片可复现**：`fingerprint` 按 doc_id + note 长度 + added + 标题前 40 字计算；`spec_hash`
  只看非私有配置键且与键顺序无关；`register` 幂等，输入变化才标 stale；churn 指标以当前选用版本
  的论文集合为基线，记录对称差与新增未纳入数。
- **编译并行但结果确定**：`compile_slice` 用 `ThreadPoolExecutor(max_workers=4)` 并行
  intro / 各子主题 / outlook；结果按固定顺序合并；单段失败只记录 `problems` 并走该段兜底，
  不拖死整篇；子主题段 `thinking=off`，intro/outlook 先 high（110 s）失败再 off（200 s/240 s）；
  空正文会自动降 thinking 重试，锁冲突退避重试。
- **降级显式**：`info` 记录 `papers_total/rep_count/llm_intro/llm_outlook/llm_sections_ok/
  llm_groups_ok/llm_degraded/mode/ref_count`；`use_llm=False` 不算降级；全段 LLM 失败时
  `llm_degraded=True` 供调用方拒绝落盘；无引用的 LLM 小结会追加 `[待人工复核]` 标注。
- **契约测试覆盖**：切片入选集合与指纹黄金值、合并去重与稳定排序、compare 三态 diff、
  大纲持久化位于库根内、dup-key 校验、分类黄金 topic/置信度与幂等、零 LLM 骨架逐字黄金值、
  白名单越界整句删除、arxiv 号引用键归一化、兜底大纲确定性、旧切片/基线/建议引擎均不写出库根。
- **大纲不是版本**：`outline_store` 把大纲放独立表与快照目录，不占版本号、不参与 prune/对比/清理；
  旧库残留的 `mode='outline'` 行不删除但不出现在版本视图。
- **数据安全**：`delete_run` 默认拒绝删当前/置顶版本，删前写审计且拒绝删除库根外路径；
  `cleanup_runs` 支持 `dry_run`/`confirm`；`prune` 只删文件、保留审计行。

## 4. 快速开始

### 安装（本地源码模式，依赖仓先装）

```bash
pip install -e ../labs-core
pip install -e ../labs-llm
pip install -e ../labs-taxonomy
pip install -e .
# 若包已发布到你的索引：pip install labs-survey
```

### 自检

```bash
python -m labs_survey --selftest      # 校验 merge 接口存在，不联网、不写库
python -m pytest tests -q             # 契约测试：合成语料 + tmp_path，不读你的 papers/
```

### 最小用法（零模型骨架，先验证链路）

```python
import os
os.environ["ZJNOTE_HOME"] = "/path/to/your/library"
from labs_core.config import load_settings
from labs_survey import slices, outline, compile as compile_mod

s = load_settings()
papers = slices.load_papers(s)
all_sl = slices.build_slices(s, papers, s.survey)
sl = next(x for x in all_sl if x["slug"] == "col--my-topic")   # 你在库内建的分类

ol = outline.build_outline(s, sl, llm=None, use_llm=False)     # 无模型：按年份兜底
ok, problems = outline.validate_outline(ol, {p["ckey"] for p in sl["papers"]})
res = compile_mod.compile_slice(s, sl, llm=None, use_llm=False, outline=ol)
print(ok, problems, res.info["papers_total"], res.info["llm_degraded"])
```

接入模型时传入 `labs_llm.client.LLM(s)` 作为 `llm`，并把 `use_llm=True`；如需落成版本，调用
`runs.save(settings, slug=..., title=..., markdown=res.markdown, sections=res.sections,
info=res.info, problems=res.problems, metrics=compare.metrics(...), allowed=res.allowed, ...)`。
HTTP 任务编排（入队、预检 400、进度、回滚/删除端点）在主仓应用层，不在本仓。

## 5. 依赖与兼容

- Python `>=3.11`；`labs-core==1.54.0`、`labs-llm==1.54.0`、`labs-taxonomy==1.54.0`；
  无额外第三方运行时依赖。
- 与主仓同号策略：版本 `1.54.0`，依赖精确钉到 `==1.54.0`；`.generated.json` 记录源 commit 与文件哈希。
- 零模型路径（骨架 + 兜底大纲 + 指标/对比）不联网；接模型需要可用的 `labs-llm` 路由与密钥。
- 文件与数据依赖 `ZJNOTE_HOME` 指向的库根；不会写库根之外（测试断言大纲快照、基线、导出清单在库根内）。

## 6. 边界与非目标

- 不负责 PDF 解析、入库、切片语料抓取或分类器本体（分别由 `labs-ingest`/`labs-reading`/
  `labs-taxonomy` 承担）；不提供 HTTP 服务与前端。
- **编译前预检**（无效/过期大纲直接 400、不入队）的 HTTP 编排在主仓应用层；本仓提供规则真源
  （`sanitize_outline` / `validate_outline` / `outline_stale`）与错误明细，不提供 `preflight` 函数。
- 兜底大纲只按年份分组，不做语义归纳；`use_llm=False` 或模型失败时不能把它当模型综述。
- 增量提案仅覆盖 LLM 小节（引言/小结）；其余章节确定性重算；提案不会自动生效，必须人工裁决。
- 评分是启发式工程指标（含硬门槛与正则判据），不是学术评测；未接入外部综述 benchmark。
- 全量 828 篇的大纲/成文未端到端实测；候选/提案也未做全量性能评估（见 `docs/user/survey.md`）。
- 回滚是「切回旧版本」而非重写历史；版本文件默认不保留副本，删除/清理受 `force`/`confirm`/审计约束。

## 7. 许可与引用

- 本仓许可 **MIT**（`LICENSE`、`NOTICE`）；依赖的 `labs-core`/`labs-llm`/`labs-taxonomy` 均为 MIT，
  本仓不包含 PyMuPDF。按主仓 `NOTICE` / `SOURCE-OFFER.md`，若与 `labs-reading` 或离线包组合分发，
  组合物按 **AGPL-3.0-or-later** 履行义务。
- 主仓：<https://github.com/CWave-007/zjnote> ｜ 子仓：<https://github.com/CWave-007/zjnote-labs-survey>

## 8. 来源与维护

本仓是主仓 zjnote 的派生快照：`opensource/build_repos.py` 从 `zjnote/` 复制 `survey/`、`ingest/classify.py`、
`collect.py`，并把仓内导入改写为绝对 `labs_*`；生成记录见 `.generated.json`。
主仓是唯一真源：bug 修在主仓，重跑生成器后发布；本仓的版本正文与 manifest 均写在库根内，
是可备份、可迁移的用户数据。
