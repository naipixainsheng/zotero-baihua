#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
qa_translate.py —— pdf2zh 中文 mono PDF 翻译质检工具（独立脚本，只读 PDF，不改任何文件）

用途
    流水线用 pdf2zh_next 把英文论文翻成中文 mono PDF，人工逐页校对太慢。
    本脚本自动检出以下几类真实缺陷：
      1. ctrl           U+0001 / U+0003 及其它 C0 控制符（pdf2zh 写坏 ToUnicode 造成）
      2. fffd           U+FFFD 替换符
      3. placeholders   残留的 <m>/<n>/<b>/<i>/<t>/{{/}} 标签
      4. english_leak   中文行里夹的英文（整行未翻译 / 中文串中间夹短英文词尾）
      5. missing_numbers（需 --en）同页英文有、中文没有的数字
      6. ink_ratio      （需 --en）同页墨量比 mono/en，用来抓“末页整段丢掉”
      7. flags          命中项汇总；page_truncated 单独判定

用法
    python qa_translate.py <mono.pdf> [--en <英文原文.pdf>] [--json qa_<name>.json] [--pages 1-22]

    无 --en：只做自检类检查（1/2/3/4/5→fffd、ctrl、占位符、英文残留）
    有 --en：加做对照类检查（数字丢失、墨量比、page_truncated）

输出
    屏幕：逐页表格（只列有问题的页）+ 汇总
    JSON：见 --json；默认写到 mono PDF 同目录的 qa_<mono文件名>.json
          （--pages 局部检查时默认名带 _p<pages> 后缀，且原子替换写入 —— D17：
            否则一次 --pages 6 会把上一次全量结论静默覆盖成只含 1 页的结果）
    退出码：有问题的页 → 1；全干净 → 0；用法/输入错误（文件不存在、--pages 非法）→ 2
            （方便串进流水线）

判定阈值与已标定的排除规则（都在文件顶部常量区，可调）
    · 控制符：ord(ch) < 32 且不是 \t \n \r；normalize_text() 先把 \x01/\x03 还原成空格再抽文本。
      有 --en 时按页拆分：ctrl_inherited（英文原文同一页也有，出版商 PDF 的 TeX 字形没进
      ToUnicode，重译无效，只提示）+ ctrl_added（= pdf2zh 新增）——**只有 ctrl_added > 0 才
      判坏页**（实测 Elsevier 老 PDF：Raissi 那篇英文原文自带 \x02-\x0e 共 142 个，中文 mono
      一个不多，重译永远不会变好）。无 --en 时无法区分，全部按 ctrl 计入坏页。
    · 英文残留：只看正文带（页眉 y0 < 7.5%H、页脚 y1 > 94.5%H 不计）；URL/DOI/邮箱行跳过；
      整行判据 = 拉丁占比 > 0.6 且 CJK < 4 且 is_prose()（≥4 个字母词、≥15 个字母，
      含英文功能词或 ≥3 个小写实词）——否则公式行 u(x,w,b)=… 会被整片误报。
      中文串中间夹 2–6 个字母的词尾，分三类：① ACRONYM_OK 白名单/纯大写缩写（PINNs、MATLAB、
      FEM、ReLU）→ acronym_ok；② 专名与数学变量 → latin_in_cjk；③ 真·截断词尾（小写、全文没有
      “非中文夹心”的独立出现、所在行不是公式行）→ truncated_tail。① ② 都只作信息性计数，
      不进 flags、不算坏页；只有整行英文和截断词尾算坏页。
    · 缺数字：只比对正文带数字；DOI/URL/邮箱先屏蔽；3D/2D 这类紧跟字母的数字跳过；
      千分位逗号、全角句号当小数点、换行切断的数字先归一化；方括号引用序号按“整数集合”
      比较（kind=citation，pdf2zh 常把 [15] [16] 合并成 [15,16]、把 [18–29] 区间化），
      只要译文该页、或全文任何一页的方括号里出现过这组编号中的任意一个就不报
      （CITATION_SCOPE="doc"；改 "page" 可恢复逐页严格比较）。
      kind=number 且该数字在 mono 相邻页也出现 → 归入 suspected_pagination，只提示不计入坏页。
    · 墨量比：ratio < 0.4 且文字块数差 ≥ 50% 才算 page_truncated（中文省版面，0.5–1.1 正常）。
    · 参考文献页（References/参考文献 标题，或引用行占比 > 0.5，或前一页已是）跳过
      英文残留/缺数字检查，避免整页作者名+DOI 被误报。

已知局限
    · 中英分页不完全一致时，数字/句子可能错位到相邻页；这类条目进 suspected_pagination，
      不计入坏页，需人工判断（代价：真正被挪到相邻页的局部丢失不会拉响坏页告警）。
    · 中文译文用「三维」代替 3D、用汉字数字代替阿拉伯数字时，属于等价改写但会被报成缺数字。
    · 引用序号放宽到全文比对后，某页整句引用被删但编号仍出现在参考文献表里时不会报出
      （句子级丢失不在本工具的判据内）。
    · 整页截图/图片形式的文字（get_text 取不到）不参与任何检查。
    · ISBN/ISSN 这类出版号（0021-9991）已在英文侧屏蔽：pdf2zh 会把 DOI 数字打乱重排，
      清零比对时它必然“缺失”，但不是翻译问题。
    · 截断词尾若不想判坏页（只当提示），把顶部 TAIL_IS_BAD 改成 False。

依赖：Python 3.12 + PyMuPDF（1.28.2 已验证）。文本抽取用 page.get_text()，
      不使用 page.annots()/annot.rect（在成品 PDF 上有段错误风险）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter

try:
    import pymupdf  # PyMuPDF >= 1.24 的新包名
except ImportError:  # pragma: no cover - 兼容旧包名
    import fitz as pymupdf  # type: ignore

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import util  # noqa: E402  全仓共享工具（接口已冻结，只许用不许改）

# ---------------------------------------------------------------- 常量 / 正则

# C0 控制符里要保留的三个
KEEP_CTRL = "\t\n\r"

# 占位符标签：pdf2zh 从 MathML/HTML 漏下来的残留
PLACEHOLDER_RE = re.compile(r"<\s*/?\s*(?:m|n|b|i|t)\s*>|\{\{|\}\}")

CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
LAT_RE = re.compile(r"[A-Za-z]")
# 中文串中间夹 2–6 个字母的短英文词尾（任务指定判据）
TAIL_RE = re.compile(r"[\u4e00-\u9fff]\s?([A-Za-z]{2,6})\s?[\u4e00-\u9fff]")
URL_RE = re.compile(r"(https?://|www\.|doi\.org|DOI:|\bdoi\b|10\.\d{4,}/|[\w.+-]+@[\w-]+\.[\w.]+)", re.I)
# 提取英文数字时要先屏蔽的 DOI/URL/邮箱（里面的数字不该算“漏译”，实测会假报 10.1016 / 2018.10）
MASK_RE = re.compile(r"https?://\S+|www\.\S+|doi\.org/\S+|10\.\d{4,}/\S+|[\w.+-]+@[\w-]+\.[\w.]+"
                     r"|\b\d{4}-\d{3}[\dXx]\b|\bISSN[:\s]*[\dXx-]{8,}\b", re.I)
MATH_CH_RE = re.compile(r"[=+±×÷∑∫∂∇√∞≈≤≥∈∮∏^_\\{}\[\]()]|[−–—]")

# 英文“散文”才认为是整行未翻译；公式/图表标签/作者名靠这个排除
EN_STOPWORDS = {
    "the", "and", "of", "to", "in", "is", "are", "was", "were", "we", "for", "with",
    "that", "this", "these", "those", "as", "by", "on", "be", "been", "can", "could",
    "from", "it", "its", "an", "or", "not", "using", "used", "which", "have", "has",
    "had", "their", "our", "such", "when", "then", "than", "at", "but", "all", "also",
    "more", "most", "will", "would", "should", "may", "might", "they", "them", "there",
    "where", "because", "between", "each", "other", "some", "only", "into", "over",
    "after", "before", "however", "therefore", "thus", "here", "if", "so", "no", "one",
    "two", "three", "first", "second", "shown", "figure", "table", "eq", "equation",
    "paper", "results", "method", "problem", "solution", "network", "training",
}
EN_STOPWORD_RE = re.compile(r"\b(" + "|".join(sorted(EN_STOPWORDS)) + r")\b", re.I)

# 明确不算“截断词尾”的短词（引用/图表缩写）
TAIL_IGNORE = {"et", "al", "eg", "ie", "vs", "cf", "fig", "tab", "eq", "ref", "sec", "no"}

# 正常专业缩写白名单：`前PINNs模`、`含MATLAB代` 这类是「缩写+中文」的正常排版，不是英文残留，
# 归入 acronym_ok（信息性计数），不进 flags、不算坏页。
ACRONYM_OK = {
    "PINN", "PINNS", "MATLAB", "FEM", "BEM", "PZT", "RELU", "SWISH", "TANH", "SIGMOID",
    "SOFTPLUS", "MISH", "ARCTAN", "GAUSS", "ADAM", "ADAGRAD", "ADAMW", "GPU", "CPU", "PDF",
    "FOURIER", "STOKES", "NAVIER", "LAPLACE", "POISSON", "PDE", "PDES", "ODE", "ODES", "MSE",
    "RMSE", "LBFGS", "AI", "ML", "NN", "NNS", "DNS", "CFD", "RBF", "ROM", "POD", "DNN", "CNN",
    "RNN", "LSTM", "FFT", "IID", "API", "JSON", "XML", "HTML", "URL", "DOI", "IEEE", "SIAM",
    "MBA", "BSc", "MSc", "PhD", "UK", "USA", "EU",
}

# 方括号引用组（半角/全角括号都算），如 [15]、[31,32]、[18–29]、【36,39】
BRACKET_RE = re.compile(r"[\[【]\s*([^\[\]【】]{1,60}?)\s*[\]】]")
BRACKET_INT_RE = re.compile(r"\d{1,4}")
# 引用区间，如 36-39 / 18–29（归一化后是 ASCII '-'）
BRACKET_RANGE_RE = re.compile(r"(\d{1,4})\s*-\s*(\d{1,4})")
MAX_RANGE_SPAN = 30          # 区间展开的最大跨度（防止把 DOI 里的长数字当区间）

# 引用序号比对范围：
#   "doc"  = 只要译文任何一页的方括号里出现过该编号就不报（默认；pdf2zh 会把引用重排/合并/挪页，
#            逐页比对会把干净页误判成坏页）
#   "page" = 只看本页（更严格，但实测会误报）
CITATION_SCOPE = "doc"

# 数字归一化：全角→半角，各种破折号/减号→ASCII '-'，×/·→x
_FW_TABLE = str.maketrans("０１２３４５６７８９．，", "0123456789.,")
_DASHES = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\u2043\ufe63\uff0d"
NUM_RE = re.compile(r"\d+(?:[.,]\d+)?(?:[eE][-+]?\d+)?")

# 页面上下边缘带（页眉/页脚：running head、期刊名卷期页码）——不计入英文残留
BAND_TOP = 0.075
BAND_BOTTOM = 0.945

# 参考文献标题页（D18：放宽，容忍前导编号「6 参考文献」、后缀英文「参考文献（References）」）
REF_HEADING_RE = re.compile(
    r"^\s*(?:\d{1,2}[.、]?\s*)?"
    r"(?:References|REFERENCES|Bibliography|BIBLIOGRAPHY|参考\s*文献)"
    r"\s*(?:[（(\[]\s*(?:References|REFERENCES)\s*[）)\]]\s*)?$",
    re.M,
)
# 「像引用行」的强特征（方括号编号 / et al. / DOI / URL）——编号条目交给 is_cite_line 二次判断，
# 否则 `1. 引言`、`1. Introduction` 这种小节标题会被算成引用行（D18）。
CITE_LINE_RE = re.compile(r"^\s*\[\d{1,3}\]|(?:\bet al\.|doi\.org|https?://|\bdoi\b)")

# 判定阈值
INK_TRUNC_RATIO = 0.4        # 墨量比 < 0.4 → 疑似截断
BLOCK_DIFF_RATIO = 0.5       # 文字块数差 >= 50%
MIN_TRUNC_EN_BLOCKS = 2      # 英文页文字块 < 2 → 无可比版面（D12）
MIN_TRUNC_EN_CHARS = 80      # 英文页正文字符 < 80 → 无可比正文（D12）
WHOLE_LINE_LAT_RATIO = 0.6   # 整行拉丁占比 > 0.6
WHOLE_LINE_MAX_CJK = 4       # 且该行 CJK < 4
MAX_MISSING_NUMBERS = 20     # 每页最多报 20 个缺数字

# 截断词尾（英文单词只译出词头，如 adopting→ado）是否单独把该页判为坏页。
# 实测样本 raissi_all_new_22p_fixed.pdf 第 5 页 `解 可能 通过 ado 得到` 与原文
# `solution could come by adopting a ...` 对得上，是真缺陷而非误报，故默认 True。
# 若某天想把它降级成「仅提示、不判坏页」，改这一行为 False 即可。
TAIL_IS_BAD = True


# ---------------------------------------------------------------- 小工具

def normalize_text(t: str) -> str:
    """归一化：坏 ToUnicode 写出的控制符先还原成空格（任务要求 \x01/\x03，其余 C0 同处理）。

    仅用于文本分析；控制符计数始终走 scan_ctrl(raw)，不受这里影响。
    """
    if not any(ord(c) < 32 and c not in KEEP_CTRL for c in t):
        return t
    return "".join(" " if (ord(c) < 32 and c not in KEEP_CTRL) else c for c in t)


def display_width(s: str) -> int:
    """中日韩字符按 2 列宽计算，用于屏幕表格对齐。"""
    return sum(2 if ("\u1100" <= ch <= "\u115f" or "\u2e80" <= ch <= "\ua4cf"
                     or "\uac00" <= ch <= "\ud7a3" or "\uf900" <= ch <= "\ufaff"
                     or "\ufe30" <= ch <= "\ufe6f" or "\uff00" <= ch <= "\uff60"
                     or "\uffe0" <= ch <= "\uffe6") else 1 for ch in s)


def pad(s: str, width: int) -> str:
    s = str(s)
    gap = width - display_width(s)
    return s + " " * gap if gap > 0 else s


def trunc(s: str, width: int) -> str:
    """按显示宽度截断（超宽加省略号）。"""
    if display_width(s) <= width:
        return s
    out = ""
    for ch in s:
        if display_width(out + ch) > width - 1:
            break
        out += ch
    return out + "…"


def squeeze(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def is_cjk(ch: str) -> bool:
    return bool(ch) and bool(CJK_RE.match(ch))


# ---------------------------------------------------------------- 页面信息提取

def text_block_count(page) -> int:
    """文字块数量（只数正文类文字块）。"""
    n = 0
    for b in page.get_text("blocks"):
        # (x0, y0, x1, y1, text, block_no, block_type)：block_type 0=文字
        if len(b) > 6 and b[6] == 0 and str(b[4]).strip():
            n += 1
    return n


def ink_ratio(page) -> float:
    """灰阶墨量占比：72dpi 渲染，像素均值 < 200 视为墨。"""
    pix = page.get_pixmap(dpi=72)
    samples = pix.samples
    n = pix.n  # 通道数（不含 alpha 时 1/3/4）
    total = pix.width * pix.height
    if total == 0 or n == 0:
        return 0.0
    dark = 0
    if n >= 3:
        for i in range(0, len(samples), n):
            if (samples[i] + samples[i + 1] + samples[i + 2]) // 3 < 200:
                dark += 1
    else:
        for i in range(0, len(samples), n):
            if samples[i] < 200:
                dark += 1
    return dark / total


def page_lines(page) -> list[dict]:
    """按行抽文本，并标注该行是否落在页眉/页脚带。"""
    out: list[dict] = []
    height = page.rect.height or 1.0
    d = page.get_text("dict")
    for blk in d.get("blocks", []):
        if blk.get("type") != 0:
            continue
        for ln in blk.get("lines", []):
            raw = "".join(sp.get("text", "") for sp in ln.get("spans", []))
            t = normalize_text(raw).strip()
            if not t:
                continue
            y0, y1 = ln["bbox"][1], ln["bbox"][3]
            band = "top" if y0 < BAND_TOP * height else ("bottom" if y1 > BAND_BOTTOM * height else "body")
            out.append({"text": t, "band": band})
    return out


# ---------------------------------------------------------------- 各项检查

def scan_ctrl(text: str) -> tuple[int, dict]:
    """C0 控制符计数（保留 \\t \\n \\r）。返回 (总数, 分码点明细)。"""
    counter: Counter = Counter()
    for ch in text:
        if ord(ch) < 32 and ch not in KEEP_CTRL:
            counter["U+%04X" % ord(ch)] += 1
    return sum(counter.values()), dict(sorted(counter.items(), key=lambda kv: -kv[1]))


def find_placeholders(text: str) -> dict:
    samples = []
    for m in PLACEHOLDER_RE.finditer(text):
        ctx = squeeze(text[max(0, m.start() - 25):m.end() + 25])
        if ctx not in samples:
            samples.append(ctx)
    return {"count": len(PLACEHOLDER_RE.findall(text)), "samples": samples[:5]}


def is_prose(t: str) -> bool:
    """整行英文是否像“未翻译的英文句子”（而不是公式/图表标签/作者名）。

    判据：>=4 个字母词、>=15 个字母，且含英文功能词 或 >=3 个小写实词。
    这样能排除 u(x)=..., [1] A. Krizhevsky..., CPU时间(s) 这类行。
    """
    words = re.findall(r"[A-Za-z]{2,}", t)
    if len(words) < 4:
        return False
    if len(LAT_RE.findall(t)) < 15:
        return False
    if MATH_CH_RE.search(t) and len(MATH_CH_RE.findall(t)) * 4 > len(t):
        return False  # 符号密度太高 → 公式行
    if EN_STOPWORD_RE.search(t):
        return True
    lower_words = [w for w in words if w.islower() and len(w) >= 3]
    return len(lower_words) >= 3


class DocText:
    """惰性全文/全文引用集合（P35）。

    审计实测：--pages 只查 1 页时，旧代码仍把全文 get_text() 抽一遍（大论文浪费一个数量级 CPU）。
    改成首次真正需要（judge 短英文词尾是否全文出现的数学符号 / 引用编号是否存在于译文）时才抽。
    """

    def __init__(self, doc):
        self._doc = doc
        self._text = None
        self._bracket = None

    def text(self) -> str:
        if self._text is None:
            self._text = "".join(normalize_text(self._doc[i].get_text())
                                 for i in range(self._doc.page_count))
        return self._text

    def brackets(self) -> set:
        if self._bracket is None:
            self._bracket = bracket_ints(self.text())
        return self._bracket


def free_occurrences(tok: str, doc_text) -> int:
    """该拉丁词元在全文里“非中文夹心”的出现次数（>=1 说明它是正文里的数学符号/术语）。

    注意要忽略两侧紧邻的一个空格，否则 `采用 ado 方法` 这种待判定的夹心写法会把自己算成
    “独立出现”，永远排除掉（实测：这会让 truncated_tail 变成永不触发的死代码）。
    doc_text 允许传 DocText（惰性全文），首次用到时才真抽。
    """
    if not isinstance(doc_text, str):
        doc_text = doc_text.text()
    n = 0
    for m in re.finditer(r"(?<![A-Za-z])" + re.escape(tok) + r"(?![A-Za-z])", doc_text):
        a = m.start() - 1
        while a >= 0 and doc_text[a] in " \t":
            a -= 1
        b = m.end()
        while b < len(doc_text) and doc_text[b] in " \t":
            b += 1
        before = doc_text[a] if a >= 0 else ""
        after = doc_text[b] if b < len(doc_text) else ""
        if not (is_cjk(before) and is_cjk(after)):
            n += 1
    return n


def whole_line_ratio(t: str) -> float:
    nl = len(LAT_RE.findall(t))
    nc = len(CJK_RE.findall(t))
    if nl + nc == 0:
        return 0.0
    return nl / (nl + nc)


def is_acronym_ok(tok: str) -> bool:
    """`前PINNs模`/`含MATLAB代` 这类是「缩写 + 中文」的正常排版，不算英文残留。

    规则：先剥掉尾随数字/连字符（PINNs2、FEM-3D）；纯大写且 ≥2 字母（FEM、PDE、GPU）算缩写；
    混合大小写查 ACRONYM_OK 白名单（PINNs、ReLU、Swish、Matlab、Stokes…）。
    """
    t = re.sub(r"[-_]?\d+$", "", tok.strip("-"))
    if not t:
        return False
    if t.isupper() and len(t) >= 2:
        return True
    return t.upper() in ACRONYM_OK


def find_english_leak(lines: list[dict], doc_text: str) -> dict:
    """整行未翻译 + 中文里夹的短英文词尾。参考文献页由调用方跳过。

    夹心拉丁词元分三类：acronym_ok（正常缩写，信息性）、latin_in_cjk（缩略语/专名/数学变量，
    信息性）、truncated_tail（真·截断词尾，唯一进 flags 的一类）。
    """
    whole: list[dict] = []
    tail: list[str] = []
    latin_in_cjk: list[str] = []
    acronym_ok: list[str] = []
    for item in lines:
        t, band = item["text"], item["band"]
        if URL_RE.search(t):
            continue
        nl = len(LAT_RE.findall(t))
        nc = len(CJK_RE.findall(t))
        if band == "body" and nl + nc and nc < WHOLE_LINE_MAX_CJK:
            if nl / (nl + nc) > WHOLE_LINE_LAT_RATIO and is_prose(t):
                whole.append({"ratio": round(nl / (nl + nc), 2), "text": trunc(squeeze(t), 120)})
        if band != "body":
            continue
        for m in TAIL_RE.finditer(t):
            tok = m.group(1)
            hit = squeeze(m.group(0))
            if is_acronym_ok(tok):                    # 缩写+中文属正常排版，不算残留
                if hit not in acronym_ok:
                    acronym_ok.append(hit)
                continue
            if not tok.islower():
                if hit not in latin_in_cjk:
                    latin_in_cjk.append(hit)          # 专名，如 Raissi、KdV
                continue
            if len(tok) < 3 or tok in TAIL_IGNORE:
                latin_in_cjk.append(hit) if hit not in latin_in_cjk else None
                continue
            if free_occurrences(tok, doc_text) > 0:   # 全文别处作独立符号出现 → 数学变量
                if hit not in latin_in_cjk:
                    latin_in_cjk.append(hit)
                continue
            if len(MATH_CH_RE.findall(t)) >= 2:       # 所在行是公式行
                if hit not in latin_in_cjk:
                    latin_in_cjk.append(hit)
                continue
            if hit not in tail:
                tail.append(hit)
    return {
        "whole_line": whole,
        "truncated_tail": tail,
        "latin_in_cjk": latin_in_cjk,
        "acronym_ok": acronym_ok,
        "whole_line_count": len(whole),
        "truncated_tail_count": len(tail),
        "latin_in_cjk_count": len(latin_in_cjk),
        "acronym_ok_count": len(acronym_ok),
    }


def norm_numeric(s: str) -> str:
    """数字归一化：全角→半角、破折号/减号统一、×→x，并复原被排版切断的数字。

    实测 pdf2zh 输出里数字常被切断：
      · 换行切断：`ν = 0.\\n3`（0. 在行尾、3 在下一行行首）
      · 全角句号当小数点：`ν = 0。3`
    这两种都属于排版假象，不还原会报出一堆假“缺数字”。
    千分位逗号（2,000）也去掉，否则会和引用组 [31,32] 的逗号混淆。
    """
    s = re.sub(r"(?<=[\d.,])[ \t]*\n[ \t]*(?=\d)", "", s)     # 0.\n3 → 0.3
    # D13：ASCII 句点也要折。同行 `1. 5`（pdf2zh 插的空格）折成 1.5，否则中文侧 key 是 ['1','5']
    # 而英文侧是 ['1.5']，会假报「丢了 1.5」；同一规则也作用于英文侧，句末句点被下一行数字接上时
    # 两侧一起折成 `2020.3`，跨行粘合（上一行）造成的假报随之消失。只折「数字.数字」之间的句点，
    # 不碰普通句末句点，真丢失（中文侧整块数字没了）照样报得出来。
    s = re.sub(r"(?<=\d)[ \t]*[.。．][ \t]*(?=\d)", ".", s)    # 0。3 / 0．3 / 1. 5 → 0.3 / 1.5
    s = re.sub(r"(?<=\d)[ \t]*，[ \t]*(?=\d)", ",", s)         # 1，2 → 1,2
    s = s.translate(_FW_TABLE)
    s = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", s)              # 2,000 → 2000
    for d in _DASHES:
        s = s.replace(d, "-")
    s = s.replace("\u00a0", " ").replace("×", "x").replace("·", "x").replace("∙", "x").replace("✕", "x")
    return s


def number_keys(text: str) -> dict[str, list[int]]:
    """抽数字集合：{归一化key: [原文位置, ...]}。key 统一小写，便于 1E-02 与 1e-02 等价。"""
    t = norm_numeric(text)
    out: dict[str, list[int]] = {}
    for m in NUM_RE.finditer(t):
        v = m.group(0).rstrip(".")
        if not v:
            continue
        out.setdefault(v.lower(), []).append(m.start())
    return out


def mask_noise(t: str) -> str:
    """把 URL/DOI/邮箱替换成等长空格（字符偏移不变，便于按原偏移取上下文/判括号）。"""
    return MASK_RE.sub(lambda m: "".join(ch if ch == "\n" else " " for ch in m.group(0)), t)


def bracket_ints(text: str) -> set[str]:
    """方括号引用组里的整数集（[15,16] / [18–29] → 15,16,18,19,…,29）。

    pdf2zh 常把 [15] [16] 合并成 [15,16]、把区间写成 [18-29]，逐 token 比较会假报“漏数字”，
    所以引用序号改按“整数集合”比较；区间按跨度 ≤ MAX_RANGE_SPAN 展开（防止把 DOI 当区间）。
    半角/全角括号、全角逗号、各种连字符都由 norm_numeric 先归一。
    """
    out: set[str] = set()
    for m in BRACKET_RE.finditer(norm_numeric(text)):
        body = m.group(1)
        for a, b in BRACKET_RANGE_RE.findall(body):
            lo, hi = int(a), int(b)
            if 0 <= hi - lo <= MAX_RANGE_SPAN:
                out.update(str(n) for n in range(lo, hi + 1))
        for n in BRACKET_INT_RE.findall(BRACKET_RANGE_RE.sub(" ", body)):
            out.add(n.lstrip("0") or "0")
    return out


def missing_numbers(page_en, page_zh, ref_page: bool, neighbor_pages: dict | None = None,
                    doc_bracket: set[str] | None = None,
                    en_raw: str | None = None) -> tuple[list[dict], list[dict]]:
    """同页英文有、中文没有的数字（含英文上下文）。返回 (真缺数字, 疑似分页错位)。

    · kind=number 且该数字在 mono 前一页/后一页也出现 → 归入「疑似分页错位」，不进 flags、
      不影响坏页判定，只提示人工核对（中英分页并不完全一致）；
    · kind=citation（方括号引用序号）按整数集合比较：中文该页、或全文任何一页的方括号里
      出现过这组编号中的任意一个，就算没丢（pdf2zh 会重排/合并/挪页，逐页严格比较实测误报）。
    · en_raw 由调用方（analyze_page）已经抽过时直接传进来，避免同一页 get_text 抽两遍。
    """
    neighbor_pages = neighbor_pages or {}
    if doc_bracket is not None and not isinstance(doc_bracket, (set, frozenset)):
        doc_bracket = doc_bracket.brackets()          # P35：惰性全文引用集合
    doc_bracket = doc_bracket or set()
    if ref_page:
        return [], []
    en_raw = normalize_text(page_en.get_text()) if en_raw is None else en_raw
    en_text = mask_noise(en_raw)          # 屏蔽 DOI/URL/邮箱（等长替换，偏移不变）
    zh_text = normalize_text(page_zh.get_text())
    en_keys = number_keys(en_text)
    zh_keys = number_keys(zh_text)
    # 只用正文带里的数字（页眉卷期/页码在两边都可能被改写，容易误报）
    en_body = " ".join(l["text"] for l in page_lines(page_en) if l["band"] == "body")
    en_body_keys = set(number_keys(mask_noise(en_body)))
    ctx_text = norm_numeric(en_text)
    bracket_spans = [(m.start(), m.end()) for m in BRACKET_RE.finditer(ctx_text)]
    en_bracket = bracket_ints(en_text)
    zh_bracket = bracket_ints(zh_text)

    def in_bracket(pos: int) -> bool:
        return any(a <= pos < b for a, b in bracket_spans)

    missing: list[dict] = []
    suspected: list[dict] = []
    for key in sorted(en_keys):
        if key in zh_keys or key not in en_body_keys:
            continue
        pos = en_keys[key][0]
        # 3D/2D → 三维/二维 属于正常翻译，不算丢数字
        if ctx_text[pos + len(key):pos + len(key) + 1] in ("D", "d"):
            continue
        context = squeeze(ctx_text[max(0, pos - 45):pos + len(key) + 45])
        parts = [p.lstrip("0") or "0" for p in key.split(",") if p]
        # 方括号引用序号：pdf2zh 会重排/合并/挪页，按整数集合比较
        if in_bracket(pos) and all(p in en_bracket for p in parts) and all(p.isdigit() for p in parts):
            same_page = any(p in zh_bracket for p in parts)
            in_doc = CITATION_SCOPE == "doc" and any(p in doc_bracket for p in parts)
            if same_page or in_doc:
                continue                       # 引用组被合并/拆开/挪页，编号没丢
            item = {"num": key, "kind": "citation", "context": context,
                    "note": "方括号引用序号：译文（本页及全文方括号）里都没有这组编号中的任何一个，"
                            "pdf2zh 常丢/改写引用编号，需人工核对"}
        else:
            # 逗号当分隔符的坐标/列表（如 (r2+r3)/2,0）：各部分都在中文里就算没丢
            if len(parts) > 1 and all(p in zh_keys for p in parts):
                continue
            item = {"num": key, "kind": "number", "context": context}
        # 相邻页也出现该数字 → 分页错位嫌疑，只提示不计入坏页
        if item.get("kind") == "number" and key in neighbor_pages:
            item["note"] = (f"另注：第 {neighbor_pages[key]} 页也出现该数字，疑似分页错位，"
                            f"不计入坏页，需人工核对")
            if len(suspected) < MAX_MISSING_NUMBERS:
                suspected.append(item)
            continue
        missing.append(item)
        if len(missing) >= MAX_MISSING_NUMBERS:
            break
    return missing, suspected


def is_cite_line(t: str) -> bool:
    """这一行像不像参考文献条目（D18：把编号小节标题和编号条目分开）。

    · 方括号编号 `[12]`、含 et al./doi/URL 的行 → 直接算引用行；
    · `12. Author, Title, J. X 12 (2020) 1-10` 这类编号条目 → 还要求
      「正文词数 >= 3 且（有年份 或 逗号 >= 2）」，`1. 引言` / `1. Introduction`
      / `2. Materials and Methods` 这种小节标题不再被算成引用行。
    """
    if CITE_LINE_RE.search(t):
        return True
    m = re.match(r"^\s*\d{1,3}\.\s+(.*)$", t)
    if not m:
        return False
    body = m.group(1).strip()
    n_words = len(re.findall(r"[A-Za-z]{2,}", body)) + len(re.findall(r"[\u4e00-\u9fff]", body)) // 2
    has_year = bool(re.search(r"(?:19|20)\d{2}", body))
    n_comma = body.count(",") + body.count("，")
    return n_words >= 3 and (has_year or n_comma >= 2)


def is_reference_page(page, in_refs: bool) -> tuple[bool, str]:
    """参考文献页识别：标题行命中，或引用行占比高，或前一页已是参考文献页（续页）。"""
    text = normalize_text(page.get_text())
    if REF_HEADING_RE.search(text):
        return True, "heading"
    nlines = 0
    cites = 0
    d = page.get_text("dict")
    for blk in d.get("blocks", []):
        if blk.get("type") != 0:
            continue
        for ln in blk.get("lines", []):
            t = squeeze(normalize_text("".join(sp.get("text", "") for sp in ln.get("spans", []))))
            if not t:
                continue
            nlines += 1
            if is_cite_line(t):
                cites += 1
    if nlines >= 8 and cites / nlines > 0.5:
        return True, "citations"
    if in_refs:
        return True, "refs_continuation"
    return False, ""


def find_ref_heading_page(doc, upto: int) -> int:
    """在 1..upto 页里从后往前找参考文献标题页，返回 1 基页号（0=没找到）。

    D16：参考文献状态以前只靠 in_refs 沿「被检查的页」往后传递，`--pages` 跳页时状态断档
    （同一页全量跑算「参考文献页」、`--pages 22` 单跑就算正文页，结论会变）。这里先查一次
    全局标题页兜底。只扫到本次检查的最大页，`--pages 1` 时仍然只抽 1 页文本（保住 P35 惰性）。
    """
    for p in range(min(upto, doc.page_count) - 1, -1, -1):
        if REF_HEADING_RE.search(normalize_text(doc[p].get_text())):
            return p + 1
    return 0


# ---------------------------------------------------------------- 单页分析

def analyze_page(idx: int, page_zh, page_en, doc_text: str, in_refs: bool,
                 neighbor_pages: dict | None = None,
                 doc_bracket: set[str] | None = None) -> tuple[dict, bool]:
    raw = page_zh.get_text()
    text = normalize_text(raw)
    ctrl_total, ctrl_detail = scan_ctrl(raw)
    # 控制符拆分：英文原文自带的（出版商 PDF 的坏 ToUnicode，重译无效）
    # vs pdf2zh 新增的（真正的锅，只有它才判坏页）。无 --en 时无法区分。
    if page_en is not None:
        _, en_ctrl = scan_ctrl(page_en.get_text())
        inherited_detail = {k: min(v, en_ctrl.get(k, 0)) for k, v in ctrl_detail.items()}
        inherited_detail = {k: v for k, v in inherited_detail.items() if v}
        ctrl_inherited = sum(inherited_detail.values())
        ctrl_added = ctrl_total - ctrl_inherited
        if ctrl_added:
            ctrl_note = "其中 %d 个为原文自带（重译无效），%d 个为 pdf2zh 新增" % (
                ctrl_inherited, ctrl_added)
        elif ctrl_inherited:
            ctrl_note = "全部 %d 个为英文原文自带（出版商 PDF 坏 ToUnicode），重译无效" % ctrl_inherited
        else:
            ctrl_note = None
    else:
        inherited_detail = {}
        ctrl_inherited = None
        ctrl_added = ctrl_total
        ctrl_note = "未提供英文原文，无法区分继承/新增" if ctrl_total else None

    fffd = raw.count("\ufffd")
    ph = find_placeholders(text)
    lines = page_lines(page_zh)

    ref_page, ref_why = is_reference_page(page_zh, in_refs)

    if ref_page:
        leak = {"whole_line": [], "truncated_tail": [], "latin_in_cjk": [], "acronym_ok": [],
                "whole_line_count": 0, "truncated_tail_count": 0, "latin_in_cjk_count": 0,
                "acronym_ok_count": 0, "skipped": "reference_page"}
    else:
        leak = find_english_leak(lines, doc_text)
        leak["skipped"] = None

    ink = None
    missing: list[dict] = []
    suspected: list[dict] = []
    page_truncated = False
    if page_en is not None:
        en_raw = normalize_text(page_en.get_text())
        mi = ink_ratio(page_zh)
        ei = ink_ratio(page_en)
        mb = text_block_count(page_zh)
        eb = text_block_count(page_en)
        en_chars = len(squeeze(en_raw))
        ratio = (mi / ei) if ei > 0 else 0.0
        block_diff = abs(mb - eb) / max(mb, eb) if max(mb, eb) else 0.0
        # D12：英文页全白或几乎整页是插图时，墨量比 / 文字块数根本没有可比性——
        # 「英文页整页是图」会让 ratio 掉到 0.05、block_diff 冲到 1.0，把正常中文页判成整页截断，
        # 进而触发花钱重译。所以只在英文侧设门槛（有正文才谈得上「被截断」）；
        # 中文侧**不设**文字块下限：「整页只剩页眉页脚」这种真截断可能只剩 0–2 个文字块，
        # 设了下限就会把它放过（这是本补丁与审计报告建议版的关键差别）。
        trunc_skip = None
        if ei <= 0:
            trunc_skip = "英文页全白（墨量 0），没有可比墨量"
        elif eb < MIN_TRUNC_EN_BLOCKS or en_chars < MIN_TRUNC_EN_CHARS:
            trunc_skip = (f"英文页几乎整页是插图（文字块 {eb}、正文 {en_chars} 字符，"
                          f"不足判定门槛）")
        page_truncated = (trunc_skip is None and ratio < INK_TRUNC_RATIO
                          and block_diff >= BLOCK_DIFF_RATIO)
        ink = {"mono": round(mi, 4), "en": round(ei, 4), "ratio": round(ratio, 3),
               "mono_blocks": mb, "en_blocks": eb, "block_diff": round(block_diff, 3),
               "en_chars": en_chars, "trunc_check_skipped": trunc_skip}
        missing, suspected = missing_numbers(page_en, page_zh, ref_page, neighbor_pages,
                                             doc_bracket, en_raw)

    flags = []
    if ctrl_added:
        flags.append("ctrl")
    if fffd:
        flags.append("fffd")
    if ph["count"]:
        flags.append("placeholder")
    if leak["whole_line_count"]:
        flags.append("en_leak")
    if leak["truncated_tail_count"] and TAIL_IS_BAD:
        flags.append("truncated_tail")
    if page_truncated:
        flags.append("page_truncated")
    if missing:
        flags.append("missing_numbers")

    rec = {
        "page": idx + 1,
        "ctrl": ctrl_total,
        "ctrl_added": ctrl_added,
        "ctrl_inherited": ctrl_inherited,
        "ctrl_inherited_breakdown": inherited_detail,
        "ctrl_note": ctrl_note,
        "ctrl_breakdown": ctrl_detail,
        "fffd": fffd,
        "placeholders": ph,
        "english_leak": leak,
        "missing_numbers": missing,
        "suspected_pagination": suspected,
        "ink_ratio": ink,
        "reference_page": ref_page,
        "reference_reason": ref_why,
        "flags": flags,
    }
    return rec, ref_page


# ---------------------------------------------------------------- 主流程

def parse_pages(spec: str, total: int) -> list[int]:
    """解析 --pages，如 1-22 / 3 / 1-5,8-9 → 0-based 页索引列表。

    D14/D15：改成 `util.parse_pages` 的薄适配器，不再自己写一份实现——
    `abc` / `9-1` 这类坏输入由 util 统一给中文提示并 exit 2（以前是裸 ValueError），
    越界页码也统一报错（以前是静默夹到 total，`--pages 1-999` 会悄悄查全 12 页）。
    这里保留开区间写法（`3-`、`-5`）的兼容：老调用方/手打命令可能这么写，util 只认闭合区间。
    """
    parts = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            if not a.strip():
                a = "1"                       # -5 → 1-5
            if not b.strip():
                b = str(total)                # 3- → 3-total
            part = f"{a}-{b}"
        parts.append(part)
    if not parts:
        util.die(f"--pages 是空的：{spec!r}")
    # util.parse_pages 是 1 基，本函数历史上返回 0 基索引
    return [p - 1 for p in util.parse_pages(",".join(parts), total)]


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="pdf2zh 中文 mono PDF 翻译质检（控制符/占位符/英文残留/缺数字/末页截断）",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mono", help="中文 mono PDF 路径")
    ap.add_argument("--en", dest="en", default=None, help="英文原文 PDF 路径（给了才做对照类检查）")
    ap.add_argument("--json", dest="json_path", default=None, help="JSON 输出路径（默认 qa_<mono文件名>.json）")
    ap.add_argument("--pages", dest="pages", default=None, help="只检查这些页，如 1-22 或 1-5,8")
    return ap


def main(argv: list[str] | None = None) -> int:
    util.fix_console()                       # 全仓约定：控制台入口先强制 UTF-8

    args = build_parser().parse_args(argv)
    # 缺文件/参数错一律走 util：中文提示 + exit 2，不甩 traceback
    mono_path = os.path.abspath(util.need_file(args.mono, "中文 mono PDF"))
    en_path = os.path.abspath(util.need_file(args.en, "英文原文 PDF")) if args.en else None
    if en_path:
        util.check_in_out(mono_path, en_path)   # 同一个文件既当 mono 又当 en 没意义

    doc_zh = pymupdf.open(mono_path)
    doc_en = pymupdf.open(en_path) if en_path else None
    try:
        total = doc_zh.page_count
        page_ids = parse_pages(args.pages, total) if args.pages else list(range(total))
        if not page_ids:
            print("[错误] --pages 未选中任何页", file=sys.stderr)
            return 2
        # D16：局部检查时，参考文献状态不能只靠 in_refs 沿被检查页传递（跳页会断档，
        # 同一页全量跑是「参考文献页」、--pages 单跑就变正文页）。先查一次标题页兜底。
        ref_head_page = find_ref_heading_page(doc_zh, max(page_ids) + 1) if args.pages else 0

        # 全文文本按需惰性抽取（P35）：只在需要 free_occurrences / bracket_ints 时才真抽
        doc_text = DocText(doc_zh)
        doc_bracket = doc_text if doc_en is not None else set()

        records: list[dict] = []
        in_refs = False
        no_en_pages: list[int] = []
        for i in page_ids:
            page_en = doc_en[i] if (doc_en is not None and i < doc_en.page_count) else None
            if page_en is None and doc_en is not None:
                no_en_pages.append(i + 1)
            # D16：局部检查时靠全局标题页兜底，跳页也不会把参考文献页当成正文页
            page_in_refs = in_refs or (ref_head_page != 0 and i + 1 > ref_head_page)
            neighbor_pages: dict[str, int] = {}
            if page_en is not None:
                for j in (i - 1, i + 1):
                    if 0 <= j < total:
                        for k in set(number_keys(normalize_text(doc_zh[j].get_text()))):
                            neighbor_pages.setdefault(k, j + 1)
            rec, ref_page = analyze_page(i, doc_zh[i], page_en, doc_text, page_in_refs,
                                         neighbor_pages, doc_bracket)
            in_refs = page_in_refs or ref_page
            records.append(rec)

        if doc_en is not None and doc_en.page_count != total:
            print(f"[提示] 页数不一致：mono {total} 页 / en {doc_en.page_count} 页（按页号对齐，超出部分不做对照）")
        if no_en_pages:
            # D18：以前这种页只做自检却不说，屏幕上看不出「对照检查其实没做」
            head = "、".join(str(p) for p in no_en_pages[:12])
            tail = f" 等 {len(no_en_pages)} 页" if len(no_en_pages) > 12 else ""
            print(f"[提示] 第 {head}{tail}在英文原文里没有对应页：这些页只做自检类检查，"
                  f"跳过缺数字/墨量比对照（JSON 里是 pages_without_en）")

        bad_pages = [r["page"] for r in records if r["flags"]]
        retranslate = [r["page"] for r in records
                       if set(r["flags"]) & {"ctrl", "placeholder", "truncated_tail",
                                             "page_truncated", "missing_numbers"}]
        retranslate_no_ctrl = [r["page"] for r in records
                               if set(r["flags"]) & {"placeholder", "truncated_tail",
                                                     "page_truncated", "missing_numbers"}]

        totals = {
            "pages_checked": len(records),
            "pages_total": total,
            # D16：局部检查必须能看出来。下游按 bad_pages / pages_total 折算时，
            # 没有这两个键就会把「只查了 1 页」当成「全篇都好」。
            "pages_arg": args.pages or None,
            "partial": bool(args.pages),
            "en_pages_total": doc_en.page_count if doc_en is not None else None,
            "pages_without_en": no_en_pages,
            "bad_pages": len(bad_pages),
            "ctrl": sum(r["ctrl"] for r in records),
            "ctrl_added": sum(r["ctrl_added"] or 0 for r in records),
            "ctrl_inherited": sum(r["ctrl_inherited"] or 0 for r in records),
            "ctrl_split": "en" if doc_en is not None else "none",
            "fffd": sum(r["fffd"] for r in records),
            "placeholders": sum(r["placeholders"]["count"] for r in records),
            "en_leak_lines": sum(r["english_leak"]["whole_line_count"] for r in records),
            "truncated_tail": sum(r["english_leak"]["truncated_tail_count"] for r in records),
            "latin_in_cjk": sum(r["english_leak"]["latin_in_cjk_count"] for r in records),
            "acronym_ok": sum(r["english_leak"].get("acronym_ok_count", 0) for r in records),
            "missing_numbers": sum(len(r["missing_numbers"]) for r in records),
            "missing_numbers_citation": sum(
                1 for r in records for m in r["missing_numbers"] if m.get("kind") == "citation"),
            "suspected_pagination": sum(len(r["suspected_pagination"]) for r in records),
            "page_truncated": sum(1 for r in records if "page_truncated" in r["flags"]),
            # D12：英文页全白/整页插图时没做墨量比截断判定，单独记账，别让「整页截断 0 页」
            # 被误读成「所有页都比对过了」
            "page_truncated_skipped": sum(
                1 for r in records
                if ("page_truncated" not in r["flags"] and r["ink_ratio"]
                    and r["ink_ratio"].get("trunc_check_skipped"))),
            "reference_pages": [r["page"] for r in records if r["reference_page"]],
        }
        result = {
            "file": mono_path,
            "en": en_path,
            "partial": bool(args.pages),              # D16：与 summary/totals 里的一致
            "pages_arg": args.pages or None,
            "pages": records,
            "summary": {
                "partial": bool(args.pages),          # D16：true 表示这不是全量结论
                "pages_arg": args.pages or None,
                "bad_pages": bad_pages,
                "retranslate_pages": retranslate,
                "retranslate_pages_excluding_ctrl": retranslate_no_ctrl,
                "totals": totals,
            },
        }

        # ---------------- 屏幕输出
        print(f"中文 mono：{mono_path}")
        print(f"英文原文 ：{en_path if en_path else '（未提供，仅自检类检查）'}"
              f"{'' if en_path else ''}")
        print(f"页数：{total}，本次检查 {len(records)} 页"
              + (f"（--pages {args.pages}：部分检查，只覆盖 {len(records)}/{total} 页，"
                 f"不是全量结论）" if args.pages else "（全量）"))
        print()

        header = ("页号", "ctrl", "fffd", "占位符", "英文残留", "缺数字", "墨量比", "标记")
        widths = (6, 5, 5, 7, 9, 7, 8, 0)
        print(" | ".join(pad(h, w) if w else h for h, w in zip(header, widths)))
        print("-" * 96)
        shown = 0
        for r in records:
            has_problem = bool(r["flags"])
            if not has_problem:
                continue
            shown += 1
            leak = r["english_leak"]
            leak_s = f"{leak['whole_line_count']}/{leak['truncated_tail_count']}"  # 整行/词尾
            ink = r["ink_ratio"]
            ink_s = f"{ink['ratio']:.3f}" if ink else "-"
            n_miss = len(r["missing_numbers"])
            miss_s = str(n_miss) if n_miss else "-"
            row = (str(r["page"]),
                   str(r["ctrl"]) if r["ctrl"] else "-",
                   str(r["fffd"]) if r["fffd"] else "-",
                   str(r["placeholders"]["count"]) if r["placeholders"]["count"] else "-",
                   leak_s if (leak['whole_line_count'] or leak['truncated_tail_count']) else "-",
                   miss_s,
                   ink_s,
                   ",".join(r["flags"]))
            print(" | ".join(pad(c, w) if w else c for c, w in zip(row, widths)))
        if not shown:
            print("（无问题页）")
        print()

        # 仅“原文自带控制符”的页：不算坏页，单列提示（重译无效，需修英文原文或文本层）
        inherited_only = [r for r in records if not r["flags"] and (r["ctrl_inherited"] or 0) > 0]
        if inherited_only:
            print(f"以下 {len(inherited_only)} 页的控制符全部来自英文原文自带（出版商 PDF 的坏 ToUnicode），")
            print("不是 pdf2zh 造成的，重译无效，故不计入坏页：")
            for r in inherited_only:
                detail = "、".join(f"{k}×{v}" for k, v in list(r["ctrl_inherited_breakdown"].items())[:6])
                print(f"    第 {r['page']} 页：{r['ctrl_inherited']} 个（{detail}）")
            print()
        if doc_en is None:
            print("[说明] 未提供 --en 英文原文，无法区分“原文自带控制符”与“pdf2zh 新增控制符”，")
            print("       故所有控制符一律按坏页计。补上 --en 可显著减少误报。")
            print()

        # 问题页明细（含只命中“疑似分页错位”的页）
        for r in records:
            if not r["flags"] and not r["suspected_pagination"]:
                continue
            print(f"· 第 {r['page']} 页  {','.join(r['flags']) if r['flags'] else '（无坏页标记）'}")
            if r["ctrl"]:
                detail = "、".join(f"{k}×{v}" for k, v in list(r["ctrl_breakdown"].items())[:6])
                extra = f"；{r['ctrl_note']}" if r["ctrl_note"] else ""
                print(f"    控制符 {r['ctrl']} 个（{detail}）{extra}")
            for s in r["placeholders"]["samples"]:
                print(f"    占位符样例：{s}")
            for w in r["english_leak"]["whole_line"][:3]:
                print(f"    整行英文残留（拉丁占比 {w['ratio']}）：{w['text']}")
            if r["english_leak"]["truncated_tail"]:
                print(f"    疑似截断词尾：{'、'.join(r['english_leak']['truncated_tail'][:8])}")
            if r["english_leak"].get("acronym_ok_count"):
                print(f"    （已归为正常专业缩写 {r['english_leak']['acronym_ok_count']} 处，不计入坏页，"
                      f"如 {'、'.join(r['english_leak']['acronym_ok'][:5])}）")
            if r["english_leak"]["latin_in_cjk_count"]:
                print(f"    （已排除的专名/变量夹心 {r['english_leak']['latin_in_cjk_count']} 处，不计入坏页，"
                      f"如 {'、'.join(r['english_leak']['latin_in_cjk'][:5])}）")
            for m in r["missing_numbers"][:5]:
                tag = "[引用] " if m.get("kind") == "citation" else ""
                note = f"（{m['note']}）" if m.get("note") else ""
                print(f"    缺数字 {tag}{m['num']}：…{m['context']}…{note}")
            if len(r["missing_numbers"]) > 5:
                print(f"    …另 {len(r['missing_numbers']) - 5} 个缺数字见 JSON")
            for m in r["suspected_pagination"][:3]:
                print(f"    （疑似分页错位，不计入坏页）{m['num']}：…{m['context']}…"
                      f"（{m.get('note', '')}）")
            if len(r["suspected_pagination"]) > 3:
                print(f"    …另 {len(r['suspected_pagination']) - 3} 个疑似分页错位见 JSON")
            if r["ink_ratio"]:
                ink = r["ink_ratio"]
                print(f"    墨量：mono {ink['mono']:.4f} / en {ink['en']:.4f} = {ink['ratio']:.3f}"
                      f"；文字块 {ink['mono_blocks']} vs {ink['en_blocks']}（差 {ink['block_diff'] * 100:.0f}%）"
                      f"；英文正文 {ink.get('en_chars', 0)} 字符")
                if ink.get("trunc_check_skipped"):
                    print(f"    （未按墨量比判整页截断：{ink['trunc_check_skipped']}）")
            if r["reference_page"]:
                print(f"    （参考文献页：{r['reference_reason']}，已跳过英文残留/缺数字检查）")
            print()

        print("=" * 96)
        print(f"汇总：{len(bad_pages)}/{len(records)} 页有问题 / 建议重译页 = "
              + (",".join(str(p) for p in retranslate) if retranslate else "无")
              + (f"　[部分检查：--pages {args.pages}，只查了 {len(records)}/{total} 页，"
                 f"坏页数不能当全篇坏页率，JSON partial=true]" if args.pages else ""))
        if doc_en is not None:
            ctrl_s = (f"控制符 {totals['ctrl']} 个（pdf2zh 新增 {totals['ctrl_added']} 个、"
                      f"英文原文自带 {totals['ctrl_inherited']} 个，仅“新增”判坏页）")
        else:
            ctrl_s = (f"控制符 {totals['ctrl']} 个（未提供 --en，无法区分“原文自带 / pdf2zh 新增”，"
                      "全部按坏页计）")
        print(f"      {ctrl_s}、FFFD {totals['fffd']} 个、占位符 {totals['placeholders']} 个、"
              f"整行英文 {totals['en_leak_lines']} 行、截断词尾 {totals['truncated_tail']} 处、"
              f"缺数字 {totals['missing_numbers']} 个（其中方括号引用序号 {totals['missing_numbers_citation']} 个）、"
              f"整页截断 {totals['page_truncated']} 页"
              + (f"（另有 {totals['page_truncated_skipped']} 页未按墨量比判定，见下）"
                 if totals["page_truncated_skipped"] else ""))
        print(f"      （不计入坏页：疑似分页错位 {totals['suspected_pagination']} 个、"
              f"正常专业缩写 {totals['acronym_ok']} 处、专名/变量夹心 {totals['latin_in_cjk']} 处）")
        if retranslate and retranslate != retranslate_no_ctrl:
            only_ctrl = [p for p in retranslate if p not in retranslate_no_ctrl]
            if only_ctrl:
                print(f"      其中仅因控制符命中而建议重译：{','.join(str(p) for p in only_ctrl)}"
                      f"（控制符已另有工具修复，可只看 retranslate_pages_excluding_ctrl）")
        if totals["reference_pages"]:
            print(f"      识别为参考文献页：{','.join(str(p) for p in totals['reference_pages'])}")
        # D12：说出「哪些页没做墨量比截断判定、为什么」，避免和「比对过且正常」混为一谈
        skipped_trunc = [r for r in records
                         if ("page_truncated" not in r["flags"] and r["ink_ratio"]
                             and r["ink_ratio"].get("trunc_check_skipped"))]
        if skipped_trunc:
            print(f"      以下 {len(skipped_trunc)} 页未做「墨量比整页截断」判定（英文页没有可比正文，"
                  f"不是判定为正常）：")
            for r in skipped_trunc[:8]:
                print(f"        第 {r['page']} 页：{r['ink_ratio']['trunc_check_skipped']}")
            if len(skipped_trunc) > 8:
                print(f"        …另 {len(skipped_trunc) - 8} 页见 JSON 的 trunc_check_skipped 字段")

        # ---------------- JSON
        json_path = args.json_path
        explicit_json = bool(json_path)
        if not json_path:
            stem = os.path.splitext(os.path.basename(mono_path))[0]
            if args.pages:
                # D17：局部检查的默认文件名带分片后缀，否则一次 `--pages 6`
                # 会把上一次全量 qa_<stem>.json 静默覆盖成只含 1 页的结论。
                tag = re.sub(r"[^0-9A-Za-z,._~-]", "", str(args.pages))
                tag = tag.replace(",", "_").replace("-", "to").replace("~", "to")
                stem += "_p" + tag
            json_path = os.path.join(os.path.dirname(mono_path), f"qa_{stem}.json")
        json_path = os.path.abspath(json_path)
        tmp_path = json_path + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, json_path)     # 原子替换：中断不会把上次的结论写坏/留半截
        except OSError as e:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            util.die(f"写不出 JSON：{json_path}（{e}）", 2)
        print(f"JSON 已写出：{json_path}"
              + ("（局部检查：文件名带分片后缀，不会覆盖全量 qa_*.json）"
                 if (args.pages and not explicit_json) else ""))

        return 1 if bad_pages else 0
    finally:
        doc_zh.close()
        if doc_en is not None:
            doc_en.close()


if __name__ == "__main__":
    sys.exit(main())
