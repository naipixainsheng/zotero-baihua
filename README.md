# zotero-baihua

把外文文献做成**能在 Zotero 里读的中文精读本**：左边是中文正文，右边一栏是大白话重点批注，正文后按节插入大白话详解页，成品自动挂回 Zotero 条目。

> 一句话概括它多出来的那部分：pdf2zh 只负责「把英文换成中文」，**读懂了再讲给你听**这件事它不做。右栏批注和详解页是这些脚本让 LLM 读完全文后写的。

---

## 桌面版：Windows 图形工具箱（v1.0.0 排队版）

不想敲命令？可以直接下载 Windows 单文件版工具箱。它把下面的命令行流水线包成了一个窗口：选模型、选深度版 / 简约版、选论文、看进度、自动挂回 Zotero，全程点按钮完成。

**[下载 v1.0.0 Release](https://github.com/naipixainsheng/zotero-baihua/releases/tag/v1.0.0)** · [使用说明](desktop/使用说明.md) · [桌面版源码](desktop/)

### 这版能做什么

- **模型选择**：沿用 DSH 风格的模型选择器（分组、搜索、不可用模型标灰），不显示视觉模型；WorkBuddy 国内版 / 国际版会自动读取本机 DSH 登录态并续期，不需要手填 Key。
- **深度版 / 简约版**：一键切换，选择自动记住。
- **Zotero 联动**：可以直接选本地 PDF，也可以从 Zotero 文献里选；翻译完成后自动挂回同一个 Zotero 条目。
- **翻译队列**：边跑边改设置、继续「加入排队」；等待项可以上移 / 下移 / 移除，支持暂停 / 继续、失败自动暂停、查看本次运行历史日志。

### Release 里下载什么

| 文件 | 说明 |
|---|---|
| `Zotero白话翻译工具箱.exe` | Windows 单文件程序，不需要手动开命令行窗口 |
| `使用说明.md` | 界面各项功能、排队规则、输出文件和重新打包方法 |

### 运行前要知道

- **仅支持 Windows**。首次运行如果被 SmartScreen 拦下，请先核对 Release 页里的 SHA256 校验值。
- **翻译引擎仍调用本机已有的管线**：EXE 内含界面、本地服务、模型目录、Zotero 接口和批注 / 详解页代码，但翻译这一环默认调用本机 `F:\2026_10PDFtranslate\大白话批注\work` 里的脚本和 `F:\2026_10PDFtranslate\PDF\PDF_Translator\env\python.exe`。换到另一台电脑，需要先按下面的说明装好命令行流水线，再改 `desktop/app.py` 里的 `DEFAULT_WORK`、`DEFAULT_TRANSLATE_PYTHON`、`DEFAULT_OUTPUT` 后重新打包（或在界面里改路径）。
- **WorkBuddy 自动接入**依赖本机 Node.js、DSH 的 `dsh-connect-workbuddy` 插件和已登录的国内版 / 国际版账号；没有 DSH 时仍可使用普通 OpenAI 兼容接口。
- **Zotero 自动挂回**需要打开 Zotero 桌面版。

> 下面的安装和使用说明是**命令行流水线**的完整文档；桌面版是它的图形化封装，源码在 [`desktop/`](desktop/)，细节见 [桌面版使用说明](desktop/使用说明.md)。

---

## 效果预览

下面是真实产物《Raissi 2019, PINN 奠基论文》深度版的截图 —— **32 页，184 条右栏批注，10 页详解页**。

**① 成品首页** —— 左中文正文、右重点批注，颜色区分术语 / 重点 / 易错：

![成品首页](docs/preview-1-first-page.png)

**② 正文页与右栏批注** —— 正文里高亮的点，右边逐条展开讲：

![正文页与右栏批注](docs/preview-2-annotated.png)

**③ 详解页** —— 插在每节之后，用大白话把这一节到底在干嘛、为什么这么写、代价是什么讲透：

![详解页](docs/preview-3-detail.png)

**④ 全文批判页** —— 最后一页不是总结，是批判：这篇论文能走多远、哪里没做、想复现按什么顺序做：

![全文批判页](docs/preview-4-critique.png)

---

## 这套脚本分三档，装起来难度完全不同

先看清楚你要用到哪一档，再决定装到哪一步 —— **很多人只需要第 0 步**。

| 你想做什么 | 需要装什么 | 装起来多难 |
|---|---|---|
| 只用脚本处理**已有的**中文/英文 PDF（`build` / `verify` / `qa` / `deep` / `revise` / `fixtext` / `text` / `scout`） | Python + 两个 pip 包 | ⭐ 5 分钟，不用 Zotero、不用联网 |
| 让它把成品**挂回 Zotero**（`lib` / `attach`） | 上面这些 + 装好并**开着** Zotero | ⭐⭐ 再加 5 分钟 |
| 让它**从英文 PDF 一路翻到中文成品**（`translate`） | 上面全部 + pdf2zh 服务端 + 一个 LLM 网关 key（要花钱） | ⭐⭐⭐ 这一步最麻烦，见「第 2 步」 |

## 三档位（翻译模式的区别）

| 档位 | 做什么 | 时间 / 成本 | 什么时候用 |
|---|---|---|---|
| **fast** 省钱快速版 | 直接翻译，一次成稿，不翻表内文字 | ≈1.2–1.5 万 tokens/页，全流程 30–60 分钟 | 扫读、批量处理、省钱 |
| **deep** 深度版 | 学术翻译提示词 + 翻表内文字 + 翻译质检返工 + 四遍深度精读协议 + 首目录页 | 实测 ≈2.9 万 tokens/页、约 70 s/页，12 页 ≈15 分钟 | 要精读、要引用、数字/术语不能错 |
| **revise** 修订档 | 不重译：拿已有中文 mono 与英文原文逐段配对，只让模型改该改的段 | 约为重译的 1/5 花费 | 已有快速版想要深度版（或反过来） |

深度版附件名带「（深度版）」，快速版不带，两版可同时挂在同一父条目下 —— 上面预览图那种效果就是 deep 档。

---

# 从零装起来

> 下面每一步都给了「怎么验证这步成了」。**卡住就停在当前这步，不要往下走** —— 后一步依赖前一步，越级只会拿到一堆看不懂的报错。

## 第 0 步：装 Python 和相关包（必做，5 分钟）

**要什么**：Python **3.12**（3.10–3.13 理论可行，但只在 3.12 上实测过）。

不确定自己有没有？在 PowerShell 里敲：

```powershell
python --version
```

回 `Python 3.12.x` 就对了。没有的话去 <https://www.python.org/downloads/> 下载，**安装时记得勾选 "Add python.exe to PATH"**（不勾的话后面所有 `python` 命令都会说「找不到」）。

然后在本仓库目录里装依赖：

```powershell
pip install -r requirements.txt
```

（`requirements.txt` 里只有 `pymupdf` / `numpy` / `pypdf` 三个，装起来很快。国内慢的话加个镜像：`pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple`）

**验证这一步成了**：

```powershell
python run_tests.py
```

期望最后两行是：

```
结果：79/79 全部通过
========================================================
```

> 如果看到 `[SKIP] 缺样本文件 gu2d_mono.pdf，端到端冒烟跳过` —— **这是正常的**，仓库没带那个 12 页的样本 PDF。剩下 78 条照样能跑，说明脚本本身没坏。
>
> 顺带一提：`run_tests.py` 虽然标称零依赖，但里面几个用例会 `import qa_translate` / `fix_text_layer`，而它们要 `pymupdf`。所以 **pip 这一步跳过直接跑测试会大面积变红**，不是脚本坏了。

到这一步为止，**脚本处理 PDF 的能力已经能用了**，不装 Zotero 也能跑 `build` / `verify` / `qa` / `deep` / `revise`。

## 第 1 步：装 Zotero 并打开本地 API（用 `lib` / `attach` 才需要）

**要什么**：Zotero 客户端（[下载](https://www.zotero.org/download/)），**并且要一直开着**。这些脚本不带数据库，它们靠 Zotero 自己的本地 HTTP 接口读写你已有的文献库。

要做的只有三件：

1. 装好 Zotero，**启动它，别关**
2. 打开 **设置 → 高级**，勾选 **「允许此计算机上的其他应用程序与 Zotero 通信」**（Zotero 7 之前叫「允许其他应用程序与 Zotero 通信」）
3. 保持勾选，重启 Zotero 让它生效

**验证这一步成了**：把下面这个地址粘到浏览器地址栏

```
http://127.0.0.1:23119/api/users/0/items?limit=1
```

- 返回一坨 JSON（哪怕只有一个 `[]`）→ ✅ 成功
- 浏览器显示「无法访问此网站」/「拒绝连接」→ ❌ 十有八九是 Zotero 没开，或者第 2 步的勾没打上

命令行验证也行：

```powershell
python pipeline.py lib
```

会把你文献库里最顶层的文献列出来。连不上时它会明确说 `错误：连不上 Zotero 本地 API（http://127.0.0.1:23119/api/users/0）…请确认 Zotero 已启动，并在「设置 → 高级」里勾选本地 API。` —— 看到这句就回去检查上面三件事。

## 第 2 步：装 pdf2zh 服务端（**只有 `translate` 需要**，最麻烦的一步）

**先说清楚为什么麻烦**：翻译引擎 pdf2zh 不是本仓库的东西，也不是一个 `pip install` 就能用 —— 它要配套的服务端、专用的 Python 环境、以及一个能调 LLM 的 key。**如果你已经有别人翻好的中文 PDF，这一步整个可以跳过**，直接从第 4 步开始。

1. 去 <https://github.com/guaguastandup/zotero-pdf2zh> 下载 `server.zip` 并解压
2. 进到解压出来、含 `server.py` 的那一层目录
3. 装 [uv](https://docs.astral.sh/uv/)（一个 Python 环境管理器，服务端用它跑）：`pip install uv`
4. 启动服务端：

```powershell
# 国内网络慢可以加这一行换镜像源
$env:UV_DEFAULT_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"

uv run --python 3.12 --with-requirements requirements.txt server.py
```

第一次跑会下载一堆包，等几分钟是正常的。跑起来后**这个窗口别关**，它就是这个「翻译服务」。

> 服务端默认监听 **8890** 端口（`http://127.0.0.1:8890`）。注意它和第 1 步 Zotero 的 **23119** 是两个不同的端口，别混。

**然后告诉本仓库这个环境的 Python 在哪**（两种写法选一种）：

```powershell
# 写法 A：直接指到解释器
$env:PDF2ZH_PYTHON = "C:\...\PDF_Translator\env\python.exe"

# 写法 B：指到服务端根目录，脚本自己拼 env\python.exe
$env:PDF2ZH_HOME = "C:\...\PDF_Translator"
```

> ⚠️ 这两个是**环境变量，只对当前这个 PowerShell 窗口有效**，关掉窗口就没了。想永久生效用 `setx PDF2ZH_PYTHON "C:\...\python.exe"`，然后**重开一个窗口**。

不设会怎样？`translate` 会退回用你本机的 Python，然后因为本机没装 `pdf2zh_next` 而报 `ModuleNotFoundError: No module named 'pdf2zh_next'`，并在前面先警告一句 `找不到服务端解释器 … 改用本机 Python；本机没装 pdf2zh_next，这一条大概率会失败`。

**验证这一步成了**：

```powershell
# 把路径换成你实际的
& "C:\...\PDF_Translator\env\python.exe" -c "from pdf2zh_next.main import cli; print('OK')"
```

回 `OK` 就对了。

## 第 3 步：配 LLM 网关 key（`translate` 才需要，要花钱）

**脚本不会去读你自己的 API key 文件**。它从 **Zotero 里 PDF2zh 插件的设置**读 —— 这样 key 只存一份，插件用、脚本也用。

1. 在 Zotero 里装 pdf2zh 的配套插件（就是第 2 步那个项目给的 `.xpi`）
2. 插件设置 → **「LLM API 配置管理」** → 新增一条，填三样：base_url（接口地址）、api_key、model（模型名）
3. **勾上「激活此配置」** ← 这一步最容易漏，不勾脚本就找不到
4. 顶部「翻译服务」下拉里选中它

**它怎么找到的**：脚本会在 `%APPDATA%\Zotero\Zotero\Profiles\*\prefs.js` 里，找那个含 `extensions.zotero.pdf2zh.llmApis` 的配置，取里面 `activate: true` 的那一条。

**嫌麻烦的替代方案**：不装插件也行，直接在 `job.json` 里写 `base_url` / `api_key`（见第 4 步）。但要注意下面这条：

> ⚠️ **扣费闸门**：如果 `base_url` 指向 `api.deepseek.com` / `api.ginka.asia` 这类**按量计费**的网关，脚本会拒绝执行，除非你在 `job.json` 里再加一行 `"i_agree_to_pay": true`。
>
> 这不是刁难 —— 是防止「任何拿到你 job 文件的人（或子任务）都能替你花钱」。走插件那条路时，钱是你在插件界面里自己点同意花的；写进 job 就不经过任何人工确认了，所以要多按一次手印。

**验证这一步成了**：这步没法单独验证，跑第 4 步时开头会打印

```
[run_translate] gateway = http://你的网关地址
```

打出来了就说明读到了。

## 第 4 步：翻译一本（`translate`）

`job.json` 就是「这次翻译的参数单」。仓库里给了带注释的模板：

```powershell
copy job.example.json job.json
notepad job.json
```

**最少只要改两行**：

```json
"src":     "C:\\我的文献\\paper.pdf",
"out_dir": "C:\\我的文献\\output",
```

> 注意 Windows 路径在 JSON 里**反斜杠要写两个**（`\\`）。懒得转义就用正斜杠 `C:/我的文献/paper.pdf`，Python 一样认。

其余字段基本不用动。想了解就翻 `job.example.json`，里面每个字段都有 `_` 开头的注释键（脚本会忽略 `_` 开头的键，它们纯粹是给人看的）。

几个常用的：

| 键 | 说明 | 默认 |
|---|---|---|
| `mode` | `fast` 省钱版 / `deep` 深度版 | `fast` |
| `pages` | 只译部分页，如 `"2-3,7"`；空 = 全书 | 空 |
| `no_dual` | `true` = 只出中文版，不出双语对照版 | `true` |

然后跑：

```powershell
python pipeline.py translate job.json
```

**验证这一步成了**：`out_dir` 里会出现

- `xxx.no_watermark.mono.pdf` —— 纯中文版（后面所有后处理都基于它）
- `xxx.no_watermark.dual.pdf` —— 双语对照版（`no_dual` 为 `true` 时不生成）

> 💡 **跑完别急着用**。pdf2zh 有个坑：额度用光时它**不报错**，失败的那几段保留英文就交差了，退出码还是 0。所以翻完一定要先跑第 5 步的质检。

## 第 5 步：后处理、出成品、挂回 Zotero

有了中文 mono PDF 之后，剩下是这套脚本真正的价值所在。

```powershell
# ① 先质检：控制符 / 英文残留 / 丢数字 / 末页截断
python pipeline.py qa <mono.pdf>

# ② 导出每页文本 —— 写批注锚点之前必做，不然不知道批注该钉在哪
python pipeline.py text <mono.pdf> 1-22 txt

# ③ 生成规格骨架（按页列出待填的批注位）
python pipeline.py new <mono.pdf> 成品.pdf 1-22

# ④ 填好骨架里的批注 → 出成品
python pipeline.py build spec_xxx.json

# ⑤ 验收：页数 / 页宽 / 批注数 / 正文逐像素 / 详解页有没有溢出
python pipeline.py verify spec_xxx.json

# ⑥ 挂回 Zotero
python pipeline.py attach <父条目key> 成品.pdf <附件标题>
```

几个说明：

- **`new` 那条的三个参数**是 `源PDF` `成品PDF` `页码范围`，位置不能换
- **`attach` 第一次运行**会在 Zotero 里弹一个「发现」对话框问你要不要授权，点 **「始终允许」**；之后它把 key 缓存到脚本同目录的 `zotero_auth.json`（已在 `.gitignore` 里，不会传上 GitHub）
- **`attach` 报 4xx** 的话，试试设环境变量 `ZOTERO_SERVER_ID` 成你 Zotero「关于」页里的 Server ID。这个值我**没能在所有 Zotero 版本上验证过**，本地单机接入一般是留空的
- 深度版还要串上 `qa_translate.py`（翻译质检）和 `deepnote.py`（生成精读辅材），完整流程见 `SKILL.md` 与 `操作说明.md`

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
| `_scan_untranslated.py` | 逐行拉丁占比扫描，找「整段还是英文」的漏翻 |
| `_bench_models.py` / `_bench_revise_v2.py` | 模型与修订策略的对比实验脚本（SKILL.md §0.1/§0.2 引用），需自己的网关 key |
| `run_tests.py` | 回归测试（`--fast` 跳过端到端那组） |

## 验证到哪一步

**我实测过的：**

| 项 | 状态 |
|---|---|
| `python run_tests.py` | ✅ 79/79 通过（含一条反向验证：故意改坏代码会让断言变红） |
| `python pipeline.py --help` | ✅ 12 个子命令正常 |
| `run_tests.py` 换一套环境跑 | ✅ 本机两个不同的 Python 环境各跑一遍都是 79/79（PyMuPDF 1.28.2 与 1.25.2） |
| PDF 处理链路（build / verify / qa / deep / revise） | ✅ 已在真实论文上产出成品，就是上面预览图那本 |
| `python pipeline.py lib`（Zotero 关着时） | ✅ 给出中文提示而非 traceback |

**我没法验证的（老实说）：**

| 项 | 情况 |
|---|---|
| `translate` 端到端 | ⚠️ 需要你自己装 pdf2zh 服务端 + 网关 key，而且会真花钱。本仓库不带这些 |
| `attach` 的 `ZOTERO_SERVER_ID` | ⚠️ 留空能否通过未跨版本验证；4xx 就设上试试 |
| 非 Windows 系统 | ⚠️ 脚本按 Windows 路径与编码写，**没有在 macOS / Linux 上测过** |

## 常见问题

**Q：`python` 不是内部或外部命令**
Python 没装或装的时候没勾 "Add to PATH"。重装并勾上，或改用 `py -3.12`。

**Q：`pip install` 报 SSL / 超时**
加镜像：`pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple`

**Q：`pipeline.py lib` 说连不上 23119**
Zotero 没开，或「设置 → 高级」里那个勾没打上。两者都要满足。

**Q：`translate` 报 `ModuleNotFoundError: No module named 'pdf2zh_next'`**
没设 `PDF2ZH_PYTHON` / `PDF2ZH_HOME`，脚本退回用了本机 Python。回去看第 2 步。

**Q：`translate` 报 `在 prefs.js 里找不到 extensions.zotero.pdf2zh.llmApis`**
pdf2zh 插件没装，或装了但没在「LLM API 配置管理」里配过任何一条。回去看第 3 步。

**Q：翻译跑完了，但有些段落还是英文**
额度用完了，而 pdf2zh 是**静默失败**的。跑 `python pipeline.py qa <mono.pdf>` 定位，再用 `_scan_untranslated.py` 逐行确认，只重译那几页然后 `merge.py` 合回去。

**Q：右栏批注位置全错 / 批注数不对**
锚点偏了，用 `reanchor.py` 或 `fixanchor.py` 修，`verify` 会告诉你差多少。

## 已知的坑

`SKILL.md` §9 记录了全部实测过的缺陷，最容易踩的五条：

- pdf2zh 排版中文时把空格写成 **U+0001 / U+0003** 控制符 —— 字形看着是空白、**视觉完全正常**，但复制和搜索会坏。用 `fix_text_layer.py` 修
- pdf2zh 有时**整段丢掉末页**，`qa_translate.py` 报 `page_truncated`。处置办法：只重译该页，再 `merge.py` 合回
- 额度耗尽是**静默**的，跑完必须 `qa_translate.py` + `_scan_untranslated.py` 双查
- 成品 PDF 上**不要用 `page.annots()`** —— PyMuPDF 1.28 会触发进程级段错误（0xC0000005，`try/except` 都拦不住）。一律用 `util.count_annots()`
- **不能用 md5 判断内容有没有变** —— PyMuPDF 每次 `save` 都写新的 `/ID`。要比内容就逐页 `get_text()` + 逐页像素

## 许可

未指定。作者保留权利，使用前请联系。
