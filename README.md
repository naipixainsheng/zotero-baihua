# zotero-baihua

把外文文献做成**能在 Zotero 里读的中文精读本**：左侧中文正文（pdf2zh 译）+ 右侧大白话重点批注栏 + 正文后按节插入的大白话详解页，成品作为子附件自动挂回 Zotero 条目。

> 批注与详解页需要 LLM 读懂全文再重写，PDF2zh 插件本身不提供，所以这部分由脚本 + 你自己的 LLM 网关完成。

## 三档位

| 档位 | 做什么 | 时间 / 成本 | 什么时候用 |
|---|---|---|---|
| **fast** 省钱快速版 | 直接翻译，一次成稿，不翻表内文字 | ≈1.2–1.5 万 tokens/页，全流程 30–60 分钟 | 扫读、批量处理、省钱 |
| **deep** 深度版 | 学术翻译提示词 + 翻表内文字 + 翻译质检返工 + 四遍深度精读协议 + 首目录页 | 实测 ≈2.9 万 tokens/页、约 70 s/页，12 页 ≈15 分钟 | 要精读、要引用、数字/术语不能错 |
| **revise** 修订档 | 不重译：拿已有中文 mono 与英文原文逐段配对，只让模型改该改的段 | 约为重译的 1/5 花费 | 已有快速版想要深度版（或反过来） |

深度版附件名带「（深度版）」，快速版不带，两版可同时挂在同一父条目下。

## 环境要求

- **Windows**（脚本按 Windows 路径与编码写）
- **Zotero 10** 正在运行，且「设置 → 高级」里勾选了本地 API（`127.0.0.1:23119`）
- **Python 3.12** + `pymupdf` 1.28.2（build / qa / deepnote 用）
- **pdf2zh 服务端**（[pdf2zh-next](https://github.com/Byaidu/PDFMathTranslate) + BabelDOC）及其独立解释器
- 一个**可用的 LLM 网关 key**（配在 Zotero 的 PDF2zh 插件设置里，脚本会自动从 `prefs.js` 读）

### 需要你填写的地方

仓库里所有本机路径都已替换成占位符，跑之前按你的实际环境配置：

| 环境变量 | 用途 |
|---|---|
| `PDF2ZH_PYTHON` | 直接指向服务端解释器 `...\PDF_Translator\env\python.exe` |
| `PDF2ZH_HOME` | 或指向服务端根目录，自动取 `env\python.exe` |
| `ZOTERO_SERVER_ID` | Zotero 本地写接口需要的 `Zotero-Server-ID` 头 |

或直接在 `SKILL.md` / `操作说明.md` 里把 `<...>` 占位符换成你的真实路径。

## 快速开始

```powershell
# 0) 装依赖
pip install pymupdf

# 1) 看文库：列出 Zotero 顶层文献与它们的 PDF 附件
python pipeline.py lib

# 2) 翻译（job.json 里写 "mode": "deep" 或 "fast"）
python pipeline.py translate job.json

# 3) 导出每页文本（写批注锚点前必做）
python pipeline.py text <mono.pdf> 1-22 txt

# 4) 生成规格骨架 → 填批注 → 出成品
python pipeline.py new <mono.pdf> 成品.pdf 1-22
python pipeline.py build spec_xxx.json

# 5) 验收（页数/页宽/批注数/正文逐像素/详解页溢出）
python pipeline.py verify spec_xxx.json

# 6) 挂回 Zotero
python pipeline.py attach <父条目key> <成品.pdf> <标题>
```

深度版完整流程还要串上 `qa_translate.py`（翻译质检）和 `deepnote.py`（精读辅材），详见 `SKILL.md` 与 `操作说明.md`。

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
| `patch_deep_text.py` | 就地补译漏翻段落与表头 |
| `verify.py` / `check_spec.py` | 成品验收与规格自检 |
| `reanchor.py` / `fixanchor.py` | 批注锚点修正 |
| `sections.py` / `dump_text.py` / `make_deep_spec.py` | 分节解析 / 文本导出 / 深度规格生成 |
| `run_tests.py` | 回归测试 |

## 已知的坑

`SKILL.md` §9 记录了全部实测过的缺陷，其中几条最容易踩：

- pdf2zh 排版中文时把空格写成 **U+0001 / U+0003** 控制符（字形是空白，视觉正常，但复制/搜索会坏），用 `fix_text_layer.py` 修
- pdf2zh 有时**整段丢掉末页**，`qa_translate.py` 报 `page_truncated`，处置办法是只重译该页再 `merge.py` 合回
- 额度耗尽是**静默**的：失败段落保留英文不中断任务，跑完必须 `qa_translate.py` + 逐行拉丁占比双查
- 成品 PDF 上**不要用 `page.annots()`**（PyMuPDF 1.28 可能段错误），一律用 `util.count_annots()`
- **不能用 md5 判断内容有没有变**（PyMuPDF 每次 save 都写新 /ID），要比内容就逐页 `get_text()` + 逐页像素

## 许可

未指定。作者保留权利，使用前请联系。
