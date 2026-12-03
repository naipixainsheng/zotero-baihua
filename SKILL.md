---
name: zotero-baihua
description: 把外文文献做成「中文全文 + 右栏大白话重点批注 + 正文后大白话详解页」的 PDF，并自动挂回 Zotero（深度版附件名带「（深度版）」，快速版不带，两版同挂一个条目）。三个档位：fast 省钱快速版 / deep 深度版（学术翻译提示词 + 翻表内文字 + 翻译质检返工 + 深度精读协议 + 首目录页，12 页约 15 分钟）/ revise 修订档（在已有的中文译本上逐段配对修订，不重译，支持快速版↔深度版双向互转，花费约为重译的 1/5）。Covers the full pipeline - pdf2zh API translation with the user's own gateway, translation QA (control chars / placeholders / lost numbers / truncated pages), deep-reading dossiers (structure, equations, table grids, figures, glossary), LLM-written plain-Chinese annotations and digest pages, PDF layout widening, verification, and Zotero local-API upload. Use when the user asks to 翻译成大白话 / 做详解版 / 加批注 / 挂到 Zotero, or mentions Zotero + pdf2zh + 详解, 文献精读, 文献批注, 深度版, 修订档, 把快速版升级成深度版.
allowed-tools: Read Write Edit Bash Glob Grep
compatibility: Windows. Needs Zotero 10 running with local API enabled, Python 3.12 with PyMuPDF 1.28+, the pdf2zh server env (point `PDF2ZH_PYTHON` at its `env\python.exe`), and a working LLM gateway key in the Zotero pdf2zh plugin prefs.
metadata:
  version: "2.2"
  last-reviewed: "2026-11-22"
  skill-author: DSH workspace
---

# Zotero 大白话详解版流水线 v2.2

把一篇外文文献变成**能在 Zotero 里读的中文精读本**：左中文正文（pdf2zh 译）+ 右侧重点批注栏 + 正文后按节插入的大白话详解页；重点句用颜色标记；成品作为子附件自动挂回 Zotero。

**工作目录**（所有脚本、规格、产物）：把本仓库的脚本放进你自己的 work 目录，规格与产物都放在同一目录，成品放其上一级。

## 0. 两个档位（用户按需选）

| 档位 | 翻译 | 批注与详解 | 时间/成本 | 什么时候用 |
|---|---|---|---|---|
| **fast** 省钱快速版 | `deepseek-v4.1-flash-1017`（**已写死在 `run_translate.py:MODES['fast']['model']`，不再取 prefs 里 `activate:true` 的模型**），无自定义 system prompt、**不翻表内文字**（表头仍英文），qps 8 / 4 线程；**会自动使用目录里已有的 `glossary_<stem>.csv`**（用现成术语表不额外花钱，日志会打印用了哪份） | 一次成稿，按 §5 的常规标准写 | ≈1.2–1.5 万 tokens/页；全流程 30–60 分钟 | 扫读、试读、批量处理、省钱 |
| **deep** 深度版 | 同样是 `deepseek-v4.1-flash-1017`（**不是 pro**）+ 学术翻译提示词 + **翻表内文字** + 温度 0.2，qps 8 / 4 线程，**关掉自动术语抽取** | 先质检返工，再按 §4 的四遍深度阅读协议写，详略按 §4 判据 | 实测 **≈2.9 万 tokens/页、约 70 s/页**；12 页 ≈15 分钟、35 万 tokens | 要精读、要挂出来反复读、数字/术语不能错 |
| **revise** 修订档 | **不重译**：拿已有的中文 mono，与英文原文**逐段配对**后只让模型改该改的段，写回 PDF 原位置 | 若目标是 deep，则照 §4 的四遍协议重写批注与详解；只改 mono 不动 spec | 只花「修订」的钱：实测**比重译快约 40%、输出 token 少 40–57%**，整篇约为重译的 **1/5** 花费 | **已有其中一个版本、后来想要另一个**（快速版 → 深度版，或反过来做省钱版） |

档位就是 `job.json` 里的 `"mode": "fast" | "deep"`（默认 fast，行为与 v1.1 完全一致）。**v1.1 的成品与脚本都保留**，随时能回退。

### 0.1 深度版为什么不用 pro（2026-11-22 实测，别再改回去）

同一段原文、同一份 `DEEP_PROMPT`、温度 0.2，各跑 3 段论文正文（`work\_bench_models.py`，可重跑）：

| 组合 | 3 段合计耗时 | 3 段合计 completion tokens | 是否保住 `61 × 7` |
|---|---|---|---|
| pro + reasoning=high | 25.9 s | 1,195 | ✅ |
| pro + 无 reasoning | 21.9 s | 942 | ✅ |
| flash + reasoning=high | 17.9 s | 2,149 | ✅ |
| **flash + 无 reasoning** | **13.7 s** | **1,494** | ✅ |

结论：**保住数字（当年换到 pro 的理由）靠的是 `DEEP_PROMPT` 里那句「绝不丢数字或换成占位符」，不是 pro 这个模型** —— flash 配同一份提示词一样保住。质量上互有胜负（`Dirichlet边界条件` 闪译成了中文「狄利克雷边界条件」，pro 反而留英文）。所以 deep 档改回 flash，只在需要极限质量时用 job 覆盖 `{"model":"deepseek-v4-pro","reasoning":"high"}`。

**真正省时间的三件事**（首轮 deep 用 pro+high+术语抽取：2,925 s / 12 页 → 改后同 2 页对照 **233.8 s → 141.3 s，tokens 109,425 → 57,482，回退段 2 → 0**）：
1. `--no-auto-extract-glossary`：关掉自动术语抽取会省掉**一整遍术语翻译**（首轮占 36% tokens、约 30% 时间）。我们已有 `deepnote.py` 生成的 `glossary_<stem>.csv`，用 `--glossaries` 显式喂给它即可。
2. `--translate-table-text`：表头/表内文字默认不翻（pdf2zh 该开关是 experimental、默认关），开了以后表头直接是「精确解 / 本文解 / 相对误差」，省掉后面用 `patch_deep_text.py` 手工补译。
3. reasoning 从 high 降到 low/关：flash 在 high 下会多吐约 30% tokens 而译法没有改善。

深度版真的更准的实测证据：同一页（Gu 2022 第 6 页）旧 fast 把原文 `a 61 × 7 rectangular grid` 译丢成占位符 `<m>× </m><n>`，**deep 完整保留 `61 × 7 矩形网格`，且全页 0 个 `<m>/<n>/<b>` 占位符**。

### 0.2 修订档 revise：**在已有译本上改**，而不是重新翻一遍

**什么时候用**：用户已经有一版中文 mono（比如先做了快速版），过一阵想要深度版；或者反过来，深度版想再要一个省钱快速版。这时候**不必把整篇重译**。

**为什么更省**：钱和时间花在**模型输出**那一头。有底稿时模型只补差量，实测（`work\_bench_revise_v2.py`，5 个样本含 3 个真实缺陷——丢 `61 × 7`、p4/p11 留英文——跑两轮）：

| 做法 | 耗时 | 输出 tokens | 三个真实缺陷 | 健康样本被改动程度 |
|---|---|---|---|---|
| fresh 从零重译该段 | 31.2 s / 28.9 s | 3,584 / 3,007 | 全修好 | 被自由改写，保留 70–93% |
| **revise 基于底稿改** | **16.2 s / 18.6 s** | **1,541 / 1,912** | 全修好 | 基本不动，保留 98–100% |

→ **快约 40%、输出 token 少 40–57%**（输入只多约 13%）。整篇 Gu 12 页：可修订段 fast 179 / deep 171，粗估输入 ≈4.5 万 tokens、输出 ≈1.7 万 tokens，约为整篇深度重译（实测 462,472 tokens）的 **1/5**。

**四条必须知道的限制**：
1. 修订倾向「只改真错的」。底稿里读不出毛病但其实是漏译的句子可能被原样留下——所以**质量上限仍低于重译**，它是「便宜地把已有译本升级」，不是「比重译更好」。
2. **pdf2zh 本身不支持「拿已有译文修订」**，这一层是我们自己加的：读英文段 + 读中文段 → 配对 → 让模型改 → 写回原位置。
3. **表内文字默认不修订**。deep 档重译时会开 `--translate-table-text` 把表格单元格里的文字也翻掉，但修订档按字号/拉丁占比过滤，默认跳过表内小字块——所以「快速版 → 深度版」这条路上，**表格里的英文仍会是英文**。要动它得加 `--include-tables`，且效果取决于表内中文是否成块可配对，风险更高，建议先 `--dry-run` 看这类块进没进配对。**其余 deep 档特性（内容补全、术语统一、把残留英文译掉）都在修订提示词里覆盖到了**，所以「改深」是成立的。
4. 配对是**同页 + 纵坐标最近**，外加两层兜底：`rescue`（译文段被重排推远、超出容差时，按内容流顺序补配）与 `attach`（一个英文段被 pdf2zh 切成多个中文段时多对一补齐，同一英文段最多复用 `--max-reuse`≈4 次，要求水平重叠 ≥0.5）。实测 Gu 快速版整篇 `--dry-run`：**179 对 / 未配对 0 / 失败 0**（mode 分布 `pair` 103、`rescue` 43、`attach` 33；纯配对耗时 3.2 s；每页 8–28 对），并已抽查第 11 页 8 对全部正确（含「一句英文被切成两个中文块」的基金致谢句）。**参考文献页（Gu 第 12 页）应配出 0 对**，可用来自检过滤是否太松；判定不出的段落仍一律标 `unpaired` 原样不改（宁可漏改，不能改错）。**`rescue` 这一层是风险最高的地方**，我逐条看过全部 43 段：约 40 段明显正确，3 段可疑（`p3 zh#104`、`p9 zh#11` 跨页错配、`p10 zh#17` 配到相邻小节），另有 1 段英文上下文过短（`p3 zh#55`，字数比 19.00）。**兜底靠提示词第 7/8 条**：明确要求模型「若英文与本段中文根本不是同一段内容，就把已有译文原样返回，一个字都不要改——宁可不改，不可改错」。所以这类错配的预期结果是「白跑一趟」而不是「改坏」；核对整篇报告时，重点看这几段是否真的落在 `unchanged`，以及 `kept_old / lost_neighbours` 有没有非零。

**首次整篇实测（2026-11-22，Gu 12 页快速版 → 深度版，`pipeline.py revise … --to deep`）**：配对 179 / changed **71** / unchanged 105 / unpaired 0 / failed 1 / tight 2 / kept_old 2 / rescue 43，`prompt 125,752 + completion 167,711` tokens，23 批并发，LLM 537 s、总 1395.6 s，退出码 3（有 failed 与 tight，需人工看）。**修真错的地方是真在修**：p6 补回丢掉的 `61 × 7 矩形网格`、p5 补回「10−8 到 10−1」、p7 补回 `p = 1 N/mm² 和 V0 = 2 V`、p11 把漏译的前半句补全（36 字 → 69 字）。反向（深度版 → 快速版）3 页试跑：43 对 / changed 33 / 字数 3168 → 2785（变短，符合「改省钱版」的预期）；全篇 167 对 / rescue 34 / unpaired 1。**`--reuse-report` 零 token 重跑**实测 64.7 s、`prompt_tokens 0 / completion_tokens 0`，改版式时放心重跑。

**另外两条实测限制（2026-11-22 新查到的，务必知道）**：

5. **写回会把普通空格变成不换行空格 U+00A0**。改写段落里的 `61 × 7` 在文本层实际是 `61\xa0×\xa07`、`41 × 11` 是 `41\xa0×\xa011`。后果：**用精确子串去核对会误判成「数字丢了」**（我们一度以为 `61 × 7` 计数从 1 变 0）。核对/写锚点前必须先归一化空白（`\xa0` → 空格、连续空白压成一个），否则 check_spec 会报 missed、reanchor 会白跑。
6. **写回时改写块的抹字框会连带吃掉相邻行的上下标小字形**。实测全篇 **25 处**（p5 有 9 处，`w(1)/b(1)`、`(1)/(2)` 这类上标；p7–p9 是 `10−3`/`10−6`/`10−9` 的 `−` 和指数数字），其中 **21 处连输出页的文本层都找不到**。已确认**越界像素只有 27 个**（抗锯齿级别，`zh_bbox ∪ write_box` 之外的像素差异），所以**不是整块丢字**：整篇归一化字符数 19,565 → 19,620（Δ+55），公式串计数 `10−6` 18→19、`10−8` 4→6、`10−3` 21→21 都没掉。唯一确凿的内容退化是 **p5 一段**（`u1(x,w(1),b(1)) 和 u2(x,w(2),b(2))` → `u1(x,w,b) 和 u2(x,w,b)`）。**根因不是「多行 search_for 矩形被并成一个大框」**——把 `redact_rect` 改成逐行的 `redact_rects` 后重跑，25 处**一个没少**，属未解机制。→ 定位为**已知限制**：公式密集的论文，修订后请对着 `dsh_glyph_wiped` 那类探针思路抽查公式页，或把 `--pages` 限制在不含公式的页。**别为这 25 个字形去改批注/版式代码**，改了也没用。

**用法（改的是 mono，成品必须重建）**：

```powershell
cd '<你的 work 目录>'
# 1) 先干跑，只看配对报告（不花钱、不改文件）
python pipeline.py revise gu2d_en.pdf gu2d_mono_fixed.pdf gu2d_mono_x.pdf --to deep --dry-run --report revise_report.json
# 2) 真修订（--pages 支持只跑几页试水；--to deep 是把快速版改深，--to fast 是把深度版改浅）
python pipeline.py revise gu2d_en.pdf gu2d_mono_fixed.pdf gu2d_mono_deepened.pdf --to deep --report revise_report.json
# 3) 修订后的 mono 换了译文 → 锚点会大面积失效，必须重新挂锚 + 重建成品
python reanchor.py spec_gu2d_fast_v2.json gu2d_mono_deepened.pdf --write spec_x.json
python check_spec.py spec_x.json          # 必须 0 missed / 0 weak
python pipeline.py build spec_x.json
python pipeline.py verify spec_x.json     # 必须「异常项：无」
```

**关键**：修订档只动**译文 PDF**，不动 spec、也不动成品。成品必须用修订后的 mono 重新走 `reanchor → check_spec → build → verify`——因为批注锚点绑在文本上，直接改成品会让锚点、批注说明全部对不上（批注的说明文字还不是页面文本，改不了）。**实测代价**：把「快速版正文修订出来的 deep mono」套到原 deep spec 上，113 条锚点里 **57 条失配、47 条可自动接上、10 条需人工**——所以重建前一定先跑 `reanchor.py` 并看它报的「没找到够像的」有几条。

**修订档自己的退出码**（其余见 §2.1）：`0` 全好；`1` 有段落在原框里放不下（缩到 6pt 仍溢出）→ 该段**不抹原文、保留旧译**，成品仍可交付，去报告里看 `kept_old`；`3` 写了产物但**丢过字**（`lost_neighbours` 自检失败，写回时把相邻行擦掉了）或有段落 `failed` → 必须人工看，别直接拿去重建；`2` 输入坏或 PDF 被阅读器占用（Acrobat/Zotero 正开着这个文件会锁住，关掉再跑）。报告里 `changed / unchanged / kept_old / unpaired / failed / tight / overflow` 各计数，以及每段的 `page / en / zh_old / zh_new / fit / tokens / seconds`；**`--reuse-report <上次报告.json>` 可以零 token 重排版重写回**（改了字号/框高之后想换版式时用，不用再花一次钱）。

## 1. 环境事实（不要重新摸索）

| 项 | 值 |
|---|---|
| Zotero | 10.0.8，程序 `<Zotero 安装目录>\zotero.exe`（2026-11-22 实测 `Test-Path` 为 True）；数据目录 `<你的 Zotero 数据目录>`。**做任何 Zotero 读写前先确认它正在运行**：`Get-Process zotero` 非空 **且** 23119 在监听；没运行时 `curl` 会是 exit 7 / `http_code 000`，`lib` 与 `attach` 全部失败（2026-11-22 15:52 实测就是「没运行」状态） |
| Zotero profile | `<APPDATA>\Zotero\Zotero\Profiles\<你的 profile>`（脚本会自动定位，一般不用填） |
| 本地 API | `http://127.0.0.1:23119/api/users/0`；读免认证，写要 `Zotero-API-Key` + 头 `Zotero-Server-ID: <你的 server id>` |
| 写授权 key 缓存 | `work\zotero_auth.json`（remember=true，长期有效；失效时 `POST /api/local/authorize` 让用户点「始终允许」） |
| 翻译服务端 | `<pdf2zh 服务端目录>\`（pdf2zh-next 2.9.0 + BabelDOC），独立解释器 `env\python.exe`（3.12.15）——**只有它装了 pdf2zh_next**，`pipeline.py translate` 会自动用它 |
| LLM 网关 | `<你的 LLM 网关地址>/v1`；key 从 profile 的 `prefs.js` 里 `extensions.zotero.pdf2zh.llmApis` 中 `activate:true` 那条取（`run_translate.py` 自动读） |
| 可用模型名 | `deepseek-v4.1-flash-1017`（fast/deep 都用它）、`deepseek-v4-pro`（仅在需要极限质量时手动覆盖）、`nbicc-DeepSeek-V4.1-Flash-1017`。**插件里显示的别名（如 `...-1017Rule`）在网关不存在 → 503 model_not_found** |
| 本机 Python | `...\Python312\python.exe` + `pymupdf` 1.28.2（build/qa/deepnote 用） |
| 字体 | `C:\Windows\Fonts\msyh.ttc` / `msyhbd.ttc`（TTC 可用） |

**三个必踩的坑**：① PowerShell 的 `Invoke-RestMethod/Invoke-WebRequest` 打 `127.0.0.1:23119` 一律报发送错误 —— 用 `curl.exe` 或 Python `urllib`（禁用代理）；② 写 JSON 规格必须用 write 工具（PowerShell here-string 会把中文写成乱码）；③ 控制台看中文要 `$env:PYTHONIOENCODING='utf-8'; python -X utf8 ...`，否则 GBK 报 `UnicodeEncodeError`。

## 2. 脚本清单

| 脚本 | 作用 |
|---|---|
| `pipeline.py` | 总入口：`lib / scout / text / new / build / verify / attach / translate / qa / deep / fixtext / revise` |
| `util.py` | 公共工具（**接口冻结：只许用、不许改**）：`die` / `warn` / `need_file` / `check_in_out` / `parse_pages` / `atomic_save` / `keep_pages` / `digest_map` / `page_order` / `orphan_digests` / `count_annots` / `fix_console`。所有核心脚本共享它；退出码统一见 §2.1 |
| `run_translate.py <job.json> [--prefs x.js]` | 调 pdf2zh_next（`mode=fast\|deep`、`pages`、`glossary`、`table_text`、`reasoning_effort`、`temperature`、`system_prompt` 都可覆盖）。**key 走环境变量 `PDF2ZH_OPENAI_API_KEY`，不再出现在命令行**；profile 的 `prefs.js` 按 `extensions.zotero.pdf2zh.llmApis` 自动定位（多命中取最新并提醒），也可 `--prefs` 指定 |
| `build.py <spec.json>` | 出成品（加宽 + 右栏 + PDF 批注 + 详解页） |
| `check_spec.py <spec.json> [--json] [--strict]` | 锚点预检（**写规格后必跑**）。**硬门槛** `missed=0 且 weak=0`，不过 exit 1；另有**软提醒**：详略（批注字数 / 每页条数 / digest 间距）、结构（`digests.after` 是否落在保留页内）、`asis` 页有没有写批注——`--strict` 时软提醒也算不达标。ambig 判定已改成**按视觉行拼接后再数出现次数**（`line_occurrences`）：`page.search_for` 会把一个数字按字体切成多段（实测 p6 `6.2978×10−3` 返回 6 段，其实是同一处的 span 碎片），旧的 `len(rects)>1` 会把「1 处」误判成「6 处」。末行打印机器可读 `GATE=pass\|warn\|fail` |
| `reanchor.py <spec.json> <新译文.pdf> [--write out.json] [--only 4,5] [--min-ratio R]` | **换译文后重挂锚点**：对 miss/weak 的批注，在本页同一视觉行内滑动窗口 + difflib 打分，取相似度 ≥ `--min-ratio`（**默认 0.55**；旧版是 `candidates()` 里写死 0.35、与文档/CLI 的 0.55 不一致，`--min-ratio` 形同虚设，现已统一成 0.55 且参数真正生效）且 `search_for` 恰好 1 命中的候选写回。fast 锚点搬到 deep 译文上实测 53/113 直接可用，跑完 →111/113，剩下 2 条手改即可。**仍有未命中时 exit 1**（旧版无论好坏都 `return 0`，会让人以为重挂成功）。**2026-11-22 又修一处误判**：判定「锚点还能用」原来要求 `used >= len(q)*0.999`（逐字全中），多行 / 连字符 / 空格差异的锚点会被**全数误判成需要重锚**（实测在**未改动的** deep mono 上报 1 条、fast 前 3 页报 17 条），而且替换结果比原锚点更含糊（`在41 × 11 网格上选择所有位于` → `网格上选择所有位于`，把关键限定词丢了）。现改为与 check_spec 一致的 **0.75 线**，并加「候选是原查询串子串时不替换」的保护 → 两份真 spec 对各自 mono 重跑都是 **0 条** |
| `patch_deep_text.py <in.pdf> <out.pdf> [--patches x.json]` | **就地补译**：把 qa 报的「整行英文」/英文表头在原位置擦掉写成中文（同字号同对齐，自动取表格底纹色，只抹文字不动矢量）。**内置 `PATCHES` 是 Gu 2022 专用清单**——换论文必须用 `--patches` 给自己的清单，否则会 0 命中并**报错退出**（旧版会打印「补丁 0/0 成功」+ exit 0，属于静默残品）。**跑完必须再接一步 `fixtext`**，否则新插入段落的邻近控制符仍在 |
| `qa_translate.py <mono> [--en 原文]` | 翻译质检：控制符 / 占位符 / 英文残留 / 缺数字 / 末页截断 → 表格 + JSON + `retranslate_pages` |
| `deepnote.py <mono> [--en 原文]` | 深度精读辅材：结构地图 / 公式清单 / 表格数据（真网格）/ 图表清单 / 术语表 / 每页候选锚点 / 可疑数字。**确定性**（两次运行 md5 一致）；实测 Gu 12 页→结构 21 条 / 公式 1–36 无缺号 / 7 张表全重建 / 119 条锚点·Raissi 22 页→17 条 / 216 条锚点，**逐条 `search_for` 复核 0 条非唯一命中**（复核脚本 `_verify_anchor_uniqueness.py`，已归档到 `work\_archive\`）。产出的锚点可直接抄进 spec（已保证同一行内可搜到），显著省掉后面 check_spec 的返工。结构 0 条且表格 0 张时会警告并 exit 1 |
| `fix_text_layer.py <in> <out>` | 修 pdf2zh 写坏 ToUnicode 留下的 U+0001/U+0003 控制符空格（只改 ToUnicode，渲染不变）。自检 `--check <pdf>`（**文件不存在会中文报错 exit 2**）；比较用 `--verify <未修> <已修>` —— **参数顺序是先坏后好**，写反了会误报「存在非空白文本差异」 |
| `revise_pdf.py <en.pdf> <中文.pdf> <out.pdf> [--to deep\|fast] [--pages 1-3] [--limit N] [--dry-run] [--report r.json] [--max-reuse 4] [--reuse-report r.json] [--include-tables] [--batch 8] [--min-cjk 8] [--jobs 2]` | **修订档**（见 §0.2）：把英文段与中文段配对 → 让模型只改该改的 → 把改后的中文写回 PDF 原位置。`--pages/--limit` 用来小样本试水；`--dry-run` 只出配对报告；**`--reuse-report` 拿上次报告零 token 重排版重写回**；`--max-reuse` 控制一个英文段最多配几个中文块；`--include-tables` 才动表内小字块（默认不动） |
| `verify.py` / `dump_text.py` / `merge.py` / `attach_zotero.py` | 验收 / 导文本 / 部分页重译合并 / Zotero 上传（`attach_zotero.py` 新增 `--reset`，见 §8；**它的退出码见 §2.1：1=412 需处置，3=服务器上是旧版**） |
| `_scan_untranslated.py <pdf>` | 逐行拉丁占比，扫「整行英文」残留。**留作核心工具**：§9 要求它与 `qa_translate.py` 双查 |

### 2.1 退出码约定（全仓统一，2026-11-22 定）

| 码 | 含义 | 怎么处理 |
|---|---|---|
| 0 | 全好 | 继续下一步 |
| 1 | 跑完了，但有**需要人工处理**的项（锚点没命中、批注数 0、patch 没匹配上、attach 撞 412…） | 看输出，按提示处置；**不能当成功直接流水线往下走** |
| 2 | **用法或输入错误**（页码写法非法/写反/超范围、文件不存在、job.json 缺键、连不上 Zotero…） | 改命令或环境重跑 |
| 3 | **写了产物，但产物有确定性缺陷**（build 有 `bad`、run_translate 没有产物、attach 上传成功但服务器上是旧版） | 产物不可交付，必须修 |

脚本层还有两个「非退出码」的状态要分开看：`build.py` 的 `<out>.report.json` 里 `bad`（影响交付）与 `soft`（已自动降级、不影响交付），`verify` 会把 `bad` 并进「异常项」；`check_spec.py` 末行的 `GATE=pass|warn|fail`（`fail` 才会 exit 1，`warn` 是软提醒）。

**坏输入不许甩裸 traceback**：文件不存在、页码非法、缺参数一律中文提示 + exit 2。2026-11-22 拿 19 个坏输入/无参数用例扫过全部入口，裸 Traceback 0 个——`build.py` / `reanchor.py` / `verify.py` / `patch_deep_text.py` / `dump_text.py` / `sections.py` 的入口都补了 `util.need_file`，`patch_deep_text.py` 还会拒绝「输入输出同一个文件」，`dump_text.py` 遇到超范围页号是「警告 + 忽略 + exit 1」而不是静默丢弃。

## 3. 流程

**fast（v1.1 原样）**
```powershell
cd '<你的 work 目录>'
python pipeline.py lib                       # 找条目 key / 附件 key
python pipeline.py translate job.json        # 1) 翻译（mode 省略即 fast）
python pipeline.py text <mono.pdf> 1-22 txt  # 2) 导出每页文本 —— 写锚点前必做
python pipeline.py new <mono.pdf> 成品.pdf 1-22   # 3) 生成规格骨架
python check_spec.py spec_x.json             # 4) 锚点预检（0 missed / 0 weak）
python pipeline.py build spec_x.json         # 5) 出成品
python pipeline.py verify spec_x.json        # 6) 验收，必须「异常项：无」
python pipeline.py attach <父key> 成品.pdf "<创建者>详解版" [已有附件key]   # 7) 挂回
python pipeline.py scout <成品.pdf>          # 8) 性能体检
```

**deep（十步，多出质检返工与辅材）**
```powershell
python pipeline.py deep <已有 mono.pdf> --glossary glossary_<stem>.csv  # 0) 术语表来源：已有译文（如 fast 版 mono）跑 deepnote 抽，替代 pdf2zh 的自动抽取，省约 40% token；没有就跳过这一步（DEEP_PROMPT 本身也要求术语一致）
python pipeline.py translate job_deep.json   # 1) 深度翻译（mode=deep；glossary 指上一步的 csv）
python pipeline.py qa <mono.pdf> --en <英文原文.pdf> --json qa_x.json   # 2) 质检
# 3) 若 qa 给出 retranslate_pages：只重译坏页再合并（顺序：先 merge 后 fixtext，反了控制符会回来）
python pipeline.py translate job_deep_fix.json     # pages=<坏页>，glossary=<第 0 步的 csv>
python merge.py <新译.pdf> <旧译.pdf> <合并.pdf> "1,12-22"
# 4) 补译 + 修控制符（顺序必须是先 patch 后 fixtext；fixtext 单独跑一条命令，
#    和别的 pymupdf 脚本串在一条 pwsh 里会报 ValueError: document closed）
python patch_deep_text.py <mono.pdf> <mono_patched.pdf>   # 只补 qa 报的整行英文/表头
python pipeline.py fixtext <mono_patched.pdf> <mono_final.pdf>
python pipeline.py qa <mono_final.pdf> --en <英文原文.pdf>   # 必须回到「无坏页」
python pipeline.py deep <mono_final.pdf> --en <英文原文.pdf>  # 5) 生成深度辅材 deep_*.md + glossary_*.csv
python pipeline.py text <mono_final.pdf> 1-22 txt            # 6) 逐页文本（核对锚点用）
# 7) 按 §4 的深度阅读协议写 spec_x.json（换过译文就先 reanchor.py 批量重挂，再手改）
python check_spec.py spec_x.json                       # 8) 锚点预检
python pipeline.py build spec_x.json                   # 9) 出成品
python pipeline.py verify spec_x.json                  # 10) 验收 + attach + scout
```
**deep 的详解页编排**：`after=1` 放一张「文章地图」当目录（讲清全文干什么、每节讲什么、哪三处最关键），其余按节插；每张详解页至少带 1 个 `cls:"crit"` 批判块（这套写法见 §4）。

**revise（在已有译本上改，不重译）**：见 §0.2。三步——`--dry-run` 看配对报告 → 真修订出新的 mono → `reanchor → check_spec → build → verify` 重建成品。

**每条命令都要看退出码**（见 §2.1）：`1` 是「跑完了但有需要人工处理的项」、`3` 是「写了产物但产物有确定性缺陷」。**别只看有没有 traceback** —— 旧版这一整类问题（补丁 0/0 成功、reanchor 恒 0、attach 传了旧版）都是「退出码 0 但其实没干成」。

## 4. 深度阅读协议（deep 的真正差别，别省）

写规格前把 `deep_*.md` 和逐页 txt 当底稿，**分四遍**，不要一遍扫过去就写：

1. **结构遍**：用「结构地图 + 公式清单 + 图表清单」说清三件事——论文要解决什么问题、方法链条是什么（哪几个方程 → 哪个损失函数 → 哪个算例验证）、贡献点有哪几个。写进导语型 digest（`cls:"lead"`）。
2. **数据遍**：用「表格数据」把每个算例的**设置**（几何/材料/网络层数与神经元/迭代次数/点数）与**误差数字**列成对照表；正文里出现的每个数字都要能在某张表里指到行。指不到的用「可疑数字」核一遍，确认是原文如此（例：Gu 的表2 英文原版就少印一个数）还是译错；说不清就标 ⚠，**不许编**。
3. **批注遍**：逐页写 marks / col。判据（深度版比 fast 严的地方）：
   - 每条 `n` 回答「这句话在论证链里干什么」——是定义、是前提、是结论、还是补救？不重复原句，不做同义改写。
   - `term` 条要讲「它是什么 + 为什么这里需要它」；`warn` 条只给「真的会读错/真的关键」的地方，别滥用。
   - `col` 每页 4–5 条，只放「读完这页必须带走的 4 件事」；一页讲不完的挪进 digest，别把右栏写成小作文。
   - 数字/结论一律以「表格数据」为准，写进批注前核对；拿不准标 ⚠。
4. **批判遍**：digests 必须回答——这方法成立的前提是什么？哪一步最脆弱（网格/配点/权重/损失平衡/收敛）？论文**没做**什么（只做 2D？没做数学证明？没做三维/裂纹？）？和用户自己的研究怎么接（`cls:"rel"` 绿框，用户明确要求这个框是绿色）。

**交付门槛（不达标不许交付）**：每个大节一张 digest（≥5 张）；每张含 `lead` + 至少一个「前提/局限」块 + `rel` 块；每页 marks 6–10 条（term 2–4 / key 3–5 / warn 1–2）；`check_spec.py` 报 **0 missed / 0 weak**；`qa` 无坏页；数字核对无未解释的 ⚠。

## 5. 规格 JSON（build.py 的输入）

```json
{"src": "...mono.pdf", "out": "...成品.pdf", "col_w": 200,
 "only_pages": [1,2,3],
 "pages": [
   {"src": 2, "legend": true,
    "marks": [{"k": "key", "q": "单行引文片段", "n": "大白话批注", "max": 1},
              {"k": "term", "q": "配点", "n": "损失函数里抽样监督方程成立的点"}],
    "col":   [{"k": "key", "t": "中心论点", "d": "一句话说明"}]}],
 "digests": [
   {"after": 2, "title": "把偏微分方程变成损失函数", "sub": "§3.1 连续时间模型",
    "blocks": [{"h": "为什么", "p": "正文…", "cls": "lead"},
               {"p": "公式解释…", "cls": "f"},
               {"p": "与你的研究的关系…", "cls": "rel"}]}]}
```

- 成品页数 = 源页数 + 详解页数；`digests.after=k` 表示插在源第 k 页之后。26 页以上的论文保持「每节一张」，别堆到一起。
- **硬约束（旧版会静默毁掉交付，2026-11-22 已修）**：`digests.after` 必须落在 `only_pages`/`asis_pages` 里。旧版 build 会把不在保留页内的详解页**整页丢掉，却照样报「已插入」**；而且因为 `doc.select()` 删过页，`subset_fonts()` 回收不到中文字体——成品从 2.35 MB 暴涨到 **24.30 MB**。现在 build 入口直接 `die`，不再放行。
- `only_pages` 内的页才加宽+批注；`asis_pages` 原样保留；`raster_pages` 见 §10。`only_pages`/`asis_pages` 里的页码超出源页数同样 `die`。
- `marks` 的 `max` 必须是正整数：`max<=0` 现在记 `weak`（「一个批注都没画」），不再静默跳过。
- build 收盘会在成品旁写 `<成品>.pdf.report.json`（`page_count` / `report` / `bad` / `soft`）；`verify` 会读它，并核对成品页数是否等于「源页数 + 详解页数」。
- **锚点规则（最容易翻车）**：引文必须**落在同一视觉行内**、长度 6–20 字；`smart_search` 有三级回退（原样 → 忽略空白 → 截短），但截短会记 `weak`，跨行只会标到第一行。**写完必须 `python check_spec.py spec_x.json` 跑到 0 missed / 0 weak**；报 `rows>1` 就是跨行，换更短的片段。
- JSON 里**绝不能出现裸中文引号**（`"…"` 会直接破坏 JSON），文本内统一用 `「」`。写规格一律用 write 工具。
- 引文核对来源：`pipeline.py text` 导出的 `txt_<name>\pNN.txt`；注意 pdf2zh 会在中文字之间插空格，锚点别跨这些空格。

## 6. 颜色与版式约定

| k | 形状 | 颜色 | 用途 |
|---|---|---|---|
| `term` | 下划线 | 青 `#00989B` | 术语/名词 |
| `key` | 高亮 | 黄 `#D9A400`（op .42） | 重点句 |
| `warn` | 高亮 | 粉 `#E0566E`（op .32） | 易错点/关键结论 |

- 右栏宽 `col_w=200`，浅蓝底 `#F4F6FB` + 竖分隔线；右下角三条图例 chips；抬头页 `legend:true` 画颜色图例。
- 详解页 class：`lead` 蓝框（导读）、`box` 绿框（提醒/考点）、`f` 浅蓝公式框、`rel` 绿框（**与你的研究的关系**）。
- 批注写成**真实 PDF 批注对象**（Highlight/Underline + `set_info` 备注）→ Zotero 阅读器里直接可见，用户还能 File→Import Annotations 转成可编辑批注。

## 7. 改 build.py 时必须守的约束

- 加宽要**保留原 CropBox 原点**：`cb=page.cropbox; newbox=Rect(cb.x0,cb.y0,cb.x0+W,cb.y1); page.set_mediabox(newbox); try: page.set_cropbox(newbox)`。两个框都置 0 会让整页正文平移 8.5pt 并被右栏压住。
- 保存前必须 `doc.subset_fonts()`（否则 msyh.ttc 19MB 整份嵌入）。**PyMuPDF 1.28 不支持 `linear=True`**（报 `Linearisation is no longer supported`）。
- 右栏/批注只允许画在 `Rect(W0,0,W,H0)`，正文区 `Rect(0,0,W0,H0)` 必须逐像素不变。
- 插详解页**从大页码往小插**：`doc.new_page(pno=p, width=W, height=H0)`。
- `insert_htmlbox` 返回 `(spare, scale)`，`scale>0` 才表示装得下；`fit_html()` 自动 0.5pt 降档。
- 验收基准：正文像素差 ≤1.2%、批注 0 失手、详解页底部墨迹 < H0-20pt。
- **入口必须有四道校验**（2026-11-22 加）：`only_pages`/`asis_pages` 超出源页数 → `die`；`util.orphan_digests(spec)` 非空 → `die`；`util.need_file(spec['src'])`；`util.check_in_out(src, out)`（别把成品写回源文件）。这些以前全是静默的。
- **不许再有 `except Exception: pass`**。能自动降级的记进 `soft`（如抽字体失败改回退字体、位图编码失败改 png、字形检查失败按缺字处理），**会让产物有缺陷的记进 `bad`**（`set_cropbox` 失败、`max<=0`、右栏/详解页降到 6pt 仍装不下、栅格化后隐形文字只写回一部分）。`bad` 非空 → `return 3`，并且要把它们打印出来。
- 保存一律走 `util.atomic_save(doc, out, garbage=4, deflate=True)`（写 `<out>.tmp` 再 `os.replace`）：直接 `doc.save` 失败时会把旧成品破坏掉，还可能留下半截 tmp。
- `fit_html()` 返回 `None` 或负值 = **文字被裁**，必须记 `bad`（旧版把负值当正常返回值，右栏溢出时一声不响）。
- 收盘写 `<out>.report.json`，让 `verify` 能拿到「只有渲染时才暴露」的自报结果。

## 8. Zotero 上传（三阶段，本地 API）

1. `POST /items/<key>/file`，表单 `md5`（32 位小写十六进制）/`filename`/`filesize`/`mtime`（**毫秒**）。**替换已有附件必须带 `If-Match: "<现有 md5>"`**（只带 `If-None-Match: *` 会 412）；返回 `{url, uploadKey}`。
2. `POST <url>` 发原始字节 → 201。
3. `POST /items/<key>/file`，表单 `upload=<uploadKey>` → 204。

阶段 1/3 必须 `application/x-www-form-urlencoded`（发 JSON 会报 "MD5 hash not provided"）。换文件名会在 `<Zotero 数据目录>\storage\<附件key>\` 留下同名旧文件（僵尸），要手工删。

**命名约定（用户 2026-11-22 定稿）**：**深度版标题带「（深度版）」，快速版不加后缀**，两个版本**同时挂在同一父条目下**。即 deep = `<创建者>详解版（深度版）`，fast = `<创建者>详解版`。本地成品同规则：`<作者><年份>_..._中文+右栏批注+详解页（深度版）.pdf` / `..._中文+右栏批注+详解页.pdf`。首次做某位作者时先 `items?q=详解版&qmode=everything` 查一下库内既有命名。

**改附件标题的坑（实测）**：`attach_zotero.py <父key> <pdf> <新标题> <已有key>` 会先用 `PATCH /items/<key>` 同步 `title`/`filename`（要带 `If-Unmodified-Since-Version`，否则 428/412）。但**改名会把该附件的 `md5`/`filesize` 清空**，于是接下去的上传走 `If-None-Match: *` 分支 → **412 "file exists"**；就算把 storage 里的旧文件删掉也仍然 412（Zotero 看的是数据库而不是磁盘）。→ 改名后要重传文件时，**直接 `DELETE /items/<key>` 删掉附件条目、再不带第 4 个参数新建一个**（标题/文件名一次到位），实测干净可靠。

**这条现在自动化了（2026-11-22）**：撞 412 时 `attach_zotero.py` 会打印「可直接复制执行」的 `curl.exe` DELETE + POST 命令并提示 `--reset`；直接加 `--reset` 就走「DELETE 旧附件条目 → 不带第 4 个参数新建」这条干净路径（mock 实测：不带 `--reset` → 退出码 1；带 `--reset` → 200/201/204 → 0）。**它的退出码语义：1 = 撞 412 需人工处置（或加 `--reset`）；3 = 附件写上去了、但服务器上那份不是本地这份**——流水线里别只判 `!= 0`。

**不用改名的重挂更省事（推荐）**：只要 `title`/`filename` 都不变，就不会触发 PATCH、`md5` 保留，阶段 1 直接带 `If-Match: "<现有 md5>"` 覆盖成功（Gu 两份成品 2026-11-22 就是这样原位重挂的）。**改内容但别改名字**是首选。

**前提**：Zotero 必须正在运行（`Get-Process zotero` 非空 **且** 23119 在监听）。没运行时 `attach_zotero.py` 现在会给中文提示 + exit 2，而不是甩 `urllib.error.URLError: [WinError 10061] 目标计算机积极拒绝`。

## 9. 已知缺陷与坑（全部实测过）

- **U+0001 / U+0003 控制符空格（pdf2zh 的锅，可修）**：pdf2zh 排版中文时把空格写成 U+0001 / U+0003，是 ToUnicode 里**缺条目**（不是写错值——CMap 里根本没有 `0001`，MuPDF 回退「Unicode = CID」，于是 CID 1 抽出来就是 U+0001）。字形是空白，**视觉正常**，但复制/搜索/重排阅读会出问题。实测量：Gu 690 + 75；Raissi 1561 + 237（合计 1798）。用 `fix_text_layer.py` 修：只加 `ToUnicode` 条目（每个 CMap 加一行 `<0001><0020>`），修后 12 页渲染逐像素 0 字节差、内容流一字未动，只有「坏符后紧跟真空格」的 3 处相邻空白被归一成一个。**逐页渲染/文本比对用 `--verify <未修> <已修>`，顺序写反会误报。**
- **数学字形缺 ToUnicode（出版商的锅，修不了）**：源 PDF 本身（Elsevier 老 PDF）就有 {\x02 ∑、\x05 Δ、\x07 √、\x08 Δ、\x0b/\x0c 花括号、\x0e} 等数学字形没进 ToUnicode。实测 **英文原文与中文 mono 的控制符集合完全相同**，我们的成品一个字都没多加。后果：搜索/复制公式时符号变成控制符（视觉无影响）。**不要把这些也映射成空格**——同一个 CID 号在不同字体里是不同字形（\x05 在一处是 ∑、另一处是 Δ），一律映射成空格会把「Δt」变成「 t」。判据：**只有 pdf2zh 额外引入的那些（英文原文为 0 或明显更少）才修**。
- **末页截断**：pdf2zh 有时把最后一页整段丢掉（实测 Raissi 英文原文末页墨量 8.17%，中文 mono 同页只剩 0.68%）。`qa_translate.py` 会报 `page_truncated`，处置办法是只重译该页再 `merge.py` 合回。
- **宽页在窄阅读器里会被切**：成品页宽 = 原页 + `col_w`（A4 595pt → 795pt，接近方形）。Zotero 阅读器（内核 pdf.js）在按适合高度/固定缩放时会左右溢出，用户 2026-11-22 在 Raissi详解版上报过「左边被切掉一部分」。**用户已决定不改版式**；遇到时先在阅读器里选「适合宽度/自动」，或用外部阅读器打开。文件本身经逐页核对是完整的（图片 1:1、无越界）。
- **成品 PDF 上不要用 `page.annots()`**：PyMuPDF 1.28 遍历成品注释对象可能**段错误**（exit -1073741819 = 0xC0000005，无输出）。**触发条件至今没查到**——2026-11-22 审计时 `gu2d_fast_v3.pdf`(19p/113)、`gu2d_deep_v3.pdf`(20p/113)、`gu2d_v2.pdf`(18p/113)、`demo_subset_out.pdf`(2p/2) 逐页遍历全部 exit 0，`verify.py` 跑 19 页也正常；但历史上确实崩过，而且 `annots()` 每次都要实例化上百个对象。→ 现在的做法是**一律用 `util.count_annots(doc, page)`**（读 `doc.xref_get_key(page.xref,'Annots')` 后正则数 `\d+\s+\d+\s+R`，完全不碰 annot 对象），验收靠 build 自报 + `check_spec.py` + 逐页像素比对。
- **不能用 md5 判断「内容有没有变」**：PyMuPDF 每次 `save` 都写新的 /ID，重建同样内容 md5 也必然不同。要比内容就用**逐页 `get_text()` + 逐页 72dpi 像素**（实测重建后这两项可做到 0 页差异，字节数也完全相同）。
- **pdf2zh 服务端环境里有个野生的旧版 `argparse.py`**：`<服务端>\env\Lib\site-packages\argparse.py`（101 KB，没有 `BooleanOptionalAction`）。正常跑没事，但**任何把 `site-packages` 插到 `sys.path` 前面的代码或 PYTHONPATH 都会让 `babeldoc`/`configargparse` 直接崩**：`AttributeError: module 'argparse' has no attribute 'BooleanOptionalAction'`。那是用户的服务端环境，**不要删**；自己写探测脚本时别去改 `sys.path` 顺序。
- **附件列表会静默截断**：Zotero 本地 API 默认一页 100 条，旧 `pipeline.py lib` 只取 100/200 条。现在 `get_all()` 会按响应头 `Total-Results` 自动翻页（上限 5000），别再用固定条数的写法。
- **`work\` 根目录已经清理过一轮**（2026-11-22）：48 个一次性脚本 → `work\_archive\`、废弃中间产物 → `work\_archive\junk\`、6 个陈旧/损坏的 spec → `work\_archive\specs\`，档案说明见 `work\_archive\README.md`。**清理安全性已用 import 扫描验证**（除一起归档的 `_bench_reasoning.py`/`_bench_revise.py` 外，没有任何脚本 import 被归档的模块）。留在核心目录的辅助脚本只有三个：`_scan_untranslated.py`（§9 要求与 qa 双查）、`_bench_models.py`（§0.1 的可复跑证据）、`_bench_revise_v2.py`（§0.2 的可复跑证据）。跑正式流程只用 §2 表里列出的脚本；`_fix_tmp\`、`_audit_tmp\`、`_archive\` 都别在交付时删（是回归与审计证据），两份真 spec（`spec_gu2d_fast_v2.json` / `spec_gu2d_deep_v2.json`）更不能删。
- **Node 版 pdf.js 只能验文本层**：node-canvas 画不出文字（无 `document.fonts`），@napi-rs/canvas 遇到外来 `globalThis.Path2D` 会整页空白甚至段错误。要复现阅读器渲染只能用真浏览器。
- **`run_translate.py` 必须用服务端 `env\python.exe` 跑**（本机 Python 没有 pdf2zh_next）；`pipeline.py translate` 已自动处理。
- **表内文字**：`deep` 档已默认开 `--translate-table-text`（表头直接是「精确解 / 本文解 / 相对误差」）；**只有 `fast` 档仍是英文表头**（pdf2zh_next 该开关是 experimental、默认关）。fast 若也想要中文表头，把 job 里 `table_text` 设 true，或用 `patch_deep_text.py` 就地补译（Gu 实测补 3 段散文 + 7 个表头单元格，逐页像素差只落在这些矩形内）。
- **额度耗尽会让段落静默退回英文（实测）**：pdf2zh 对失败段落保留原文并打 403 `insufficient_user_quota`（不中断任务）。Gu 2022 用旧 pro 配置跑时 409 段里 **55 段回退**。→ 跑完必须 `qa_translate.py`（看「整行英文」）+ `_scan_untranslated.py`（逐行拉丁占比）双查，再用 `patch_deep_text.py` 补。
- **换译文后锚点必然大面积失效**：deep 译文的措辞与 fast 不同，直接把 fast 的 spec 套上去实测 12 missed / 48 weak。**先 `reanchor.py` 批量重挂，再手改剩下几条**（手改时优先选「独占一行的完整分句」——跨行的短语只会标到第一行）。
- **修订档写回的两个副作用（见 §0.2 第 5、6 条）**：① 改写段里的普通空格变成 `U+00A0`（`61 × 7` → `61\xa0×\xa07`）→ 任何精确子串比对/锚点搜索必须先归一化空白，否则会误判「数字丢了」；② 改写块的抹字框会吃掉相邻行的上下标小字形（实测全篇 25 处、21 处文本层也找不到，越界像素仅 27 个抗锯齿点、整篇字符数反增 55），**已试过把抹字框改成逐行返回，无效**，属未解机制——公式密集论文修订后要抽查公式页。
- **控制台编码**：看中文要 `$env:PYTHONIOENCODING='utf-8'; python -X utf8`。

## 10. 性能（用户反复问过）

- Zotero 阅读器内核就是 **pdf.js**，不能换引擎、没有多线程/GPU 开关。
- **侧栏「缩略图」标签是最大一块可省开销**：实测 31 页成品带缩略图 ≈ 6.7–7.8 s，关掉侧栏/切到批注标签 ≈ 1.1 s。让用户关掉侧栏。
- 重页来自**出版商原版矢量图**（Raissi 源 p9 内容流 4.9 MB；成品第 14 页 310,361 个算子，占全书 42%）。pdf2zh 与加宽/批注都不是原因。想快就用外部阅读器打开。
- 可选加速：`spec['raster_pages']=[9]`（栅格化重页 + 不可见文字层）——**改变画面精度，本用户明确要求不要用**。

## 11. 成本

- fast 翻译 ≈ **1.2–1.5 万 tokens/页**；Raissi 补译 12 页实测 141,024 tokens。
- deep 翻译 ≈ **2.9 万 tokens/页、约 70 s/页**（v2 配置实测：源页 5–6 两页 WALL 164.0 s / Time Cost 141.32 s / 57,482 tokens = 28,741 tokens/页、70.7 s/页，Fallback 0）。**12 页整篇 ≈ 15 分钟 / 35 万 tokens**——这就是用户要的「20 分钟左右」。另外多出的时间是**批注与详解页写作**（LLM 逐页读原文 + 写 spec），12 页大约再花 10–20 分钟，端到端落在 30 分钟内。
- 历史数据（**旧 pro 配置**，已弃用，仅供对照）：单页 235 s / 2.9 万 tokens（Main 14,895 + 术语提取 13,979）；整篇 462,472 tokens / 2,925 s ≈ 38.5k tokens/页、4 分钟/页。省时的关键三条见 §0.1（关术语抽取、开表内翻译、reasoning 降级）。
- 批注写作：fast 每页 6–10 条约 2–3 万 tokens/篇；deep 因要读辅材 + 四遍协议，大约 1.5–2 倍。
- **revise 修订档**（§0.2）：Gu 12 页整篇实测 `prompt 125,752 + completion 167,711` ≈ **29.3 万 tokens（约 2.4 万/页）**、LLM 537 s / 端到端 1395.6 s——约为整篇深度重译（462,472 tokens / 2,925 s）的 **1/5**。`--reuse-report` 重排版 **零 token**（实测 64.7 s）。反向「深度版→快速版」字数会变少（3 页试跑 3168→2785）。
- 余额不足时 pdf2zh 会把失败段落**降级保留英文**并打 403 `insufficient_user_quota` —— 跑完必须 `qa_translate.py` 抽查（它的「英文残留」检测就是干这个的）。

## 12. 新会话开场白（告诉用户这样问）

> 用 zotero-baihua 把《<文献标题>》做成**深度版**详解版并挂回 Zotero。

不说档位时默认 **fast**；要省钱就说「快速版」，要精读就说「深度版」。其余信息（条目、附件、脚本）用 `pipeline.py lib` 自己找；用户只需在必要时点一次 Zotero 授权框。

**已经做过一版、想再要另一版**（这样最省，不用重译）：

> 用 zotero-baihua 把上次那篇《<文献标题>》的**快速版升级成深度版**（或：把深度版再出一份省钱快速版）。

对应动作就是 §0.2 的修订档：拿已有的中文 mono 当底稿，只让模型改该改的，再重建成品挂回去。**注意成本**：修订只省「翻译」这一头，批注与详解页仍要按目标档位重写，所以 deep 的那部分开销照付。
