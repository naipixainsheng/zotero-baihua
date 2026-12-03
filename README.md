# zotero-baihua

把外文文献做成**能在 Zotero 里读的中文精读本**：左侧中文正文（pdf2zh 译）+ 右侧大白话重点批注栏 + 正文后按节插入的大白话详解页，成品作为子附件自动挂回 Zotero 条目。

> 批注与详解页需要 LLM 读懂全文再重写，PDF2zh 插件本身不提供，所以这部分由脚本 + 你自己的 LLM 网关完成。

## 这套脚本分两半，只有后一半需要额外环境

| 部分 | 需要什么 | 能不能单独跑 |
|---|---|---|
| `build` / `verify` / `qa` / `deep` / `revise` / `fixtext` / `merge` / `text` / `scout` | Python 3.12 + `pymupdf` + `numpy` | ✅ 能，不需要 Zotero、不需要联网 |
| `lib` / `attach` | Zotero 正在运行 + 本地 API 已打开 | 需要 Zotero |
| `translate` | 额外的 pdf2zh 服务端环境 + 一个 LLM 网关 key | 需要额外装（见下） |

`python run_tests.py` 是零依赖自测，**77+ 条断言可在没装任何东西的环境下跑完**，用来确认脚本本身没坏。

## 三档位

| 档位 | 做什么 | 时间 / 成本 | 什么时候用 |
|---|---|---|---|
| **fast** 省钱快速版 | 直接翻译，一次成稿，不翻表内文字 | ≈1.2–1.5 万 tokens/页，全流程 30–60 分钟 | 扫读、批量处理、省钱 |
| **deep** 深度版 | 学术翻译提示词 + 翻表内文字 + 翻译质检返工 + 四遍深度精读协议 + 首目录页 | 实测 ≈2.9 万 tokens/页、约 70 s/页，12 页 ≈15 分钟 | 要精读、要引用、数字/术语不能错 |
| **revise** 修订档 | 不重译：拿已有中文 mono 与英文原文逐段配对，只让模型改该改的段 | 约为重译的 1/5 花费 | 已有快速版想要深度版（或反过来） |

深度版附件名带「（深度版）」，快速版不带，两版可同时挂在同一父条目下。

---

# 从零装起来（照着做）

## 第 0 步：Python

Python **3.12**（3.10–3.13 理论可行，但只在 3.12 上实测过）。

```powershell
pip install -r requirements.txt
```

装完自检：

```powershell
python run_tests.py          # 应输出「结果：N/N 全部通过」
python pipeline.py --help    # 应列出 12 个子命令
```

这一步成功 = 本仓库的 PDF 处理部分已经可用了。

## 第 1 步：Zotero 与本地 API

1. 装 Zotero，启动它，保持运行
2. **设置 → 高级 → 勾选「允许此计算机上的其他应用程序与 Zotero 通信」**
3. 验证：浏览器打开 <http://127.0.0.1:23119/api/users/0/items?limit=1> 应该返回 JSON

```powershell
python pipeline.py lib       # 列出你的文献库；连不上会明确告诉你
```

## 第 2 步：pdf2zh 服务端（只有 `translate` 需要）

本仓库**不包含** pdf2zh 翻译引擎，调用的是社区项目 [zotero-pdf2zh](https://github.com/guaguastandup/zotero-pdf2zh) 的 Server：

```powershell
# 下载 server.zip 解压，进入含 server.py 的目录
$env:UV_DEFAULT_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"
uv run --python 3.12 --with-requirements requirements.txt server.py
```

也可以在 Zotero 里装它的配套插件，插件默认连接 `127.0.0.1:8890`。

装好后，告诉本仓库这个环境在哪：

```powershell
$env:PDF2ZH_PYTHON = "C:\path\to\PDF_Translator\env\python.exe"
# 或者指向目录，脚本自己接 env\python.exe
$env:PDF2ZH_HOME   = "C:\path\to\PDF_Translator"
```

不设这两个变量时，`translate` 会退回用当前解释器，并在解释器里找不到 `pdf2zh_next` 时报 `ModuleNotFoundError`。

## 第 3 步：LLM 网关 key

脚本**不会**读你自己的配置文件，它从 Zotero 的 PDF2zh 插件设置里读：

- 插件设置 → 「LLM API 配置管理」→ 新增一条（填 base_url / api_key / model）→ **勾选「激活此配置」**
- 脚本会自动在 `%APPDATA%\Zotero\Zotero\Profiles\*\prefs.js` 里找带 `extensions.zotero.pdf2zh.llmApis` 的那个 profile，取 `activate: true` 那条

也可以绕过 prefs，直接在 `job.json` 里写 `base_url` / `api_key`（见第 4 步）。

> ⚠️ 若 `base_url` 命中 `api.deepseek.com` / `api.ginka.asia` 这类**按量计费**网关，必须在 job.json 里再加 `"i_agree_to_pay": true`，否则脚本拒绝执行。这是防止「拿到 job 文件就能替你花钱」的闸门，请勿随手打开。

## 第 4 步：翻译一本

```powershell
copy job.example.json job.json
notepad job.json      # 改 src（源 PDF）和 out_dir（输出目录），其余保持默认
python pipeline.py translate job.json
```

关键字段（完整说明见 `job.example.json` 里的 `_` 开头注释键，脚本会忽略它们）：

| 键 | 说明 |
|---|---|
| `src` | **必填**，源 PDF 路径 |
| `out_dir` | **必填**，输出目录 |
| `mode` | `fast`（默认）/ `deep` |
| `pages` | 可选，只译部分页，如 `"2-3,7"` |
| `no_dual` | 默认 `true`，不生双语对照版 |

产物在 `out_dir` 里：`*.no_watermark.mono.pdf`（纯中文）与 `*.no_watermark.dual.pdf`（双语，`no_dual` 为 true 时不生成）。

## 第 5 步：后处理与挂回

```powershell
python pipeline.py text  <mono.pdf> 1-22 txt      # 导出每页文本（写批注锚点前必做）
python pipeline.py new   <mono.pdf> 成品.pdf 1-22 # 生成规格骨架 spec_*.json
python pipeline.py build spec_xxx.json            # 填完批注后出成品
python pipeline.py verify spec_xxx.json           # 验收：页数/页宽/批注数/逐像素/详解页溢出
python pipeline.py attach <父条目key> 成品.pdf <标题>   # 挂回 Zotero
```

`attach` 第一次运行会在**发现弹框**里等你点「始终允许」，之后把 key 缓存到脚本同目录的 `zotero_auth.json`（已在 `.gitignore` 里）。

`ZOTERO_SERVER_ID` 环境变量对应请求头 `Zotero-Server-ID`；本地单机接入一般留空，但**未在所有 Zotero 版本上验证过**——如果 `attach` 返回 4xx，先试着设成你 Zotero「关于」页里的 Server ID。

深度版完整流程还要串上 `qa_translate.py`（翻译质检）和 `deepnote.py`（精读辅材），详见 `SKILL.md` 与 `操作说明.md`。

---

## 脚本清单

| 脚本 | 作用 |
|---|---|
| `pipeline.py` | 总入口：`lib / scout / text / new / build / verify / attach / translate / qa / deep / fixtext / revise` |
| `util.py` | 公共工具（接口冻结：只许用、不许改） |
| `run_translate.py` | 调 pdf2zh_next，key 走环境变量 `PDF2ZH_OPENAI_API_KEY` |
| `qa_translate.py` | 翻译质检：控制符 / 占位符 / 英文残留 / 丢数字 / 末页截断 |
| `build.py` | 出成品：加宽 + 右栏 + PDF 批注 + 详解页 |
| `deepnote.py` | 精读辅材：结构地图 / 公式清单 / 表格数据 / 图表清单 / 术语表 / 候选锚点 |
| `revise_pdf.py` | 修订档：英文段与中文段配对后让模型改，写回 PDF 原位置 |
| `attach_zotero.py` | 通过 Zotero 本地 API 上传 / 替换附件 |
| `fix_text_layer.py` | 修 pdf2zh 写坏 ToUnicode 留下的 U+0001 / U+0003 控制符空格 |
| `merge.py` / `merge_spec_parts.py` | 按页拼接 / 拆分规格 |
| `patch_deep_text.py` | 就地补译漏翻段落与表头（内置补丁清单是某篇论文专用的，换论文必须另给 `--patches`） |
| `verify.py` / `check_spec.py` | 成品验收与规格自检 |
| `reanchor.py` / `fixanchor.py` | 批注锚点修正 |
| `sections.py` / `dump_text.py` / `make_deep_spec.py` | 分节解析 / 文本导出 / 深度规格生成 |
| `_scan_untranslated.py` | 逐行拉丁占比扫描，找「整段还是英文」的漏翻（`qa_translate.py` 的补充双查） |
| `_bench_models.py` / `_bench_revise_v2.py` | 模型与修订策略的对比实验脚本（SKILL.md §0.1/§0.2 引用），需自己的网关 key |
| `run_tests.py` | 回归测试（零依赖，`--fast` 跳过端到端那组） |

## 验证到哪一步

| 项 | 状态 |
|---|---|
| `python run_tests.py` | ✅ 实测全通过（含一条反向验证：改坏代码会让断言变红） |
| `python pipeline.py --help` | ✅ 12 个子命令正常 |
| PDF 处理链路（build / verify / qa / deep / revise） | ✅ 已在真实论文上产出成品 |
| `translate` | ⚠️ 需要你自己装 pdf2zh 服务端与网关，本仓库不自带 |
| `attach` | ⚠️ 需要 Zotero 运行；`ZOTERO_SERVER_ID` 留空的情形未跨版本验证 |

## 已知的坑

`SKILL.md` §9 记录了全部实测过的缺陷，其中几条最容易踩：

- pdf2zh 排版中文时把空格写成 **U+0001 / U+0003** 控制符（字形是空白，视觉正常，但复制/搜索会坏），用 `fix_text_layer.py` 修
- pdf2zh 有时**整段丢掉末页**，`qa_translate.py` 报 `page_truncated`，处置办法是只重译该页再 `merge.py` 合回
- 额度耗尽是**静默**的：失败段落保留英文不中断任务，跑完必须 `qa_translate.py` + `_scan_untranslated.py` 双查
- 成品 PDF 上**不要用 `page.annots()`**（PyMuPDF 1.28 可能段错误），一律用 `util.count_annots()`
- **不能用 md5 判断内容有没有变**（PyMuPDF 每次 save 都写新 /ID），要比内容就逐页 `get_text()` + 逐页像素

## 许可

未指定。作者保留权利，使用前请联系。
