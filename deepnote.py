#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
deepnote.py —— 深度精读辅材生成工具

把一篇 PDF 论文压成「有结构的辅材」，供 AI agent 写论文批注时当底稿：
  结构地图 / 公式清单 / 表格数据(真网格) / 图表清单 / 术语表 / 每页候选锚点 / 可疑数字

用法：
    python deepnote.py <mono.pdf> [--en <英文原文.pdf>] [--out deep_<stem>.md] [--glossary glossary_<stem>.csv]

注意：
  * 纯只读，不修改任何输入文件。
  * 不使用 page.annots()。
  * 同样的输入两次运行输出完全一致（无时间戳、无随机序）。
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import re
import sys
from collections import Counter

import pymupdf

import util

util.fix_console()

# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
DIGIT_RE = re.compile(r"\d")
# pdf2zh 系流水线会在文本里插入 \x01 / \x03 当作空格
CTRL_MAP = {"\x01": " ", "\x03": " ", "\x02": " ", "\x04": " "}


def clean_text(s: str) -> str:
    for k, v in CTRL_MAP.items():
        s = s.replace(k, v)
    return s


def count_cjk(s: str) -> int:
    return len(CJK_RE.findall(s))


def cjk_ratio(s: str) -> float:
    s = s.strip()
    if not s:
        return 0.0
    return count_cjk(s) / len(s)


def clip(s: str, n: int) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


_WARNED = set()


def warn_once(msg):
    """同一类降级只提示一次：能自动降级的记提示，不静默吞异常，也不逐页刷屏。"""
    if msg not in _WARNED:
        _WARNED.add(msg)
        util.warn(msg)


def atomic_write_text(path, text, encoding="utf-8", newline=None):
    """非 PDF 产物也走「先写 .tmp 再原子替换」，中断不会留下半截 md/csv。"""
    tmp = str(path) + ".tmp"
    try:
        with open(tmp, "w", encoding=encoding, newline=newline) as f:
            f.write(text)
        os.replace(tmp, path)
    except OSError as e:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        util.die(f"写不出 {path}：{e}\n（写临时文件 + 原子替换，原文件未被改动）")


def open_pdf(path, what="PDF"):
    """打开 PDF；坏输入给中文提示 + exit 2，不甩裸 traceback。"""
    try:
        return pymupdf.open(path)
    except Exception as e:
        util.die(f"打不开{what}：{path}（{e}）")


def cluster_1d(vals, tol):
    """把一维数值按「与簇起点距离 <= tol」聚簇，返回 [(start, [values...]), ...]。"""
    order = sorted(vals)
    out = []
    for v in order:
        if out and v - out[-1][0] <= tol:
            out[-1][1].append(v)
        else:
            out.append((v, [v]))
    return out


def cluster_assign(vals, tol):
    """返回 (assign, centers)。assign[i] 是 vals[i] 所属簇号（按值升序编号）。"""
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    centers = []
    assign = [None] * len(vals)
    for i in order:
        v = vals[i]
        if centers and v - centers[-1]["start"] <= tol:
            centers[-1]["sum"] += v
            centers[-1]["n"] += 1
            assign[i] = len(centers) - 1
        else:
            centers.append({"start": v, "sum": v, "n": 1})
            assign[i] = len(centers) - 1
    return assign, [c["sum"] / c["n"] for c in centers]


# ---------------------------------------------------------------------------
# 文本行 / 词 抽取
# ---------------------------------------------------------------------------


def page_lines(page):
    """按 PDF 自身的行结构取出每一行（跨 span 拼接）。"""
    out = []
    for blk in page.get_text("dict")["blocks"]:
        for ln in blk.get("lines", []):
            spans = ln.get("spans", [])
            if not spans:
                continue
            raw = "".join(sp["text"] for sp in spans)
            if not raw.strip():
                continue
            main = max(spans, key=lambda s: len(s["text"]))
            out.append(
                {
                    "raw": raw,
                    "text": clean_text(raw),
                    "bbox": tuple(ln["bbox"]),
                    "y": (ln["bbox"][1] + ln["bbox"][3]) / 2.0,
                    "size": max(sp["size"] for sp in spans),
                    "font": main["font"],
                }
            )
    out.sort(key=lambda l: (round(l["y"], 2), l["bbox"][0]))
    return out


def page_words(page):
    out = []
    for w in page.get_text("words"):
        x0, y0, x1, y1, txt = w[0], w[1], w[2], w[3], w[4]
        txt = clean_text(txt)
        if not txt.strip():
            continue
        out.append(
            {"x0": x0, "y0": y0, "x1": x1, "y1": y1, "text": txt, "yc": (y0 + y1) / 2.0}
        )
    return out


def seg_of(items):
    items = sorted(items, key=lambda w: w["x0"])
    parts = []
    prev_x1 = None
    for w in items:
        if prev_x1 is not None and w["x0"] - prev_x1 > 1.0:
            parts.append(" ")
        parts.append(w["text"])
        prev_x1 = w["x1"]
    return {
        "text": "".join(parts).strip(),
        "x0": min(w["x0"] for w in items),
        "x1": max(w["x1"] for w in items),
        "y0": min(w["y0"] for w in items),
        "y1": max(w["y1"] for w in items),
    }


def visual_rows(words, ytol=4.0, split_spread=5.0, gap=8.0):
    """把词聚成「视觉行」：先按 y 聚簇，再在行内按水平间隙切段。"""
    if not words:
        return []
    idx = sorted(range(len(words)), key=lambda i: words[i]["yc"])
    groups = []
    for i in idx:
        y = words[i]["yc"]
        if groups and y - words[groups[-1][0]]["yc"] <= ytol:
            groups[-1].append(i)
        else:
            groups.append([i])
    # 一行内的上下标偏移一般 < 3pt；跨度大的簇拆开，避免把相邻两行粘在一起
    split = []
    for g in groups:
        ys = [words[i]["yc"] for i in g]
        if max(ys) - min(ys) > split_spread:
            sub = []
            for i in g:
                y = words[i]["yc"]
                if sub and y - words[sub[-1][0]]["yc"] <= 2.5:
                    sub[-1].append(i)
                else:
                    sub.append([i])
            split.extend(sub)
        else:
            split.append(g)
    rows = []
    for g in split:
        items = sorted((words[i] for i in g), key=lambda w: w["x0"])
        segs = []
        for it in items:
            if segs and it["x0"] - max(w["x1"] for w in segs[-1]) < gap:
                segs[-1].append(it)
            else:
                segs.append([it])
        rows.append(
            {
                "y": sum(words[i]["yc"] for i in g) / len(g),
                "items": items,
                "segs": [seg_of(s) for s in segs],
            }
        )
    rows.sort(key=lambda r: r["y"])
    return rows


# ---------------------------------------------------------------------------
# 1. 结构地图
# ---------------------------------------------------------------------------

HEAD_NUM_RE = re.compile(r"^\s*(\d+(?:\.\d+){0,3})[.、]?\s+(\S.*)$")
# 「编号 + 量词/单位」不是章节号（如「10 个神经元」「2 个隐藏层」「1 hidden layer」）
NUM_UNIT_RE = re.compile(
    r"^\s*\d+(?:\.\d+){0,3}[.、]?\s*"
    r"(?:个|只|种|次|层|条|张|页|章|节|年|月|日|人|份|倍|项|组|"
    r"Pa|kPa|MPa|GPa|mm|cm|km|Hz|kHz|MHz|GHz|ms|%|‰|"
    r"hidden|neuron|layer|iteration|epoch|neural)",
    flags=re.IGNORECASE,
)
KEY_HEADINGS = (
    "摘要",
    "关键词",
    "结论",
    "致谢",
    "参考文献",
    "数据可用性声明",
    "利益冲突声明",
    "补充材料",
    "数据可用性",
)
EN_KEY_HEADINGS = (
    "Abstract",
    "Keywords",
    "Keyword",
    "Conclusions",
    "Conclusion",
    "References",
    "Reference",
    "Acknowledg",
    "Data availability",
    "Declarations",
    "Appendix",
    "Nomenclature",
)
# 英文/中文标题的关键词配对（用于把两种语言的摘要/致谢等对上）
KEY_PAIRS = (
    ("Abstract", "摘要"),
    ("Keywords", "关键词"),
    ("Keyword", "关键词"),
    ("Acknowledg", "致谢"),
    ("References", "参考文献"),
    ("Reference", "参考文献"),
    ("Data availability", "数据可用性"),
)
HEAD_LEVEL_MAX = 3  # 层级上限
HEAD_MAX_CJK_CHARS = 40  # 中文标题：去空白后 <= 40 字
HEAD_MAX_LATIN_CHARS = 100  # 英文标题天然更长，单独放宽
# 这几个关键词后允许跟一段正文（摘要/关键词块本身就很长）
KEY_TAIL_FREE = ("摘要", "关键词", "Abstract", "Keywords", "Keyword")


def _key_tail_ok(k, t, flat):
    """无编号关键词标题：关键词后面只能是很短、很干净的一小段。"""
    if k in KEY_TAIL_FREE:
        return len(flat) <= HEAD_MAX_CJK_CHARS
    tail = t[len(k) :].strip()
    if len(tail) > 12:
        return False
    if any(ch in tail for ch in "：:，,。.;"):
        return False
    if "doi" in tail.lower() or "http" in tail.lower():
        return False
    return True


def heading_font_ok(ln):
    """标题字体判据：加粗/斜体，或本类 PDF 的二三级标题字体 LXGWWenKai。"""
    f = ln.get("font") or ""
    return ("Bold" in f) or ("Italic" in f) or f.startswith("LXGWWenKai")


def reading_order(lines, mid):
    """两栏排版按「左栏自上而下 → 右栏自上而下」排，否则章节编号递增判断会错乱。"""
    keyed = [
        (0 if ln["bbox"][0] < mid else 1, round(ln["y"], 2), k, ln)
        for k, ln in enumerate(lines)
    ]
    keyed.sort(key=lambda z: (z[0], z[1], z[2]))
    return [z[3] for z in keyed]


def heading_candidates(lines):
    """单页标题候选：只认「编号 + 标题」形态（递增规律校验在 validate_sequence）。"""
    out = []
    for ln in lines:
        t = ln["text"].strip()
        if not t:
            continue
        flat = re.sub(r"\s+", "", t)
        m = HEAD_NUM_RE.match(t)
        if m:
            num, title = m.group(1), m.group(2).strip()
            if num.count(".") + 1 > HEAD_LEVEL_MAX:
                continue
            if NUM_UNIT_RE.match(t):  # 「10 个神经元」「2 个隐藏层」
                continue
            if "=" in t or "∂" in t:  # 公式片段
                continue
            if not heading_font_ok(ln):
                continue
            if count_cjk(t) >= 2:
                # 中文：短行，且不能是被逗号/句号中断的从句
                if len(flat) > HEAD_MAX_CJK_CHARS:
                    continue
                if any(ch in t for ch in "，；,;"):
                    continue
                if t.count("。") > 1 or (
                    t.count("。") == 1 and not t.rstrip().endswith("。")
                ):
                    continue
                if not re.search(r"[\u4e00-\u9fff]{2,}", title):
                    continue
            else:
                if len(t) > HEAD_MAX_LATIN_CHARS:
                    continue
                if not re.search(r"[A-Za-z]{3}", title):
                    continue
            out.append(
                {
                    "y": ln["y"],
                    "x0": ln["bbox"][0],
                    "num": num,
                    "level": num.count(".") + 1,
                    "title": t,
                    "font": ln["font"] or "",
                }
            )
            continue
        for k in KEY_HEADINGS:
            if t.startswith(k) and _key_tail_ok(k, t, flat):
                out.append(
                    {
                        "y": ln["y"],
                        "x0": ln["bbox"][0],
                        "num": "",
                        "level": 0,
                        "title": t,
                        "font": ln["font"] or "",
                    }
                )
                break
        else:
            for k in EN_KEY_HEADINGS:
                if re.match(re.escape(k), t, flags=re.IGNORECASE) and _key_tail_ok(
                    k, t, flat
                ):
                    out.append(
                        {
                            "y": ln["y"],
                            "x0": ln["bbox"][0],
                            "num": "",
                            "level": 0,
                            "title": t,
                            "font": ln["font"] or "",
                        }
                    )
                    break
    return out


def dedup_key_headings(heads):
    """同一页里「数据可用性声明 / 数据可用性」这类前缀重复的无编号标题只留长的。"""
    out = []
    for h in heads:
        if h["num"]:
            out.append(h)
            continue
        drop = False
        for o in out:
            if o["num"] or o["page"] != h["page"]:
                continue
            a, b = o["title"], h["title"]
            if a == b or a.startswith(b) or b.startswith(a):
                if len(b) > len(a):
                    out.remove(o)
                else:
                    drop = True
                break
        if not drop:
            out.append(h)
    return out


def validate_sequence(cands):
    """编号必须符合 1 → 2 → 2.1 → 2.2 → 3 → 3.1 → 4 的递增规律。"""
    kept, top, sub = [], 0, {}
    for c in cands:
        if not c["num"]:
            kept.append(c)
            continue
        parts = [int(p) for p in c["num"].split(".")]
        if len(parts) == 1:
            if parts[0] != top + 1:
                continue
            top = parts[0]
            sub[top] = 0
        else:
            if parts[0] != top:
                continue
            if len(parts) == 2:
                if parts[1] != sub.get(top, 0) + 1:
                    continue
                sub[top] = parts[1]
            elif parts[2] != 1:  # 三级及以下只收第一个
                continue
        kept.append(c)
    return kept


def extract_structure(doc):
    """抽章节标题（含编号递增校验），返回 [{page, num, level, title}]。"""
    cands = []
    for i, page in enumerate(doc):
        lines = reading_order(page_lines(page), page.rect.width / 2.0)
        for c in heading_candidates(lines):
            c = dict(c)
            c["page"] = i + 1
            cands.append(c)
    return dedup_key_headings(validate_sequence(cands))


def _struct_key(r):
    if r["num"]:
        return tuple(int(p) for p in r["num"].split("."))
    return (-1,)


def build_structure(zh_struct, en_struct):
    """结构地图：有英文原文时以英文为主，中文标题作补充列。"""
    if not en_struct:
        return [
            {
                "page": h["page"],
                "level": h["level"],
                "num": h["num"],
                "en": "",
                "zh": h["title"],
            }
            for h in zh_struct
        ]
    by_num = {h["num"]: h for h in zh_struct if h["num"]}
    used, rows = set(), []
    for h in en_struct:
        zh = None
        if h["num"]:
            zh = by_num.get(h["num"])
        else:
            for ek, zk in KEY_PAIRS:
                if h["title"].lower().startswith(ek.lower()):
                    zh = next((z for z in zh_struct if z["title"].startswith(zk)), None)
                    break
        if zh is not None:
            used.add(id(zh))
            rows.append(
                {
                    "page": zh["page"],
                    "level": zh["level"],
                    "num": zh["num"],
                    "en": h["title"],
                    "zh": zh["title"],
                }
            )
        else:
            rows.append(
                {
                    "page": h["page"],
                    "level": h["level"],
                    "num": h["num"],
                    "en": h["title"],
                    "zh": "",
                }
            )
    for h in zh_struct:  # 中文里有、英文里没有的（如「摘要」）
        if id(h) in used or not h["title"]:
            continue
        if any(r["zh"] == h["title"] for r in rows):
            continue
        rows.append(
            {
                "page": h["page"],
                "level": h["level"],
                "num": h["num"],
                "en": "",
                "zh": h["title"],
            }
        )
    rows.sort(key=lambda r: (r["page"], _struct_key(r)))
    return rows


# ---------------------------------------------------------------------------
# 2. 公式清单
# ---------------------------------------------------------------------------

# 编号允许带字母后缀（12a / 12b）：旧正则只认纯数字，(12a) 会被整条丢掉，
# 而缺号是按整数区间算的 ⇒ 反而冤报「缺号 12」。
EQ_RE = re.compile(r"^[（(]\s*(\d{1,3}[a-zA-Z]?)\s*[)）]$")


def eq_seq_key(num):
    """公式编号排序键：先按整数部分，再按后缀字符串（int/str 混排也不会 TypeError）。"""
    s = str(num)
    return (int(re.sub(r"\D", "", s) or 0), s)


def detect_equations(lines):
    out = []
    for ln in lines:
        t = ln["text"].strip()
        m = EQ_RE.match(t)
        if m:
            out.append({"num": m.group(1), "y": ln["y"]})
    return out


# ---------------------------------------------------------------------------
# 3. 表格
# ---------------------------------------------------------------------------

TABLE_CAP_RE = re.compile(r"^\s*(?:表|Table)\s*(\d+)")


def detect_table_captions(lines):
    caps = []
    for ln in lines:
        t = ln["text"].strip()
        if len(t) > 70:
            continue
        m = TABLE_CAP_RE.match(t)
        if m:
            caps.append({"num": int(m.group(1)), "y": ln["y"], "text": t})
    return caps


SEG_MAX_CHARS = 20
SEG_MAX_WIDTH = 120.0
# 表头（尤其跨列合并表头）天然比单列宽 —— 宽度不能当「像单元格」的判据，
# 否则宽表头整行会被过滤掉、从网格里彻底消失（与 LIMITATIONS 的声明矛盾）。
HEADER_MAX_CHARS = 40
# 网格行合并阈值：只合并基线几乎相同的视觉行，避免把相邻表格行/正文并进同一格
MERGE_YTOL = 1.2

# 只放「表格里不会出现」的公式符号（× 会出现在科学计数法里，不能算）
MATH_SYMS = "∂⎡⎤⎢⎣⎦∫∑√∈∇±"
NUM_CELL_RE = re.compile(
    r"^[−\-+]?\d[\d.,]*"
    r"(?:\s*[eE]\s*[−\-+]?\d+|\s*[×x]\s*10\s*[−\-]?\s*\d+)?"
    r"\s*(?:%|‰|Pa|kPa|MPa|GPa|mm|cm|N|s)?$"
)
WORD_CELL_RE = re.compile(r"^[A-Za-z][A-Za-z\-]{2,19}$")


def seg_is_cell(s):
    return len(s["text"]) <= SEG_MAX_CHARS and (s["x1"] - s["x0"]) <= SEG_MAX_WIDTH


def _norm_cell(t):
    t = t.replace("\u2010", "-").replace("\u2011", "-").replace("\u2012", "-")
    t = t.replace("\u2013", "-").replace("\u2014", "-").replace("\u2212", "-")
    return t.strip()


def value_like(s):
    """像「表格数据单元格」：中文词 / 纯数值 / 纯字母术语。公式片段不算。"""
    t = _norm_cell(s["text"])
    if not t:
        return False
    if count_cjk(t) >= 1:
        return True
    if NUM_CELL_RE.match(t):
        return True
    if WORD_CELL_RE.match(t):
        return True
    return False


def looks_like_math(segs):
    """区域是否是多行公式块（∂/⎡/⎤ 之类的符号占比过高）。"""
    if not segs:
        return True
    bad = sum(1 for s in segs if any(ch in s["text"] for ch in MATH_SYMS))
    return bad / len(segs) > 0.30


def custom_tables(page, words, rows, skip_ys=()):
    """对「无框线/无网格线」的排版表格做网格重建。

    判据：一「行」里出现 >=3 个短片段（其中至少一个含数字），连续 >=3 行在
    >=3 个相同 x 列位上重复出现，且区域内多数单元格是「数值/中文/术语」而非
    公式片段 —— 多行公式块会被最后一条挡掉。
    """
    cand = []
    for r in rows:
        kept = [s for s in r["segs"] if seg_is_cell(s)]
        if len(kept) >= 3 and any(DIGIT_RE.search(s["text"]) for s in kept):
            cand.append({"y": r["y"], "segs": kept})
    if not cand:
        return []

    # 1) 按 y 把候选行聚成区域（行距 <= 18pt）
    regions = []
    for c in cand:
        if regions and c["y"] - regions[-1][-1]["y"] <= 18.0:
            regions[-1].append(c)
        else:
            regions.append([c])
    regions = [r for r in regions if len(r) >= 3]

    results = []
    for reg in regions:
        all_segs = [s for c in reg for s in c["segs"]]
        # 1.5) 先挡掉多行公式块
        if looks_like_math([s for c in reg for s in c["segs"]]):
            continue
        good_rows = sum(1 for c in reg if sum(1 for s in c["segs"] if value_like(s)) >= 2)
        if good_rows < 3 or good_rows / len(reg) < 0.6:
            continue

        # 2) 列位置聚类（只在数据行上做，避免表头下标把列位撕裂）
        xs = [s["x0"] for c in reg for s in c["segs"]]
        assign, centers = cluster_assign(xs, 12.0)
        k = 0
        row_of = [[] for _ in centers]
        for ci, c in enumerate(reg):
            for s in c["segs"]:
                row_of[assign[k]].append(ci)
                k += 1
        strong = sum(1 for lst in row_of if len(set(lst)) >= 2)
        if strong < 3:
            continue  # 列位不稳定，不是表
        ncols = len(centers)
        if ncols > 14:
            continue

        # 3) 把表头行（能对上列位的短片段）并进来；表注行不算，混在同行里的正文
        #    会在下面的列位匹配中被自动丢掉
        y_first, y_last = reg[0]["y"], reg[-1]["y"]
        reg_ys = {round(c["y"], 1) for c in reg}
        header = []
        for r in rows:
            if round(r["y"], 1) in reg_ys:
                continue
            if any(abs(r["y"] - sy) <= 4.0 for sy in skip_ys):
                continue
            if not (y_first - 32.0 <= r["y"] <= y_last + 10.0):
                continue
            segs = [s for s in r["segs"] if s["text"] and len(s["text"]) <= HEADER_MAX_CHARS]
            if not segs:
                continue
            aligned = 0
            for s in segs:
                if min(abs(s["x0"] - c) for c in centers) <= 25.0:
                    aligned += 1
            near = min(abs(r["y"] - y_first), abs(r["y"] - y_last)) <= 12.0
            if aligned >= 2 or (aligned >= 1 and near):
                header.append({"y": r["y"], "segs": segs, "is_header": True})

        all_rows = sorted(
            [{"y": c["y"], "segs": c["segs"], "is_header": False} for c in reg] + header,
            key=lambda r: r["y"],
        )

        # 4) 把基线相差 <=MERGE_YTOL 的视觉行合并成同一网格行再填列
        #    （同一视觉行各列基线可能略有差异，会被聚成两个「视觉行」）
        def put(cells, s, clashes):
            """写一个片段进网格：**绝不静默丢字、绝无分隔符拼接**。

            重复提取（内容完全相同）才允许跳过；一个格子收到两个不同内容时，
            保留信息更多的那个并记一条冲突（clashes），让 md 里能人工复核。
            """
            j = min(range(ncols), key=lambda c: abs(s["x0"] - centers[c]))
            if abs(s["x0"] - centers[j]) > 30.0:
                return
            t = s["text"].strip()
            if not t:
                return
            cur = cells[j]
            if cur == "":
                cells[j] = t
            elif t == cur:
                return  # 同一片段被重复提取，跳过不累加
            elif t in cur:
                clashes.append((j, cur, t))  # 保留更长的，但要留痕
            elif cur in t:
                clashes.append((j, cur, t))
                cells[j] = t
            else:
                clashes.append((j, cur, t))
                cells[j] = (cur + " " + t).strip()  # 带分隔符，绝不粘成一个数

        merged = []
        for r in sorted(all_rows, key=lambda r: r["y"]):
            if merged and abs(r["y"] - merged[-1]["y"]) <= MERGE_YTOL:
                merged[-1]["segs"].extend(r["segs"])
            else:
                merged.append({"y": r["y"], "segs": list(r["segs"])})

        grid = []
        clashes = []
        for m in merged:
            cells = [""] * ncols
            for s in sorted(m["segs"], key=lambda s: s["x0"]):
                put(cells, s, clashes)
            # 注意：这里**不能**再从整页 rows 回灌一遍（旧版 682-687 行）——
            # rows 是整页视觉行，会把隔壁表格行/同基线正文注进本行，是丢字主因。
            if any(cells):
                grid.append(cells)

        # 5) 剪掉「只有 1 个非空单元格」的弱列（如右栏正文被并进来的那一列）
        if grid and ncols > 2:
            keep = [
                j
                for j in range(ncols)
                if sum(1 for r in grid if j < len(r) and str(r[j]).strip()) >= 2
            ]
            if len(keep) >= 2 and len(keep) < ncols:
                cmap = {j: i for i, j in enumerate(keep)}
                grid = [[r[j] for j in keep] for r in grid]
                centers = [centers[j] for j in keep]
                ncols = len(keep)
                clashes = [(cmap[j], a, b) for j, a, b in clashes if j in cmap]

        bbox = (
            min(s["x0"] for c in reg for s in c["segs"]),
            min(s["y0"] for c in reg for s in c["segs"]),
            max(s["x1"] for c in reg for s in c["segs"]),
            max(s["y1"] for c in reg for s in c["segs"]),
        )
        results.append(
            {
                "rows": grid,
                "ncols": ncols,
                "bbox": bbox,
                "clashes": clashes,
                "source": "文本网格重建（find_tables 未找到框线表）",
            }
        )
    return results


def ruled_tables(page, bad=None):
    """优先用 PyMuPDF 的 page.find_tables()（有框线的表最准）。

    bad 是主流程传进来的清单：这里失败会造成「表格缺行/缺表」这种确定性缺陷，
    不能静默 pass —— 记一条 bad（退出码变 3），让人知道产物不可全信。
    """
    out = []
    try:
        tf = page.find_tables()
    except Exception as e:
        if bad is not None:
            bad.append(f"第 {page.number + 1} 页 find_tables 失败：{e!r}（该页框线表可能整表缺失）")
        else:
            warn_once(f"find_tables 失败：{e!r}")
        return out
    for t in tf.tables:
        try:
            rows = [[(c or "").strip() for c in row] for row in t.extract()]
        except Exception as e:
            if bad is not None:
                bad.append(f"第 {page.number + 1} 页有框线表提取失败：{e!r}（该表未进入产物）")
            else:
                warn_once(f"框线表提取失败：{e!r}")
            continue
        if not rows:
            continue
        ncols = max(len(r) for r in rows)
        if ncols < 2:
            continue
        nonempty = sum(1 for r in rows for c in r if c)
        if nonempty == 0:
            continue
        out.append(
            {
                "rows": rows,
                "ncols": ncols,
                "bbox": tuple(t.bbox),
                "source": "page.find_tables()（框线表）",
            }
        )
    return out


def dedup_tables(tables):
    """去掉互相覆盖的重复表（框线表优先）。"""
    tables = sorted(tables, key=lambda t: (0 if t["source"].startswith("page.") else 1, t["bbox"][1]))
    kept = []
    for t in tables:
        dup = False
        for k in kept:
            ox = min(t["bbox"][2], k["bbox"][2]) - max(t["bbox"][0], k["bbox"][0])
            oy = min(t["bbox"][3], k["bbox"][3]) - max(t["bbox"][1], k["bbox"][1])
            if ox > 0 and oy > 0:
                a = (t["bbox"][2] - t["bbox"][0]) * (t["bbox"][3] - t["bbox"][1])
                b = (k["bbox"][2] - k["bbox"][0]) * (k["bbox"][3] - k["bbox"][1])
                if a > 0 and min(a, b) / max(a, b) > 0.5:
                    dup = True
                    break
        if not dup:
            kept.append(t)
    return kept


def attach_captions(tables, caps):
    used = set()
    for t in tables:
        y0, y1 = t["bbox"][1], t["bbox"][3]
        best = None
        for i, c in enumerate(caps):
            if i in used:
                continue
            if y0 - 70.0 <= c["y"] <= y0:
                d = y0 - c["y"]
            elif y1 <= c["y"] <= y1 + 40.0:
                d = c["y"] - y1 + 200.0
            else:
                continue
            if best is None or d < best[0]:
                best = (d, i)
        if best is not None:
            used.add(best[1])
            t["num"] = caps[best[1]]["num"]
            t["caption"] = caps[best[1]]["text"]
        else:
            t["num"] = None
            t["caption"] = ""
    return tables


def render_grid(rows):
    ncols = max(len(r) for r in rows)
    rows = [list(r) + [""] * (ncols - len(r)) for r in rows]

    def esc(c):
        return str(c).replace("|", "\\|").replace("\n", " ").strip()

    head = "| " + " | ".join(esc(c) for c in rows[0]) + " |"
    sep = "|" + "---|" * ncols
    body = ["| " + " | ".join(esc(c) for c in r) + " |" for r in rows[1:]]
    return "\n".join([head, sep] + body)


def table_is_suspicious(t):
    rows = t["rows"]
    if t["ncols"] < 2 or not rows:
        return True
    nonempty = sum(1 for r in rows for c in r if str(c).strip())
    if nonempty == 0:
        return True
    if len(rows) < 2:
        return True
    filled_cols = sum(
        1
        for j in range(t["ncols"])
        if any(j < len(r) and str(r[j]).strip() for r in rows)
    )
    return filled_cols < 2


# ---------------------------------------------------------------------------
# 4. 图表
# ---------------------------------------------------------------------------

# 图注：编号后必须紧跟 . 。 、 : ：（这样能排除正文里的「图6 展示了…」「图8）。…」内联引用）
FIG_CAP_RE = re.compile(r"^\s*(?:图|Fig\.?|Figure|FIGURE)\s*(\d+)\s*[.。、:：]")


def detect_figure_captions(lines):
    caps = {}
    for ln in lines:
        t = ln["text"].strip()
        if len(t) > 140:  # 图注可能很长；内联引用已由「编号后紧跟标点」排除
            continue
        m = FIG_CAP_RE.match(t)
        if m:
            n = int(m.group(1))
            caps.setdefault(n, {"num": n, "y": ln["y"], "text": t})
    return caps


def page_figures(page, lines, bad=None):
    imgs = []
    try:
        for info in page.get_image_info():
            bbox = info.get("bbox")
            if not bbox:
                continue
            imgs.append(
                {
                    "w": info.get("width"),
                    "h": info.get("height"),
                    "bbox": tuple(round(v, 1) for v in bbox),
                }
            )
    except Exception as e:
        # 图信息取不到 ⇒ 图表清单会缺图，属于确定性缺陷，不静默 pass
        if bad is not None:
            bad.append(f"第 {page.number + 1} 页 get_image_info 失败：{e!r}（该页位图未进入图表清单）")
        else:
            warn_once(f"get_image_info 失败：{e!r}")
    caps = detect_figure_captions(lines)
    vector_bbox = None
    ndraw = 0
    try:
        draws = page.get_drawings()
        ndraw = len(draws)
        if not imgs and ndraw >= 5:
            rects = [d["rect"] for d in draws if d.get("rect")]
            if rects:
                vector_bbox = (
                    round(min(r.x0 for r in rects), 1),
                    round(min(r.y0 for r in rects), 1),
                    round(max(r.x1 for r in rects), 1),
                    round(max(r.y1 for r in rects), 1),
                )
    except Exception as e:
        if bad is not None:
            bad.append(f"第 {page.number + 1} 页 get_drawings 失败：{e!r}（矢量图判断降级为「无图」）")
        else:
            warn_once(f"get_drawings 失败：{e!r}")
    return {
        "images": imgs,
        "ndraw": ndraw,
        "vector_bbox": vector_bbox,
        "captions": [caps[k] for k in sorted(caps)],
    }


# ---------------------------------------------------------------------------
# 5. 术语表
# ---------------------------------------------------------------------------

ZH_RUN = r"[\u4e00-\u9fff][\u4e00-\u9fff·\-]{1,19}"
EN_RUN = r"[A-Za-z0-9][A-Za-z0-9 \-\.,/\u2010-\u2015\u00b7]{0,29}"
# 中文侧不加 lookbehind（否则「…式的二维(2D)」「…的压电条带（PZT‑5）」会被整条挡掉），
# 改为「前缀剥词 GLOSS_STRIP_LEAD + 造句词过滤 GLOSS_BAD_IN + 长度 ≤12」三重净化。
PAT_ZH_EN = re.compile(
    r"(" + ZH_RUN + r")\s*[（(]\s*(" + EN_RUN + r"?)\s*[)）]"
)
PAT_EN_ZH = re.compile(
    r"(?<![A-Za-z])("
    + EN_RUN
    + r")\s*[（(]\s*([\u4e00-\u9fff][\u4e00-\u9fff、，,\s]{1,19})\s*[)）]"
)
# 中文侧的前缀粘词（「我们提出了一种使用物理信息神经网络（PINNs）」→「物理信息神经网络」）
GLOSS_STRIP_LEAD = (
    "我们提出了一种使用",
    "我们提出了一种",
    "我们提出",
    "我们",
    "该方法称为",
    "该方法",
    "这种方法称为",
    "这种方法",
    "这就是",
    "这是一种",
    "因为它们在求解各种",
    "因为它们",
    "方便使用当前",
    "了专门用于",
    "流行的",
    "这与",
    "称为",
    "使用",
    "采用",
    "利用",
    "基于",
    "通过",
    "求解",
    "满足",
    "因为",
    "一种",
    "高级",
    "当前",
    "各种",
    "底层",
    "上述",
    "相应",
    "相关",
    "某些",
    "这类",
    "这种",
    "包括",
    "例如",
    "方便",
    "该",
    "了",
    "的",
    "在",
    "把",
    "将",
    "对",
    "从",
    "和",
    "与",
    "即",
    "是",
    "为",
)
# 中文侧残留的「造句词」：命中就丢弃，保证 CSV 只留确凿对照
GLOSS_BAD_IN = (
    "的",
    "了",
    "是",
    "我",
    "们",
    "该",
    "这",
    "那",
    "其",
    "并",
    "就",
    "也",
    "又",
    "把",
    "被",
    "所",
    "使",
    "可",
    "将",
    "从",
    "对",
    "在",
    "和",
    "与",
    "等",
    "或",
    "但",
    "而",
    "则",
    "因",
    "由",
    "以",
    "及",
    "为",
    "需要",
    "使用",
    "采用",
    "称为",
    "提出",
    "求解",
    "基于",
    "通过",
    "表示",
    "包括",
    "满足",
    "因为",
)


def gloss_clean_zh(zh):
    """把中文侧的前缀粘词剥掉，返回干净的术语；不干净则返回 ''。"""
    z = zh.strip()
    changed = True
    while changed and z:
        changed = False
        for pre in GLOSS_STRIP_LEAD:
            if z.startswith(pre) and len(z) > len(pre) + 1:
                z = z[len(pre) :]
                changed = True
    # 「…式的二维(2D)」→ 取最后一个「的」之后的部分
    if "的" in z:
        tail = z.rsplit("的", 1)[1].strip()
        if len(tail) >= 2:
            z = tail
    if not (2 <= len(z) <= 12):
        return ""
    if any(b in z for b in GLOSS_BAD_IN):
        return ""
    return z


ABBR_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z][A-Z0-9]{1,5})(?:s)?(?![A-Za-z0-9])")
ABBR_STOP = {
    "I",
    "II",
    "III",
    "IV",
    "V",
    "VI",
    "AND",
    "THE",
    "FOR",
    "WITH",
    "AS",
    "IN",
    "OF",
    "ON",
    "TO",
    "IS",
    "IT",
    "A",
    "S",
    "C",
    "E",
    "L",
    "M",
    "N",
    "P",
    "Q",
    "T",
    "U",
    "X",
    "Y",
    "Z",
    "D",
    "B",
    "F",
    "G",
    "H",
    "K",
    "R",
    "W",
    "CSV",
    "PDF",
    "HTML",
}


def _clean_en_term(en):
    e = en.strip().strip(",.;:，。；：")
    if len(e) < 2 or not re.search(r"[A-Za-z]", e):
        return ""
    if re.fullmatch(r"[\d\s\.,\-]+", e):
        return ""
    return e


def detect_glossary(text):
    """抽「中文（English）/ English（中文）」显式对照；只保留确凿对照。"""
    cand = Counter()  # (en, zh) -> 出现次数
    for m in PAT_ZH_EN.finditer(text):
        en = _clean_en_term(m.group(2))
        zh = gloss_clean_zh(m.group(1))
        if en and zh:
            cand[(en, zh)] += 1
    for m in PAT_EN_ZH.finditer(text):
        en = _clean_en_term(m.group(1))
        zh = gloss_clean_zh(m.group(2))
        if en and zh:
            cand[(en, zh)] += 1

    # 同一个英文词有多个中文候选时，取出现最多、其次最短的那个
    best = {}
    for (en, zh), c in cand.items():
        key = en.lower()
        cur = best.get(key)
        if cur is None or (c, -len(zh)) > (cur[1], -len(cur[0])):
            best[key] = (zh, c, en)
    pairs = {}
    for key, (zh, c, en) in best.items():
        pairs[(en, zh)] = c

    abbr = Counter()
    for m in ABBR_RE.finditer(text):
        a = m.group(1)
        if a in ABBR_STOP or len(a) < 2:
            continue
        abbr[a] += 1

    # 全大写缩写的出现次数：把复数 s 归并到单数
    abbr_merged = Counter()
    for a, c in abbr.items():
        base = a[:-1] if (a.endswith("S") and a[:-1] in abbr and len(a) > 2) else a
        abbr_merged[base] += c

    # 用「中文（缩写）」把缩写对上中文
    abbr_zh = {}
    for (en, zh) in list(pairs):
        core = re.sub(r"[^A-Za-z0-9]", "", en).upper()
        if re.fullmatch(r"[A-Z][A-Z0-9]{1,5}S?", core) and len(core) <= 7:
            base = core[:-1] if core.endswith("S") and len(core) > 3 else core
            abbr_zh.setdefault(base, zh)

    counts = Counter()
    for (en, zh) in pairs:
        counts[(en, zh)] = _count_en(text, en)
    return pairs, abbr_merged, abbr_zh, counts


def _count_en(text, en):
    if len(en) < 2:
        return 0
    return len(re.findall(re.escape(en), text, flags=re.IGNORECASE))


# ---------------------------------------------------------------------------
# 6. 每页候选锚点
# ---------------------------------------------------------------------------

ANCHOR_KEYWORDS = [
    "表明",
    "说明",
    "因此",
    "结果",
    "精度",
    "误差",
    "吻合",
    "优点",
    "优势",
    "局限",
    "首次",
    "提出",
    "证明",
    "结论",
    "关键",
    "稳定",
    "鲁棒",
]

# 片段首尾尽量落在这些标点上，避免半截引文（不改动片段中间的任何字符）
ANCHOR_TAIL_PUNCT = "，。；：！？、）】"
ANCHOR_HEAD_PUNCT = "，。；：！？、）（【[ "

# hint 规则：(正则, 标签)。用关键词猜「这条锚点大概该批什么」，**只是起稿提示**。
# 末尾两条是弱规则：旧版「表」「图」两个字就命中，普通散文里出现一次就被标成
# 「表格数据/插图内容」；现在必须带编号（表 3 / Table 2 / 图 5 / Figure 4）。
HINT_RULES = [
    (r"表明|说明|证明了|因此|由此可见|结论", "结论性表述"),
    (r"吻合|一致|符合", "与对比结果吻合"),
    (r"精度|误差|准确", "精度/误差数据"),
    (r"优点|优势|关键优势|鲁棒|稳定", "方法优势"),
    (r"局限|不足|困难|开放问题|仍需", "局限/开放问题"),
    (r"首次|提出|本文", "作者主张"),
    (r"配置点|训练点|训练数据|网格划分", "训练规模"),
    (r"激活函数|Sigmoid|Tanh|Swish|ReLU", "激活函数选择"),
    (r"隐藏层|神经元|网络架构", "网络架构"),
    (r"边界条件|Dirichlet|Neumann", "边界条件"),
    (r"CPU|时间|迭代", "计算耗时"),
    (r"压电|电势|电位移", "压电问题"),
    (r"涂层|基体|应力", "涂层/应力"),
    (r"(?:表|Table)\s*\d", "表格数据"),
    (r"(?:图|Fig\.?|Figure)\s*\d", "插图内容"),
]
_HINT_RES = [(re.compile(p), h) for p, h in HINT_RULES]


def anchor_hint(frag, line):
    for rx, hint in _HINT_RES:
        if rx.search(frag):
            return hint
    for rx, hint in _HINT_RES:
        if rx.search(line):
            return hint
    return "正文要点"


def window_candidates(text, start, end, target=14, lo=6, hi=20):
    """围绕 [start,end) 造若干 6..20 字的同窗口片段。"""
    out = []
    span = end - start
    for pad in (4, 7, 10):
        ln = span + 2 * pad
        if ln < lo:
            ln = lo
        if ln > hi:
            ln = hi
        a = max(0, start - pad)
        b = min(len(text), a + ln)
        a = max(0, b - ln)
        if lo <= b - a <= hi:
            out.append((a, b))
    return out


def line_anchor_candidates(ln):
    raw = ln["raw"]
    if "\n" in raw:
        return []
    # 邮箱/网址/DOI/参考文献行整行不做锚点
    if any(k in raw for k in ("@", "http", "www.", "doi", "DOI", "://", "©")):
        return []
    cands = []
    L = len(raw)
    if L < 6:
        return []
    if 6 <= L <= 20:
        cands.append((0, L))
    # 数字窗口
    for m in re.finditer(r"\d[\d\.\-−×xEe]*", raw):
        if m.end() - m.start() >= 2:
            cands.extend(window_candidates(raw, m.start(), m.end()))
    # 关键词窗口
    for kw in ANCHOR_KEYWORDS:
        for m in re.finditer(re.escape(kw), raw):
            cands.extend(window_candidates(raw, m.start(), m.end()))
    # 均匀滑窗兜底
    for frac in (0.0, 0.25, 0.5, 0.75):
        a = int(L * frac)
        b = min(L, a + 14)
        a = max(0, b - 14)
        if lo_ok(a, b, L):
            cands.append((a, b))
    seen = set()
    out = []
    for a, b in cands:
        frag = raw[a:b]
        # 尽量收在标点处，避免「…使用无网格深」这种半截片段
        cut = None
        for pos in range(len(frag) - 1, 5, -1):
            if frag[pos - 1] in ANCHOR_TAIL_PUNCT:
                cut = pos
                break
        if cut:
            frag = frag[:cut]
        b2 = a + cut if cut else b
        lead = 0
        while lead < len(frag) - 1 and frag[lead] in ANCHOR_HEAD_PUNCT:
            lead += 1
        frag = frag[lead:]
        a2 = a + lead
        # strip() 会同时砍掉首尾空白 ⇒ a2/b2 必须跟着重算，
        # 否则下面的「不切在 ASCII 词内部」判据用的是旧下标，会放行半截词。
        a2 += len(frag) - len(frag.lstrip())
        frag = frag.strip()
        b2 = a2 + len(frag)
        if not (6 <= len(frag) <= 20):
            continue
        if frag in seen:
            continue
        if any(ch in frag for ch in "\x01\x02\x03\x04\n\r\t"):
            continue
        if not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", frag):
            continue
        if any(ch in frag for ch in MATH_SYMS):  # 公式符号不进锚点
            continue
        if re.fullmatch(r"\[[\d,\s\-–—]+\]", frag):  # 参考文献编号
            continue
        if count_cjk(frag) < 2 and len(re.findall(r"\d", frag)) < 3:
            continue  # 太碎（数字/字母残片）
        # 不允许切在 ASCII 词内部（避免把 PINNs 切成「INNs结果」）
        if a2 > 0 and re.match(r"[A-Za-z0-9]", raw[a2 - 1]):
            continue
        if b2 < L and re.match(r"[A-Za-z0-9]", raw[b2]):
            continue
        seen.add(frag)
        score = 0
        if DIGIT_RE.search(frag):
            score += 3
        if any(k in frag for k in ANCHOR_KEYWORDS):
            score += 3
        if re.search(r"(表|图|Fig|Table)\s*\d", frag):
            score += 1
        score += 2 * max(0, count_cjk(frag) - 2)
        score += 1 if 7 <= len(frag) <= 16 else 0
        out.append({"frag": frag, "score": score, "y": ln["y"], "line": ln["text"]})
    return out


def lo_ok(a, b, L):
    return 6 <= b - a <= 20


def page_anchors(page, lines, per_page=10):
    cands = []
    for ln in lines:
        for c in line_anchor_candidates(ln):
            cands.append(c)
    cands.sort(key=lambda c: (-c["score"], round(c["y"], 2)))
    chosen = []
    used_lines = set()
    for c in cands:
        if len(chosen) >= per_page:
            break
        if c["line"] in used_lines:
            continue
        try:
            quads = page.search_for(c["frag"])
        except Exception as e:
            # 单条片段定位失败只是少一个候选锚点，自动降级即可，但要留提示
            warn_once(f"第 {page.number + 1} 页 search_for 失败：{e!r}（该候选锚点被跳过）")
            quads = []
        if len(quads) != 1:  # 空（跨行/不存在）或多段（跨上下标）都不合格
            continue
        c = dict(c)
        c["quad"] = quads[0]
        c["hint"] = anchor_hint(c["frag"], c["line"])
        chosen.append(c)
        used_lines.add(c["line"])
    return chosen


# ---------------------------------------------------------------------------
# 7. 可疑数字
# ---------------------------------------------------------------------------

NUM_RE = re.compile(
    r"10\s*[−\-]\s*\d+" r"|[−\-+]?\d+(?:\.\d+)?\s*[×x]\s*10\s*[−\-]?\s*\d+" r"|[−\-+]?\d+(?:\.\d+)?"
)
UNIT_RE = re.compile(r"^\s*(%|‰|mm|cm|m|km|Pa|kPa|MPa|GPa|N/mm2|N/m2|N|Hz|kHz|GHz|s|GB|MB|kg|°)")


def canon_num(tok):
    """把数字写法归一化（1.2×10-3 / 1.2e-3 / 10-3 都变成同一个十进制字符串）。

    指数过大时 float 转换会 OverflowError ⇒ 记提示并退回原样（只是去重弱一点，
    不影响「可疑数字」是否报出），不静默吞掉。
    """
    t = tok.replace("−", "-").replace("–", "-").replace("—", "-")
    t = t.replace("×", "x").replace(" ", "")
    m = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)[xX]10([+-]?\d+)", t)
    if m:
        try:
            return repr(float(m.group(1)) * (10 ** int(m.group(2))))
        except (ValueError, OverflowError) as e:
            warn_once(f"canon_num 十进制归一化失败：{tok!r}（{e!r}）")
    m = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)[eE]([+-]?\d+)", t)
    if m:
        try:
            return repr(float(m.group(1)) * (10 ** int(m.group(2))))
        except (ValueError, OverflowError) as e:
            warn_once(f"canon_num 科学计数法归一化失败：{tok!r}（{e!r}）")
    m = re.fullmatch(r"10-(\d+)", t)
    if m:
        try:
            return repr(10.0 ** (-int(m.group(1))))
        except (ValueError, OverflowError) as e:
            warn_once(f"canon_num 负幂归一化失败：{tok!r}（{e!r}）")
    return t.lower()


# 只认「纯页码行」/「第 N 页」这样的页眉页脚；具体刊名一律不进代码（下面按数据识别）。
# 旧版把某篇论文的刊名（边界元工程分析 / Engineering Analysis with / Y. Gu）写死在这里，
# 且没有结尾锚点 ⇒ 任何以 1–4 位数字开头的行（如「3.1 模型的建立」）都被整行跳过。
HEADER_FOOTER_RE = re.compile(r"^(?:第\s*\d+\s*页|\d{1,4}|\d{1,4}\s*/\s*\d{1,4})$")


def _hf_norm(s):
    """把数字换成 # 再比较，这样「第 3 页 / 第 4 页」算同一个页眉模板。"""
    return re.sub(r"\d+", "#", s.strip())


def header_footer_patterns(pages_lines):
    """数据驱动识别页眉页脚：每页首行/末行里**跨页重复**（归一化后）的模板集合。

    比「写死刊名」通用：换任何期刊/学位论文都不用改代码。页数太少（<3）不判，
    避免把正文首末行误当模板。
    """
    first = Counter()
    last = Counter()
    n = 0
    for lines in pages_lines:
        texts = [l["text"].strip() for l in lines if l["text"].strip()]
        if not texts:
            continue
        n += 1
        first[_hf_norm(texts[0])] += 1
        last[_hf_norm(texts[-1])] += 1
    if n < 3:
        return frozenset()
    thr = max(2, (n + 1) // 2)
    return frozenset(k for c in (first, last) for k, v in c.items() if v >= thr)


def line_looks_like_numbered_heading(t):
    """「3.1 模型的建立」「2 方法」这类带编号的小标题：整行的数字不是正文数据。

    旧版靠 HEADER_FOOTER_RE 的副作用（数字开头就跳）顺带挡住，现在必须显式判。
    判据与 extract_structure 的标题判据一致（编号 + 短标题 + 不是「编号+量词」）。
    """
    m = HEAD_NUM_RE.match(t)
    if not m:
        # 「3.1模型的建立」这种编号后不留空格的写法（只对多级编号放宽）
        m = re.match(r"^\s*(\d+(?:\.\d+){1,3})[.、]?\s*(\S.*)$", t)
        if not m:
            return False
    rest = t[m.end(1) :].strip()
    if rest[:1] in (".", "、"):
        rest = rest[1:].strip()
    if not rest or NUM_UNIT_RE.match(rest) or DIGIT_RE.search(rest[:8]):
        return False
    if re.search(r"[A-Za-z]", rest):
        return len(rest) <= HEAD_MAX_LATIN_CHARS
    return cjk_ratio(rest) >= 0.5 and len(rest) <= HEAD_MAX_CJK_CHARS


def suspicious_numbers(page_idx, page, lines, known, table_ys, cut_y=None, hf=frozenset()):
    out = []
    for ln in lines:
        t = ln["text"].strip()
        if not t:
            continue
        if cut_y is not None and ln["y"] > cut_y:  # 「参考文献」标题之后的内容不算正文
            continue
        if HEADER_FOOTER_RE.match(t) or _hf_norm(t) in hf:
            continue
        if EQ_RE.match(t):
            continue
        if re.fullmatch(r"[\d\s\.\-–—]+", t):
            continue
        if line_looks_like_numbered_heading(t):  # 「3.1 模型的建立」整行跳过
            continue
        if cjk_ratio(t) < 0.3:  # 主要是公式/符号的行，不算「正文数字」
            continue
        if any(k in t for k in NOISE_LINE_KEYS):  # 邮箱/网址/DOI/地址
            continue
        if DATE_LINE_RE.search(t):  # 日期行（收稿/接受日期）
            continue
        if any(abs(ln["y"] - y) <= 6.0 for y in table_ys):
            continue
        # 参考文献方括号 [15–22] 里的数字不算正文引用数字
        bspans = [m.span() for m in BRACKET_RE.finditer(t)]
        for m in NUM_RE.finditer(t):
            tok = m.group(0)
            if any(s <= m.start() and m.end() <= e for s, e in bspans):
                continue
            if len(re.sub(r"\D", "", tok)) == 0:
                continue
            left = t[max(0, m.start() - 1) : m.start()]
            right = t[m.end() : m.end() + 1]
            in_paren = left in ("(", "（") and right in (")", "）")
            # 括号里孤立的 1–3 位整数是交叉引用编号（「（10）和（11）」），不是数据
            if in_paren and tok.isdigit() and len(tok) <= 3:
                continue
            if re.fullmatch(r"\d{4}", tok) and 1900 <= int(tok) <= 2099:
                # 年份豁免必须看紧邻上下文：光看「4 位数」会把真实数据 2048/2000 也豁免
                near = t[max(0, m.start() - 6) : m.start()] + t[m.end() : m.end() + 3]
                if in_paren or re.search(
                    r"(年|月|日|year|received|accepted|published|出版|收稿|发表|Copyright|©)",
                    near,
                    re.IGNORECASE,
                ):
                    continue
            if re.fullmatch(r"\d{5,6}", tok) and re.search(
                r"(邮编|zip|postal|地址|doi|ISSN)", t, re.IGNORECASE
            ):
                continue  # 只在明确是邮编/DOI 的行里豁免 5–6 位数
            # 交叉引用编号：式(12)/方程(24)/第2.2节/图3/表5
            pre = t[max(0, m.start() - 6) : m.start()]
            if NUM_REF_TAIL_RE.search(pre):
                continue
            if left in ("(", "（") and any(k in t for k in NUM_REF_PAREN_LINE):
                continue
            if re.match(r"\s*(?:小节|节|章|部分|条)", t[m.end() : m.end() + 5]):
                continue  # 「3.1小节」「第4章」一类
            c = canon_num(tok)
            if c in known:
                continue
            tail = t[m.end() : m.end() + 6]
            unit = UNIT_RE.match(tail)
            a = max(0, m.start() - 12)
            b = min(len(t), m.end() + 14)
            pri = 2 if unit else (1 if ("." in tok or "10" in tok.replace(" ", "")) else 0)
            out.append(
                {
                    "num": tok,
                    "page": page_idx,
                    "ctx": t[a:b].strip(),
                    "pri": pri,
                    "unit": unit.group(1) if unit else "",
                }
            )
    out.sort(key=lambda d: (-d["pri"], d["num"]))
    return out


def collect_known_numbers(tables, figcaps, tabcaps):
    known = set()
    for t in tables:
        for r in t["rows"]:
            for c in r:
                for m in NUM_RE.finditer(str(c)):
                    known.add(canon_num(m.group(0)))
    for c in list(figcaps.values()) + list(tabcaps):
        for m in NUM_RE.finditer(c["text"]):
            known.add(canon_num(m.group(0)))
    return known


NOISE_LINE_KEYS = (
    "@",
    "http",
    "www.",
    "doi",
    "DOI",
    "://",
    "©",
    "arXiv",
    "ISBN",
    "ISSN",
    "邮箱",
    "邮编",
    "地址",
    "Str.",
    "Sigma",
    "西格玛",
    "收稿",
    "接受日期",
)
BRACKET_RE = re.compile(r"\[[^\]]*\]")
# 「式(12)/方程(24)/公式(3)/第2.2节/Fig. 4/Table 2」这类交叉引用编号不是数据
NUM_REF_TAIL_RE = re.compile(r"(?:式|方程|公式|图|表|第|Eq\.?|Fig\.?|Table|Sec\.?)\s*[（(]?$")
NUM_REF_PAREN_LINE = ("式(", "方程(", "公式(", "式（", "方程（", "公式（")
DATE_LINE_RE = re.compile(r"\d{4}\s*年|\d{1,2}\s*月\s*\d{1,2}\s*日")
# 参考文献节标题（其后的内容不作为「正文数字」来源）
REF_HEAD_RE = re.compile(r"^(?:参考文献|References?)\b", re.IGNORECASE)


# ---------------------------------------------------------------------------
# 英文对照 PDF
# ---------------------------------------------------------------------------


def en_index(doc):
    """英文原文的章节/图注/表注索引（用于给中文侧补上英文原文）。"""
    secs = {}
    figs = {}
    tabs = {}
    for h in extract_structure(doc):
        if h["num"]:
            secs.setdefault(h["num"], h["title"])
    for p in doc:
        lines = page_lines(p)
        for n, c in detect_figure_captions(lines).items():
            figs.setdefault(n, c["text"])
        for c in detect_table_captions(lines):
            tabs.setdefault(c["num"], c["text"])
    return {"sections": secs, "figs": figs, "tables": tabs}


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def analyze(path, en=None):
    bad = []  # 确定性缺陷清单：产物已写出但不可全信 ⇒ 退出码 3
    doc = open_pdf(path)
    en_doc = open_pdf(en, "英文对照 PDF") if en else None
    try:
        return _analyze(doc, en_doc, path, en, bad)
    finally:
        # 不管中途怎么退出都要把文件句柄关掉（旧版只有 happy path 才 close）
        doc.close()
        if en_doc is not None:
            en_doc.close()


def _analyze(doc, en_doc, path, en, bad):
    zh_struct = extract_structure(doc)
    en_struct = extract_structure(en_doc) if en_doc else []
    structure = build_structure(zh_struct, en_struct)
    en_idx = en_index(en_doc) if en_doc else None
    data = {
        "path": os.path.abspath(path),
        "pages": doc.page_count,
        "en": os.path.abspath(en) if en else None,
        "headings": zh_struct,
        "structure": structure,
        "structure_from_en": bool(en_struct),
        "en_idx": en_idx,
        "equations": [],
        "tables": [],
        "figures": [],
        "anchors": [],
        "suspicious": [],
        "glossary": [],
        "abbr": [],
        "bad": bad,
    }
    all_text = []
    pages_lines = []  # 每页文本只抽一次，第二遍（可疑数字）复用（结果完全一致）
    for i, page in enumerate(doc):
        pno = i + 1
        lines = page_lines(page)
        pages_lines.append(lines)
        all_text.append("\n".join(l["text"] for l in lines))

        for e in detect_equations(lines):
            e = dict(e)
            e["page"] = pno
            data["equations"].append(e)

        words = page_words(page)
        rows = visual_rows(words)
        caps = detect_table_captions(lines)
        skip_ys = [c["y"] for c in caps]
        skip_ys += [c["y"] for c in detect_figure_captions(lines).values()]
        tabs = dedup_tables(
            ruled_tables(page, bad) + custom_tables(page, words, rows, skip_ys)
        )
        tabs = attach_captions(tabs, caps)
        tab_ys = []
        for t in tabs:
            t["page"] = pno
            t["suspicious"] = table_is_suspicious(t)
            if t["suspicious"]:
                try:
                    r = pymupdf.Rect(*t["bbox"])
                    t["raw"] = page.get_text("text", clip=r, sort=True)
                except Exception as e:
                    t["raw"] = ""
                    bad.append(f"第 {pno} 页表格原文回读失败：{e!r}（该表只能看重建网格）")
            tab_ys.append((t["bbox"][1] + t["bbox"][3]) / 2.0)
            data["tables"].append(t)

        pf = page_figures(page, lines, bad)
        pf["page"] = pno
        data["figures"].append(pf)

        for a in page_anchors(page, lines):
            a = dict(a)
            a["page"] = pno
            data["anchors"].append(a)

    text = "\n".join(all_text)
    data["full_text"] = text

    figcaps = {}
    for f in data["figures"]:
        for c in f["captions"]:
            figcaps.setdefault(c["num"], c)
    tabcap_list = []
    for t in data["tables"]:
        if t.get("caption"):
            tabcap_list.append({"num": t.get("num") or 0, "text": t["caption"], "y": 0})

    known = collect_known_numbers(data["tables"], figcaps, tabcap_list)
    # 页眉页脚：按「跨页重复的首/末行」数据驱动识别（不再把某篇期刊的刊名写死在代码里）
    hf = header_footer_patterns(pages_lines)
    # 「参考文献」标题之后的内容（含其后各页）不是正文，其数字不算「正文引用的数」
    ref_page, ref_y = None, None
    for h in zh_struct:
        if REF_HEAD_RE.match(h["title"].strip()):
            ref_page, ref_y = h["page"], h.get("y")
            break
    # 同一个 PDF 只 open 一次（P21①）：doc 还在，直接再遍历（文本用上面的缓存）
    for i, page in enumerate(doc):
        if ref_page is not None and i + 1 > ref_page:
            break
        lines = pages_lines[i]
        tys = [
            (t["bbox"][1] + t["bbox"][3]) / 2.0
            for t in data["tables"]
            if t["page"] == i + 1
        ]
        cut = ref_y if (ref_page is not None and i + 1 == ref_page) else None
        for s in suspicious_numbers(i + 1, page, lines, known, tys, cut, hf):
            data["suspicious"].append(s)

    pairs, abbr_merged, abbr_zh, counts = detect_glossary(text)
    gl = []
    for (en_s, zh_s), _ in pairs.items():
        gl.append({"en": en_s, "zh": zh_s, "n": counts[(en_s, zh_s)]})
    gl.sort(key=lambda d: (-d["n"], d["en"].lower()))
    data["glossary"] = gl

    ab = []
    for a, n in abbr_merged.most_common():
        if n < 2:
            continue
        ab.append({"abbr": a, "n": n, "zh": abbr_zh.get(a, "")})
    data["abbr"] = ab
    return data


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------


def render_markdown(data, limit_console=20):
    L = []
    A = L.append
    stem = os.path.basename(data["path"])
    A(f"# 深度精读辅材：{stem}")
    A("")
    A(f"- 源文件：`{data['path']}`")
    A(f"- 总页数：{data['pages']}")
    if data["en"]:
        A(f"- 英文对照：`{data['en']}`")
    else:
        A("- 英文对照：未提供（`--en` 可补）")
    A("- 由 `deepnote.py` 生成；纯只读，不改动输入文件。")
    A("")

    # 1 结构地图
    A("## 结构地图")
    A("")
    if data.get("structure_from_en"):
        A("> 标题以英文原文（`--en`）为准，中文标题作补充列；页码为中文译文 PDF 的页码。")
    else:
        A("> 标题来自中文译文（未提供 `--en`）。")
    A("> 编号已按 `1 → 2 → 2.1 → 2.2 → 3 → 3.1` 的递增规律校验，层级上限 3。")
    A("")
    A("| # | 页码 | 层级 | 编号 | 标题（英文原文） | 中文标题 |")
    A("|---|---|---|---|---|---|")
    for i, h in enumerate(data["structure"], 1):
        lvl = str(h["level"]) if h["level"] else "—"
        num = h["num"] or "—"
        en = h["en"].replace("|", "\\|") or "—"
        zh = h["zh"].replace("|", "\\|") or "—"
        A(f"| {i} | {h['page']} | {lvl} | {num} | {en} | {zh} |")
    A("")
    A(f"共 {len(data['structure'])} 条章节标题。")
    A("")

    # 2 公式清单
    A("## 公式清单")
    A("")
    nums = [e["num"] for e in data["equations"]]
    seq = sorted(set(nums), key=eq_seq_key)
    # 「共 N 处」按「抽到的编号（含重复）」计数，另外给出不同编号个数，避免两个口径混着用
    A(f"- 抽到的编号序列：{', '.join(str(n) for n in seq)}"
      f"（共 {len(nums)} 条公式、{len(seq)} 个不同编号）")
    # 缺号：带字母后缀的编号（12a/12b）按整数部分算「已覆盖」，不算缺 12（旧版会把 12a
    # 整条丢掉，再反过来冤报「缺号 12」）
    parts = [int(re.sub(r"\D", "", str(n)) or 0) for n in nums]
    covered = set(parts)
    missing = [n for n in range(min(parts), max(parts) + 1) if n not in covered] if parts else []
    letters = sorted({str(n) for n in nums if not re.fullmatch(r"\d+", str(n))}, key=eq_seq_key)
    dup = sorted({n for n in nums if nums.count(n) > 1}, key=eq_seq_key)
    A(f"- 缺号（区内）：{'无' if not missing else ', '.join(map(str, missing))}")
    if letters:
        A(f"- 带字母后缀的编号（如 12a，按整数部分参与缺号判断）：{', '.join(letters)}")
    A(f"- 重复编号：{'无' if not dup else ', '.join(str(n) for n in dup)}")
    A("")
    A("| 编号 | 所在页 |")
    A("|---|---|")
    for e in sorted(data["equations"], key=lambda e: (eq_seq_key(e["num"]), e["page"])):
        A(f"| ({e['num']}) | {e['page']} |")
    A("")

    # 3 表格数据
    A("## 表格数据")
    A("")
    if not data["tables"]:
        A("（未识别到任何表格）")
    for t in data["tables"]:
        title = f"表{t['num']}" if t.get("num") else "表号未定（无相邻「表N」文字）"
        A(f"### {title}（第 {t['page']} 页）")
        A("")
        if t.get("caption"):
            A(f"表注：{t['caption']}")
            A("")
        A(f"- 网格：{len(t['rows'])} 行 × {t['ncols']} 列")
        A(f"- 识别方式：{t['source']}")
        if t.get("suspicious"):
            A("- ⚠ 识别可疑（列数 <2 / 有全空列 / 行数过少），下面给出该区域原始文本片段，请勿直接采信网格")
        clashes = t.get("clashes") or []
        if clashes:
            # 同格收到两个不同片段时不再静默丢字/粘字：保留信息更多的那个，并把冲突列出来
            A(f"- ⚠ 该表有 {len(clashes)} 处「同一格收到两段不同文字」的冲突（已保留信息更多的一段，"
              f"下面是全部冲突，请对照原文核对）：")
            for cj, old, new in clashes[:10]:
                A(f"  - 第 {cj + 1} 列：已保留「{clip(old, 30)}」，同时出现「{clip(new, 30)}」")
            if len(clashes) > 10:
                A(f"  - …（另有 {len(clashes) - 10} 处）")
        A("")
        A(render_grid(t["rows"]))
        A("")
        if t.get("suspicious") and t.get("raw"):
            A("```text")
            A(t["raw"].strip())
            A("```")
            A("")
    A(f"共 {len(data['tables'])} 张表。")
    A("")

    # 4 图表清单
    A("## 图表清单")
    A("")
    n_img_pages = 0
    n_vec_pages = 0
    for f in data["figures"]:
        pno = f["page"]
        has_img = bool(f["images"])
        has_vec = f["vector_bbox"] is not None
        if not has_img and not has_vec and not f["captions"]:
            continue
        A(f"### 第 {pno} 页")
        A("")
        if has_img:
            n_img_pages += 1
            for k, im in enumerate(f["images"], 1):
                A(
                    f"- 图片对象 {k}：{im['w']}×{im['h']} px，bbox=({im['bbox'][0]}, {im['bbox'][1]}, {im['bbox'][2]}, {im['bbox'][3]})"
                )
        elif f["ndraw"]:
            A(f"- 无图片对象；绘图对象 {f['ndraw']} 个")
        if has_vec:
            n_vec_pages += 1
            A(f"- [矢量图] 该页无图片对象但有绘图对象（{f['ndraw']} 个），整体 bbox={f['vector_bbox']}")
        if f["captions"]:
            for c in f["captions"]:
                txt = c["text"]
                extra = ""
                if data.get("en_idx") and c["num"] in data["en_idx"]["figs"]:
                    extra = f"<br>（EN: {clip(data['en_idx']['figs'][c['num']], 120)}）"
                A(f"- 图注：{txt}{extra}")
        A("")
    A(
        f"共 {sum(len(f['images']) for f in data['figures'])} 个图片对象（分布在 {n_img_pages} 页）；"
        f"纯矢量图页 {n_vec_pages} 页。"
    )
    A("")

    # 5 术语表
    A("## 术语表")
    A("")
    A("| English | 中文 | 全文出现次数 |")
    A("|---|---|---|")
    for g in data["glossary"]:
        e = g["en"].replace("|", "\\|")
        z = g["zh"].replace("|", "\\|")
        A(f"| {e} | {z} | {g['n']} |")
    A("")
    A(f"确凿对照 {len(data['glossary'])} 条。")
    A("")
    A("### 高频缩写")
    A("")
    A("| 缩写 | 中文（若可确证） | 全文出现次数 |")
    A("|---|---|---|")
    for a in data["abbr"]:
        A(f"| {a['abbr']} | {a['zh']} | {a['n']} |")
    A("")

    # 6 锚点
    A("## 每页候选锚点")
    A("")
    A("> 每条均为**同一行内**的连续片段（6–20 字符），已用 `page.search_for()` 实测校验（返回唯一命中）。")
    A("> 唯一性只保证**本页内**不重复；同一短语在别的页出现时不会去重，落在哪页就用哪页的坐标。")
    A("> `—` 后面的是关键词猜的批注方向（hint），**只是起稿提示、不保证准确**，请以原文为准。")
    A("")
    by_page = {}
    for a in data["anchors"]:
        by_page.setdefault(a["page"], []).append(a)
    for pno in range(1, data["pages"] + 1):
        items = by_page.get(pno, [])
        A(f"### 第 {pno} 页（{len(items)} 条）")
        A("")
        if not items:
            A("- （该页无可校验的同片段，未产出）")
            A("")
            continue
        for a in items:
            A(f"- 「{a['frag']}」 — {a['hint']}（第{pno}页）")
        A("")

    # 7 可疑数字
    A("## 可疑数字")
    A("")
    A("> 正文出现、但在任何表格网格/图注里都找不到的数字。★ = 带单位/百分号/科学计数法。")
    A("")
    A("| 数字 | 出现页 | 上下文片段（30 字内） |")
    A("|---|---|---|")
    for s in data["suspicious"]:
        star = "★" if s["pri"] >= 2 else ("☆" if s["pri"] == 1 else "")
        A(f"| {s['num']}{star} | {s['page']} | {clip(s['ctx'], 30).replace('|', chr(92) + '|')} |")
    A("")
    A(f"共 {len(data['suspicious'])} 处。")
    A("")

    # 局限
    A("## 已知局限")
    A("")
    for line in LIMITATIONS:
        A(f"- {line}")
    A("")
    return "\n".join(L)


LIMITATIONS = [
    "表格：本工具先试 `page.find_tables()`（只对有框线/网格线的表可靠）；本类 PDF 的表是无框线的排版表，"
    "改由「短片段 + 列位重复」重建网格。合并单元格（原文本身留空的「精确解」列）会输出为空，不是丢失。",
    "表格网格的两种已知错法（旧版会静默发生，现已留痕）：① 同一格先后收到两段不同文字 —— 不再丢弃或直接拼接，"
    "而是保留信息更多的一段、并在该表下面列出全部冲突（「⚠ 该表有 N 处冲突」）；② 跨列合并表头整行 —— 宽度不再作为"
    "「像不像单元格」的判据，宽表头会正常进入网格（旧版 >120pt 的表头会被整行丢掉）。",
    "表头可能错位：当某一列的基线与其他列不同高时，表头/标签可能落到上一行或下一行；跨行的单元格文字会被并到最近的一列。",
    "公式编号：只认「独占一行」的 `(N)`/`（N）`，编号允许带字母后缀（`(12a)`）。与公式同行、或与正文粘连的编号会漏抽；"
    "「共 N 条公式、M 个不同编号」是两个不同口径；缺号只按整数部分判断，故 `12a` 存在时不会冤报「缺号 12」。",
    "锚点：已用 `page.search_for()` 逐个实测，所以**只会出现能搜到的片段**；代价是含上下标（如 `7.6190×10−4`）的片段会被丢弃，"
    "含 `\\x01` 控制符的位置也不能成为锚点。页文字过少时不足 5 条属正常。唯一性只保证**页内**，同一短语可在不同页各出现一次；"
    "hint 是关键词猜的批注方向，不保证准确。",
    "术语表：只保留「中文（English）/ English（中文）」这种显式对照，不做语义猜测，所以条数偏少。",
    "可疑数字：剔除页眉页脚（按「跨页重复的首/末行」数据驱动识别，不再写死某篇期刊的刊名）、公式行（CJK 占比 < 0.3 的行）、"
    "带编号的小标题行、以及括号里孤立的 1–3 位整数（`（10）（11）` 这类公式引用）。年份（1900–2099 的 4 位数）只在紧邻出现"
    "「年/月/日/year/received/accepted/出版/收稿/©」或在括号里时才豁免；5–6 位数只在行内有「邮编/zip/postal/地址/doi/ISSN」时"
    "才豁免 —— 这两条以前过宽，会把 2048/2000/65536 这类真实数据当成年份邮编漏掉。公式里的常量与正文里的序数词可能仍被判为可疑，"
    "需人工扫一眼。",
    "退出码：0 = 全好；3 = 产物已写出但有确定性缺陷（结构地图 0 条且表格 0 张、或本次运行中有「取不到图/取不到表/回读失败」），"
    "这种产物不可直接喂给批注模型；`--allow-empty` 可把「空内容」降级为 0（缺陷项不受影响）。",
    "结构地图：只认「编号 + 标题」形态，且编号必须按 `1 → 2 → 2.1 → 2.2 → 3` 递增、层级 ≤ 3，"
    "所以「10 个神经元」这类行不会被误当成标题；代价是无编号的小标题会漏掉。"
    "有 `--en` 时标题以英文原文为准（英文标题更干净），中文标题作补充列，页码仍指中文译文 PDF。",
]


def write_csv(path, data):
    rows = []
    for g in data["glossary"]:
        en = g["en"].strip()
        zh = g["zh"].strip()
        if not en or not zh:
            continue
        if not re.search(r"[A-Za-z]", en):
            continue
        rows.append((en, zh))
    seen = set()
    out = []
    for en, zh in rows:
        k = (en.lower(), zh)
        if k in seen:
            continue
        seen.add(k)
        out.append((en, zh))
    out.sort(key=lambda x: x[0].lower())
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["source", "target"])
    for en, zh in out:
        w.writerow([en, zh])
    # newline="" 保持 CSV 用 LF（与旧版一致；默认 None 在 Windows 会写成 CRLF）
    atomic_write_text(path, buf.getvalue(), newline="")
    return len(out)


def emit(lines, limit=20):
    for line in lines[:limit]:
        print(line)
    if len(lines) > limit:
        print(f"  …（共 {len(lines)} 条，已截断到 {limit} 条，完整内容见输出文件）")


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="deepnote.py",
        description="生成论文深度精读辅材（结构地图/公式/表格网格/图表/术语/锚点/可疑数字）",
        epilog="退出码：0 = 全好；1 = 有需人工处理的项；2 = 用法或输入错误；"
        "3 = 已写出产物但含确定性缺陷（此时 md/csv 不可直接喂给批注模型，需人工看）。",
    )
    ap.add_argument("pdf", help="中文译文 PDF（mono）")
    ap.add_argument("--en", default=None, help="英文原文 PDF（可选）")
    ap.add_argument("--out", default=None, help="markdown 输出路径，默认 deep_<stem>.md（与输入同目录）")
    ap.add_argument("--glossary", default=None, help="术语表 CSV 输出路径，默认 glossary_<stem>.csv（与输入同目录）")
    ap.add_argument(
        "--allow-empty",
        action="store_true",
        help="结构地图 0 条且表格 0 张时仍返回 0（默认返回 3：产物已写出但不可用）",
    )
    args = ap.parse_args(argv)

    src = os.path.abspath(args.pdf)
    util.need_file(src, "中文译文 PDF")
    en = os.path.abspath(args.en) if args.en else None
    if en:
        util.need_file(en, "英文原文 PDF")
    stem = os.path.splitext(os.path.basename(src))[0]
    d = os.path.dirname(src)
    out = os.path.abspath(args.out or os.path.join(d, f"deep_{stem}.md"))
    glos = os.path.abspath(args.glossary or os.path.join(d, f"glossary_{stem}.csv"))
    util.check_in_out(src, out)
    util.check_in_out(src, glos)
    for p in (out, glos):                            # P21②：输出目录不存在就直接建
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)

    data = analyze(src, en)
    md = render_markdown(data)
    atomic_write_text(out, md)  # 非 PDF 产物同样先 .tmp 再原子替换
    n_csv = write_csv(glos, data)

    print(f"=== deepnote 完成 ===")
    print(f"输入：{src}")
    print(f"页数：{data['pages']}")
    print(f"markdown：{out}")
    print(f"术语表 CSV：{glos}（{n_csv} 条）")
    print("")
    print(f"[结构地图] {len(data['structure'])} 条（英文原文优先）")
    emit(
        [
            "  %2s 页  %-6s  %s"
            % (
                h["page"],
                h["num"] or "(无编号)",
                (h["en"] + "  |  " + h["zh"]) if h["en"] and h["zh"] else (h["en"] or h["zh"]),
            )
            for h in data["structure"]
        ]
    )
    seq = sorted({e["num"] for e in data["equations"]}, key=eq_seq_key)
    print(f"[公式清单] {len(data['equations'])} 条公式，{len(seq)} 个不同编号；编号序列：{seq}")
    print(f"[表格] {len(data['tables'])} 张")
    emit(
        [
            "  表%-4s 第%2s页  %s行×%s列%s%s"
            % (
                t.get("num") or "?",
                t["page"],
                len(t["rows"]),
                t["ncols"],
                "  ⚠ 识别可疑" if t["suspicious"] else "",
                f"  ⚠ {len(t['clashes'])} 处同格冲突" if t.get("clashes") else "",
            )
            for t in data["tables"]
        ]
    )
    nimg = sum(len(f["images"]) for f in data["figures"])
    nvec = sum(1 for f in data["figures"] if f["vector_bbox"])
    print(f"[图表] 图片对象 {nimg} 个；纯矢量图页 {nvec} 页")
    emit(
        [
            f"  第{f['page']:>3}页  图片×{len(f['images'])}  绘图×{f['ndraw']}"
            + ("  [矢量图]" if f["vector_bbox"] else "")
            + ("  图注：" + "；".join(clip(c["text"], 40) for c in f["captions"]) if f["captions"] else "")
            for f in data["figures"]
        ]
    )
    print(f"[术语表] 确凿对照 {len(data['glossary'])} 条；高频缩写 {len(data['abbr'])} 个")
    emit([f"  {g['en']} | {g['zh']} | {g['n']}" for g in data["glossary"]])
    print(f"[候选锚点] 共 {len(data['anchors'])} 条（已逐一 search_for 实测）")
    emit([f"  第{a['page']:>3}页 「{a['frag']}」 — {a['hint']}" for a in data["anchors"]])
    print(f"[可疑数字] {len(data['suspicious'])} 处")
    emit(
        [
            f"  第{s['page']:>3}页 {s['num']}   …{clip(s['ctx'], 24)}…"
            for s in data["suspicious"]
        ]
    )
    bad = data.get("bad") or []
    empty = not data["structure"] and not data["tables"]
    if bad:
        print("", file=sys.stderr)
        for b in bad:
            print(f"！！缺陷：{b}", file=sys.stderr)
        print(
            f"！！共 {len(bad)} 处确定性缺陷：产物已写出，但以上部分不可全信，需人工核对",
            file=sys.stderr,
        )
    if empty:  # P21④：什么都没抽到 ≠ 成功
        print("", file=sys.stderr)
        print(
            "！！警告：结构地图 0 条、表格 0 张 —— 这份输入可能不是论文正文 PDF，"
            "生成的 deep 辅材不可用，需人工检查",
            file=sys.stderr,
        )
        if not args.allow_empty:
            print(
                "！！按约定返回 3（写了产物但有确定性缺陷）；确认输入本来就该是空的可加 --allow-empty",
                file=sys.stderr,
            )
    if bad or (empty and not args.allow_empty):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
