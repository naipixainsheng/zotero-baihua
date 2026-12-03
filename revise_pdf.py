#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""revise_pdf.py —— 「修订档」：在已有中文 mono 译文的基础上逐段修订，并写回 PDF 原位。

用途（与 pipeline.py 的 fast / deep 两档互补）：
  · --to deep  在快速版 mono 之上「升级」：补漏译、纠误译、统一术语、学术化；
  · --to fast  在深度版 mono 之上「降级」：意思不变，改写成更简短通俗的中文。
两个方向共用同一套「配对 → 修订 → 写回」流程，所以两档可以互相生成。

用法
  python -X utf8 revise_pdf.py <en.pdf> <zh_in.pdf> <out.pdf> [--to deep|fast]
         [--pages 1-3] [--dry-run] [--report revise_report.json] [--batch 8]
         [--min-cjk 8] [--jobs 2] [--include-tables] [--limit N]

关键约定
  · <zh_in.pdf> 必须是**中文 mono**（595.3×793.7，与英文原文同版式）。若页宽 > 700
    （带右栏批注的成品，如 gu2d_fast_v3.pdf）会直接报错退出。
  · --dry-run 只做「配对 + 报告」，**不调用 LLM、不写 PDF**（免费，用来验证配对）。
  · --limit N 限制**已配对段落**的数量（不是候选块数），省钱调试用。
  · 未配对（unpaired）的块原样不改，只在报告里列出，并附带最接近的英文原文供人工核对。

配对策略（重要，见 PAIRING NOTES）
  · 候选：中文块 CJK ≥ --min-cjk 且主字号 ≥ 7pt（--include-tables 放开字号限制）；
    英文块 ASCII 字母占比高、长度 ≥ 20、排除页眉页脚/URL/参考文献行。
  · 同页内按 PDF 内容流顺序（get_text("dict") 的 block 顺序，已验与两版阅读顺序一致）
    做**单调不交叉**最大匹配（类 Needleman–Wunsch 的 DP），而不是每个中文块各自取最近——
    后者在「与相邻候选几乎并列」的 40 多段上会偶发配错，属于污染性错误。
  · 可行性闸门：垂直中心距 ≤ max(60, 1.5×容差)（容差 = max(30, 0.8·max(中英块高)+12)），
    且「中文 CJK 字数 / 英文词数」落在硬区间 [0.35, 4.5]。
    并列时二次判决：先比合理区间 [1.2, 3.5] 的偏离量，再比距离。
  · 只对**页边附近**（y0 < 80 或 y1 > 720）的未配对中文块尝试相邻页 ±1。
  · 判不准一律 unpaired，宁可不改，不可改错。

写回策略
  · 只抹文字：add_redact_annot + apply_redactions(images=NONE, graphics=LINE_ART_NONE,
    text=REMOVE)，保留矢量图与表格线（做法同 patch_deep_text.py）。
  · insert_textbox（微软雅黑 msyh.ttc，fontname="FarEast"），同字号起步 → 自动缩字号
    （下限 6pt）→ 仍放不下则向下扩到「下方最近文本/图片块顶边 − 2pt」并标 tight →
    再放不下标 overflow（仍写出，报告里提示人工检查）。
  · 已验证 PyMuPDF 1.28.2 的 insert_textbox 在放不下时**一个字都不写**（返回负值），
    所以可以安全地循环试字号。
  · 末尾 subset_fonts() + save(garbage=4, deflate=True)；1.28 起不要用 linear=True。

已知坑（踩过的）
  · 成品 PDF 上遍历 page.annots() 会段错误（0xC0000005）—— 全程不使用 annots API。
  · 报告一律 ensure_ascii=False / encoding="utf-8"；运行前设 PYTHONIOENCODING=utf-8 并用 -X utf8。
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pymupdf

WORK = Path(__file__).resolve().parent
sys.path.insert(0, str(WORK))
from run_translate import DEEP_PROMPT, gateway  # noqa: E402  复用插件网关，不自己实现
try:                                     # run_translate.gateway 有过两种签名：gateway() / gateway(prefs)
    from run_translate import find_prefs  # noqa: E402
except ImportError:                      # 老版本没有 find_prefs
    find_prefs = None

try:                                     # 中文/数学符号的输出保险
    import util                           # noqa: E402  全仓共享工具（接口已冻结，只管用别改）
    util.fix_console()
except ImportError:                       # 单独拷走本脚本时也能跑
    util = None
if util is None:                          # pragma: no cover
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

    class _U:                             # 退化替身：保证脚本单文件可用
        @staticmethod
        def fix_console():
            pass

        @staticmethod
        def die(msg, code=2):
            print('错误：%s' % msg, file=sys.stderr)
            sys.exit(code)

        @staticmethod
        def warn(msg):
            print('警告：%s' % msg, file=sys.stderr)

        @staticmethod
        def need_file(path, what='输入文件'):
            if not path or not Path(path).exists():
                _U.die('%s不存在：%s' % (what, path))
            return str(path)

        @staticmethod
        def check_in_out(src, out):
            if Path(src).resolve() == Path(out).resolve():
                _U.die('输入与输出不能是同一个文件：%s' % src)

        @staticmethod
        def parse_pages(s, nn=None):
            if s is None or str(s).strip() == '':
                return []
            out = []
            for part in str(s).replace('，', ',').split(','):
                part = part.strip()
                if not part:
                    continue
                if '-' in part:
                    a, b = (int(x) for x in part.split('-', 1))
                    out += list(range(a, b + 1))
                elif part.isdigit():
                    out.append(int(part))
                else:
                    _U.die('看不懂的页码写法：%r（示例：1-3,5）' % part)
            return sorted(set(out))

        @staticmethod
        def atomic_save(doc, out, **kw):
            tmp = str(out) + '.tmp'
            try:
                doc.save(tmp, **kw)
                os.replace(tmp, out)
            except Exception as ex:       # noqa: BLE001
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                _U.die('写不出 %s：%s（原文件未被改动）' % (out, ex))

    util = _U

FONT = "C:/Windows/Fonts/msyh.ttc"
FONT_IN_PDF = "FarEast"                  # 与 patch_deep_text.py / build.py 右栏同字体

CJK_RE = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]')
LAT_RE = re.compile(r'[A-Za-z]')
WORD_RE = re.compile(r"[A-Za-z][A-Za-z\-']*")
MARKUP_RE = re.compile(r'</?[a-zA-Z]{1,3}>')      # <m> </m> <n> <b> <i> 之类占位标记
REF_RE = re.compile(r'^\s*\[\d{1,3}\]')            # 参考文献条目 [12]
URL_RE = re.compile(r'https?://|doi\.org|\bdoi\b|@', re.I)

DEFAULT_MODEL = 'deepseek-v4.1-flash-1017'
MIN_SIZE_BODY = 7.0                      # 主字号下限：小于它视为表内文字/表头
MIN_SIZE_FLOOR = 6.0                     # 写回时允许缩到的最小字号
X_RIGHT_GUARD = 560.0                    # x0 ≥ 560 一律跳过（右栏保险）
RATIO_LO, RATIO_HI = 0.35, 4.5           # 硬闸门：CJK 字数 / 英文词数
BAND_LO, BAND_HI = 1.2, 3.5              # 只用于并列时的二次判决
EDGE_TOP, EDGE_BOTTOM = 80.0, 720.0      # 只有页边附近的块才尝试跨页配对
MAX_LINES_IN_PROMPT = 40                 # 单段进提示词的英文/中文行数上限（防异常块）

# --------------------------------------------------------------------------
# 提示词：两个方向各一份。核心是「修订模式」——没问题的句子保持原样。
# --------------------------------------------------------------------------
REVISE_TO_DEEP_PROMPT = """你是一位学术论文译文的修订编辑，工作方式是「修订」而不是「重译」。用户会逐段给你【英文原文】和【已有中文译文】（来自机器翻译，可能有漏译、误译、术语不统一或整段没翻）。

请在【已有中文译文】的基础上做**最小必要修订**，输出修订后的中文正文。要求：
1. 逐句核对英文原文与已有中文译文。凡是英文里有、中文里缺失的内容必须补回来——尤其是数字、单位、量纲、上下标、变量名、公式编号、图表编号、文献引用编号。例：英文写 "a 61 × 7 rectangular grid" 而中文只写「矩形网格」，必须补成「61 × 7 的矩形网格」；英文一整句在中文里完全没出现，要把它译出并放到正确位置。
2. 修正误译与语序不通之处，统一术语；把仍然留在中文里的英文片段译成中文。
3. **没有问题的句子必须原样保留**，不要为了不同而改写、润色、扩写或删减。这是修订模式的核心。
4. 原文里的 <m>、</m>、<n>、<b>、<i> 是排版占位标记：必须原样保留，不要当作正文，不要翻译、删除、新增或移动。
5. 英文原文是按 PDF 方块给的，可能比本段中文**多出相邻句子**（PDF 常把相邻几段并成一块）。你只需修订与【已有中文译文】对应的那部分：既不要漏掉英文里对应本段的内容，也不要把相邻句子的内容搬进本段造成重复。若给出了[同一段英文的其它中文块]，说明这一段英文被 PDF 拆成了几块中文，那几块已单独处理——本段只补本段缺的，绝不重复它们的内容：例如别块已译出「我们的目标是通过这个简单的基准问题…」时，本段就不要从「我们的目标是…」重新写一遍。本段中文若以逗号、顿号结尾或结尾没有任何标点，通常说明下半句在紧随其后的中文块里：此时保持半句形态，不要加句末句号、不要把下半句补出来（提示里会说明）；只有在没有这种提示、且英文上下文明确表明本句被截断时，才可顺着英文把这一句补完，但仍不得把别块的内容整段搬来。
6. 保留原有段落结构与句末标点；不要添加解释、标题、序号、Markdown 标记或换行以外的排版。
7. 若你判断给出的英文原文与本段中文根本不是同一段内容（例如英文其实是图注/表注，或明显属于别的小节、别的公式说明），就把【已有中文译文】**原样返回**，一个字都不要改——宁可不改，不可改错。
8. 只输出修订后的中文正文，不要重复英文原文，不要输出任何说明。"""

REVISE_TO_FAST_PROMPT = """你是一位科普编辑，负责把学术论文的中文译文改写成**更简短、更通俗**的中文（面向普通读者的快速版）。用户会逐段给你【英文原文】和【现有中文译文】（学术腔较重）。

请在【现有中文译文】的基础上改写，输出改写后的中文正文。要求：
1. 信息量必须完全不变：**不得新增**任何英文原文里没有的信息，不得补充解释、举例、背景或评价。
2. 长度必须**变短**：在意思不变的前提下把话说短，删掉冗余修饰、重复和可有可无的连接词；输出应明显短于现有译文。
3. 用词通俗化：改掉生硬的学术腔，但不改变专业含义，术语仍要准确。
4. 数字、单位、变量名、公式编号、图表编号必须一个不少地保留。
5. 没有把握改得更好的句子**原样保留**，不要为了改而改。
6. <m>、</m>、<n> 这类占位标记原样保留。
7. 若给出了[同一段英文的其它中文块]，说明这段英文被 PDF 拆成了几块中文，那几块已单独处理：本段不要重复它们的内容，也不要因为看到更长的英文就把本段写长。
8. 若你判断给出的英文原文与本段中文根本不是同一段内容（例如英文其实是图注/表注，或明显属于别的小节），就把【现有中文译文】**原样返回**，一个字都不要改。
9. 只输出改写后的中文正文，不要任何解释或标记。"""

PROMPTS = {'deep': REVISE_TO_DEEP_PROMPT, 'fast': REVISE_TO_FAST_PROMPT}


# --------------------------------------------------------------------------
# ① 取块 / 候选过滤
# --------------------------------------------------------------------------
def cjk_count(s: str) -> int:
    return len(CJK_RE.findall(s))


def latin_ratio(s: str) -> float:
    return len(LAT_RE.findall(s)) / max(1, len(s))


def n_words(s: str) -> int:
    return len(WORD_RE.findall(s))


def join_lines(parts):
    """行→块文本：中英相邻不加空格，拉丁相邻加空格（中英混排的块也基本正确）。"""
    out = ''
    for i, t in enumerate(parts):
        if i == 0:
            out = t
            continue
        prev = out[-1] if out else ''
        nxt = t[0] if t else ''
        if cjk_count(prev) or cjk_count(nxt):
            out += t
        else:
            out += ' ' + t
    return out


def page_blocks(page):
    """页内所有块（含图片），保持 get_text('dict') 的内容流顺序。"""
    out = []
    for i, b in enumerate(page.get_text('dict')['blocks']):
        bb = pymupdf.Rect(b['bbox'])
        if b.get('type') == 1:
            out.append(dict(kind='image', idx=i, bbox=bb, text='', size=0.0, lines=[],
                            first_x0=bb.x0, nlines=0, h=bb.height, cy=(bb.y0 + bb.y1) / 2))
            continue
        lines = []
        for l in b['lines']:
            t = ''.join(s['text'] for s in l['spans'])
            if t.strip():
                lb = pymupdf.Rect(l['bbox'])
                lines.append(dict(t=t, x0=lb.x0, y0=lb.y0, y1=lb.y1,
                                  size=max(s['size'] for s in l['spans'])))
        lines = lines[:MAX_LINES_IN_PROMPT]
        if not lines:
            continue
        out.append(dict(kind='text', idx=i, bbox=bb, text=join_lines([x['t'] for x in lines]),
                        size=max(x['size'] for x in lines), lines=lines,
                        first_x0=lines[0]['x0'],
                        nlines=len(lines), h=bb.height, cy=(bb.y0 + bb.y1) / 2))
    return out


# --- 英文上下文窗口 ------------------------------------------------------
SENT_END_RE = re.compile(r'[.?!:]["\'\)\]]*\s*$')


def en_join(parts):
    """英文行拼接：行尾连字符接合，其余加空格。"""
    out = ''
    for t in parts:
        t = t.strip()
        if not t:
            continue
        if not out:
            out = t
        elif out.endswith('-'):
            out = out[:-1] + t
        else:
            out += ' ' + t
    return out


def _extend_fwd(lines, i1):
    while i1 < len(lines) - 1 and not SENT_END_RE.search(lines[i1]['t'].strip()):
        i1 += 1
    return i1


def _extend_back(lines, i0):
    while i0 > 0 and not SENT_END_RE.search(lines[i0 - 1]['t'].strip()):
        i0 -= 1
    return i0


def en_context(e, z, gy0, gy1, sent=True):
    """取该中文块对应的英文上下文。

    英文 PDF 的块常把好几段并成一个大块，直接用整块会让模型看到邻居段落的内容。
    做法：在「本英文块所服务的中文块组」的 y 区间与该英文块的 y 区间之间做线性映射，
    取映射窗口内的英文行，向两侧多带 1 行作为缓冲。
    sent=True 时再收敛到句边界（一对一配对用；此时整块本来就是一段话）。
    sent=False 时不做句扩展——英文大块里一行往往不是一句，句扩展会把整块都吃掉，
    失去「按比例切窗」的意义。
    """
    lines = e.get('lines') or []
    if len(lines) <= 1 or gy1 - gy0 < 1.0:
        return e['text']
    ey0, ey1 = e['bbox'].y0, e['bbox'].y1
    if ey1 - ey0 < 1.0:
        return e['text']
    span = float(gy1 - gy0)
    f0 = (z['bbox'].y0 - gy0) / span
    f1 = (z['bbox'].y1 - gy0) / span
    ta = ey0 + max(0.0, f0) * (ey1 - ey0)
    tb = ey0 + max(0.0, f1) * (ey1 - ey0)
    idx = [k for k, l in enumerate(lines) if l['y1'] > ta - 1.0 and l['y0'] < tb + 1.0]
    if not idx:
        return e['text']
    i0, i1 = idx[0], idx[-1]
    i0 = max(0, i0 - 1)
    i1 = min(len(lines) - 1, i1 + 1)
    if sent:
        i0, i1 = _extend_back(lines, i0), _extend_fwd(lines, i1)
    got = en_join([l['t'] for l in lines[i0:i1 + 1]])
    if len(got) < 25:                     # 窗口塌陷 → 退回整块，宁多勿缺
        return e['text']
    return got


def reflike(t: str) -> bool:
    """参考文献条目启发式（很窄，避免误伤正文）。"""
    if REF_RE.match(t):
        return True
    if URL_RE.search(t):
        return True
    if len(CJK_RE.findall(t)) < max(4, 0.25 * len(t)) and re.search(r'\b(19|20)\d{2}\b', t) \
            and t.count(',') >= 4:
        return True
    return False


def zh_candidate(b, min_cjk, include_tables):
    """中文候选块。返回 (ok, reason)。"""
    if b['kind'] != 'text':
        return False, 'image'
    if b['bbox'].x0 >= X_RIGHT_GUARD:
        return False, 'right-margin'
    if not include_tables and b['size'] < MIN_SIZE_BODY:
        return False, 'small-font(%.1f)' % b['size']
    c = cjk_count(b['text'])
    if c < min_cjk:
        return False, 'few-cjk(%d)' % c
    nz = len(re.sub(r'\s', '', b['text']))
    if c / max(1, nz) < 0.25:
        return False, 'formula-like'
    if reflike(b['text']):
        return False, 'reference-like'
    return True, ''


def en_candidate(b, include_tables):
    """英文候选块。返回 (ok, reason)。"""
    if b['kind'] != 'text':
        return False, 'image'
    t = b['text']
    if len(t) < 20:
        return False, 'too-short'
    if b['bbox'].x0 >= X_RIGHT_GUARD:
        return False, 'right-margin'
    if not include_tables and b['size'] < MIN_SIZE_BODY:
        return False, 'small-font(%.1f)' % b['size']
    if latin_ratio(t) < 0.5:
        return False, 'low-latin'
    if cjk_count(t) > 0.25 * len(t):
        return False, 'mostly-cjk'
    if b['bbox'].y0 < 50 and len(t) < 70:
        return False, 'header'
    if b['bbox'].y1 > 745 and len(t) < 70:
        return False, 'footer'
    if URL_RE.search(t):
        return False, 'url'
    if reflike(t):
        return False, 'reference-like'
    return True, ''


# --------------------------------------------------------------------------
# ② 配对：同页单调不交叉最大匹配
# --------------------------------------------------------------------------
def tolerance(z, e):
    h = max(z['h'], e['h'])
    return max(30.0, 0.8 * h + 12.0)


def pair_cost(z, e):
    """可行则返回 (距离, 区间偏离量)，否则 None。"""
    d = abs(z['cy'] - e['cy'])
    if d > max(60.0, 1.5 * tolerance(z, e)):
        return None
    ratio = cjk_count(z['text']) / max(1, n_words(e['text']))
    if ratio < RATIO_LO or ratio > RATIO_HI:
        return None
    pen = 0.0
    if ratio < BAND_LO:
        pen = BAND_LO - ratio
    elif ratio > BAND_HI:
        pen = ratio - BAND_HI
    return d, pen


def align(zh, en):
    """单调不交叉最大匹配 DP。

    目标（字典序）：① 匹配数最多 ② 合理区间偏离量总和最小 ③ 距离总和最小。
    返回 (pairs, unpaired_zh_idx, unpaired_en_idx)，pairs 为 (zi, ei) 列表。
    """
    n, m = len(zh), len(en)
    dp = [[(0, 0.0, 0.0)] * (m + 1) for _ in range(n + 1)]
    bt = [[None] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            best, arg = dp[i - 1][j], ('skip_z',)
            if dp[i][j - 1] > best:
                best, arg = dp[i][j - 1], ('skip_e',)
            c = pair_cost(zh[i - 1], en[j - 1])
            if c is not None:
                d, pen = c
                prev = dp[i - 1][j - 1]
                cand = (prev[0] + 1, prev[1] - pen, prev[2] - d)
                if cand > best:
                    best, arg = cand, ('pair',)
            dp[i][j], bt[i][j] = best, arg
    pairs, uz, ue = [], set(range(n)), set(range(m))
    i, j = n, m
    while i > 0 and j > 0:
        a = bt[i][j]
        if a[0] == 'pair':
            pairs.append((i - 1, j - 1))
            uz.discard(i - 1)
            ue.discard(j - 1)
            i, j = i - 1, j - 1
        elif a[0] == 'skip_z':
            i -= 1
        else:
            j -= 1
    pairs.reverse()
    return pairs, sorted(uz), sorted(ue)


def x_overlap(a, b):
    """水平重叠占较窄者的比例。"""
    lo, hi = max(a.x0, b.x0), min(a.x1, b.x1)
    if hi <= lo:
        return 0.0
    return (hi - lo) / max(1.0, min(a.x1 - a.x0, b.x1 - b.x0))


def attach_remaining(zc, ec, pairs, uz, max_reuse, strict=True, cap=None):
    """把单调匹配剩下的中文块挂到「纵向包住它」的英文大块上（多对一）。

    英文 PDF 常把好几段并进一个块（实测 p1 摘要块 288–415pt 覆盖 3 个中文段），
    一对一匹配会丢掉一半段落。这里对仍未配对的中文块做受控的一对多补齐：
      · 中文块 y 区间必须被英文块 y 区间包住（±15pt）；
      · 水平重叠 ≥ 0.5（防串栏）；
      · strict=True 仍要过 pair_cost 的距离/字数比闸门；
      · 每个英文块最多服务 cap 个中文块（默认 max_reuse，含一对一的那个）。
    strict=False 是兜底档：短中文片段对整段英文的字数比必然很低，字数比闸门
    在这里没有意义（纵向包住已经是更强的位置证据），只限制距离不能太离谱。
    仍不满足的一律不配（宁可不改，不可改错）。
    """
    cap = max_reuse if cap is None else cap
    attach = {}
    used = {}
    for zi, q, ei in pairs:
        used[(q, ei)] = used.get((q, ei), 0) + 1
    for zi in uz:
        z = zc[zi]
        cands = []
        for ei, e in enumerate(ec):
            if used.get((e['page'], ei), 0) >= cap:
                continue
            if x_overlap(z['bbox'], e['bbox']) < 0.5:
                continue
            if z['bbox'].y0 < e['bbox'].y0 - 15.0 or z['bbox'].y1 > e['bbox'].y1 + 15.0:
                continue
            c = pair_cost(z, e)
            if strict:
                if c is None:
                    continue
                d = c[0]
            else:
                d = c[0] if c is not None else abs(z['cy'] - e['cy'])
                if d > max(90.0, 2.5 * tolerance(z, e)):
                    continue
            inside = 0 if (z['bbox'].y0 >= e['bbox'].y0 and z['bbox'].y1 <= e['bbox'].y1) else 1
            cands.append((inside, d, ei))
        if not cands:
            continue
        inside, d, ei = min(cands)
        attach[zi] = ei
        k = (ec[ei]['page'], ei)
        used[k] = used.get(k, 0) + 1
    return attach


def nearest_en(z, en, pages_en):
    """未配对中文块的「最接近英文」记录（仅为人工核对，不参与修订）。"""
    pool = [(e, abs(z['cy'] - e['cy'])) for e in en]
    if pages_en:
        pool += [(e, 60.0 + abs(z['cy'] - e['cy'])) for e in pages_en]
    pool.sort(key=lambda x: x[1])
    out = []
    for e, d in pool[:3]:
        out.append(dict(en=e['text'], en_dist=round(d, 1), page=e['page'],
                        size=round(e['size'], 1), bbox=[round(v, 1) for v in e['bbox']]))
    return out


def build_pairs(en_doc, zh_doc, pages, args):
    """返回 (segments, unpaired, stats)。segments 已按阅读顺序排好。"""
    per_page = {}
    unpaired = []
    all_zh, all_en = {}, {}
    for p in pages:
        ez = page_blocks(en_doc[p])
        zz = page_blocks(zh_doc[p])
        all_zh[p] = zz
        all_en[p] = ez
        zc = [b | dict(page=p) for b in zz if zh_candidate(b, args.min_cjk, args.include_tables)[0]]
        ec = [b | dict(page=p) for b in ez if en_candidate(b, args.include_tables)[0]]
        prs, uz, ue = align(zc, ec)
        modes = {(i, p, j): 'pair' for i, j in prs}
        # 一对多补齐：英文大块可以同时服务它纵向包住的多个中文段
        at = attach_remaining(zc, ec, [(i, p, j) for i, j in prs], uz, args.max_reuse)
        for zi, ei in at.items():
            prs.append((zi, ei))
            uz.remove(zi)
            modes[(zi, p, ei)] = 'attach'
        # 兜底档：严格闸门 + 占用上限后仍剩的中文块，只要同栏且被英文块的 y 区间
        # 包住就挂上去（不看字数比）。位置包含比距离更能说明「它属于这一段」。
        cap2 = max(args.max_reuse, 8)
        at2 = attach_remaining(zc, ec, [(i, p, j) for i, j in prs], uz,
                               cap2, strict=False, cap=cap2)
        for zi, ei in at2.items():
            prs.append((zi, ei))
            uz.remove(zi)
            modes[(zi, p, ei)] = 'rescue'
        # pairs 统一存 (zh 下标, 英文所在页, 英文下标)，便于跨页救援
        per_page[p] = dict(zc=zc, ec=ec, pairs=[(i, p, j) for i, j in prs],
                           uz=sorted(uz), ue=ue, attach=len(at), rescue=len(at2),
                           modes=modes)

    # 跨页救援：只针对页边附近、仍未配对的中文块
    for p in pages:
        st = per_page[p]
        for zi in list(st['uz']):
            z = st['zc'][zi]
            if not (z['bbox'].y0 < EDGE_TOP or z['bbox'].y1 > EDGE_BOTTOM):
                continue
            for q in (p - 1, p + 1):
                if q not in per_page:
                    continue
                ot = per_page[q]
                cands = [(j, c) for j in ot['ue']
                         for c in [pair_cost(z, ot['ec'][j])] if c is not None]
                if not cands:
                    continue
                j, c = min(cands, key=lambda x: (x[1][1], x[1][0]))
                st['pairs'].append((zi, q, j))
                st['modes'][(zi, q, j)] = 'cross-page'
                st['uz'].remove(zi)
                ot['ue'].remove(j)
                break

    # --limit：先按阅读顺序截出「本次真正会修订」的段落集合，再据此算兄弟块/下方块。
    # 否则被截掉、本次根本不动的段落会被误当成「已单独处理」，模型就会重复翻译或漏译。
    order = []
    for p in pages:
        for zi, q, ei in per_page[p]['pairs']:
            order.append((p, zi, q, ei))
    order.sort(key=lambda t: (t[0], per_page[t[0]]['zc'][t[1]]['idx']))
    if getattr(args, 'limit', None):
        order = order[:args.limit]
    keep = {(p, zi) for p, zi, q, ei in order}

    segments = []
    for p in pages:
        st = per_page[p]
        zc = st['zc']
        # 每个英文块服务的中文块组 → 组 y 区间（用于线性映射取英文上下文）。
        # 只把「本次也会修订」的兄弟块算进组里：同组兄弟会互相提示别重复。
        pairs_now = [(zi, q, ei) for zi, q, ei in st['pairs'] if (p, zi) in keep]
        groups = {}
        for zi, q, ei in pairs_now:
            groups.setdefault((q, ei), []).append(zi)
        for zi, q, ei in pairs_now:
            z, e = zc[zi], per_page[q]['ec'][ei]
            g = groups[(q, ei)]
            gy0 = min(zc[i]['bbox'].y0 for i in g)
            gy1 = max(zc[i]['bbox'].y1 for i in g)
            ctx = en_context(e, z, gy0, gy1, sent=False) if len(g) > 1 else e['text']
            sib = [(zc[i]['idx'], zc[i]['text']) for i in g if i != zi] if len(g) > 1 else []
            tgt = {i for i, _, _ in pairs_now}
            below = [(zz['idx'], zz['text']) for i, zz in enumerate(zc)
                     if i not in tgt and x_overlap(zz['bbox'], z['bbox']) >= 0.5
                     and z['bbox'].y1 - 2.0 <= zz['bbox'].y0 <= z['bbox'].y1 + 9.0]
            below.sort(key=lambda t: t[0])
            below = below[:2]
            segments.append(dict(
                page=p + 1, zh_idx=zi, en_idx=ei, en_page=q + 1,
                zh_stream=z['idx'], en_stream=e['idx'],
                mode=[st['modes'].get((zi, q, ei), 'pair')] + (['cross%+d' % (q - p)] if q != p else []),
                cross_page=q - p, en_shared=len(g), en_ctx_len=len(ctx), sib=sib, below=below,
                en=ctx, en_block=e['text'], zh_old=z['text'],
                en_bbox=[round(v, 2) for v in e['bbox']], zh_bbox=[round(v, 2) for v in z['bbox']],
                size=round(z['size'], 2), first_x0=round(z['first_x0'], 2),
                zh_lines=z['nlines'], en_lines=e['nlines'],
                dist=round(abs(z['cy'] - e['cy']), 2),
                tol=round(tolerance(z, e), 2),
                ratio=round(cjk_count(z['text']) / max(1, n_words(e['text'])), 2),
            ))
        for zi in st['uz']:
            z = zc[zi]
            ne = nearest_en(z, st['ec'], per_page.get(p - 1, {}).get('ec') or
                            per_page.get(p + 1, {}).get('ec'))
            entry = dict(page=p + 1, zh=z['text'], zh_bbox=[round(v, 2) for v in z['bbox']],
                         size=round(z['size'], 2), zh_stream=z['idx'],
                         reason='no-feasible-en', en=None, en_dist=None)
            if ne:
                entry['en'] = ne[0]['en']
                entry['en_dist'] = ne[0]['en_dist']
                entry['en_near'] = ne
            unpaired.append(entry)

    segments.sort(key=lambda s: (s['page'], s['zh_stream']))
    dists = sorted(s['dist'] for s in segments)
    stats = dict(pairs=sum(len(per_page[p]['pairs']) for p in pages), to_revise=len(segments),
                 unpaired=len(unpaired),
                 zh_cand=sum(len(per_page[p]['zc']) for p in pages),
                 en_cand=sum(len(per_page[p]['ec']) for p in pages),
                 per_page={p + 1: dict(zh=len(per_page[p]['zc']), en=len(per_page[p]['ec']),
                                       pairs=len(per_page[p]['pairs']),
                                       rescue=per_page[p]['rescue'],
                                       unpaired=len(per_page[p]['uz'])) for p in pages})
    if dists:
        stats.update(dist_median=dists[len(dists) // 2], dist_mean=round(sum(dists) / len(dists), 1),
                     dist_p90=dists[min(len(dists) - 1, int(0.9 * len(dists)))], dist_max=dists[-1])
    return segments, unpaired, stats


# --------------------------------------------------------------------------
# ③ 模型修订
# --------------------------------------------------------------------------
def get_gateway():
    """兼容 run_translate.gateway 的两种签名（gateway() / gateway(prefs)），不重复实现取网关。"""
    import inspect
    try:
        n = len([p for p in inspect.signature(gateway).parameters.values()
                 if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) and p.default is p.empty])
    except (TypeError, ValueError):
        n = 0
    if n == 0:
        return gateway()
    if find_prefs is None:
        raise SystemExit('run_translate.gateway 需要 prefs 参数，但该模块没有 find_prefs；'
                         '请升级 work\\run_translate.py 或手动指定。')
    return gateway(find_prefs())


def llm_chat(base, key, model, system, user):
    body = {"model": model, "temperature": 0.2,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "max_tokens": 4096}
    req = urllib.request.Request(
        base.rstrip('/') + "/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            d = json.loads(r.read().decode('utf-8', 'replace'))
    except urllib.error.HTTPError as ex:
        raw = ex.read()[:300].decode('utf-8', 'replace')
        return '', {}, time.time() - t0, 'HTTP %s %s' % (ex.code, raw)
    except Exception as ex:                                   # noqa: BLE001
        return '', {}, time.time() - t0, repr(ex)[:200]
    ch = (d.get('choices') or [{}])[0]
    txt = ((ch.get('message') or {}).get('content') or '').strip()
    usage = d.get('usage') or {}
    err = None if txt else 'empty-output(finish=%s)' % ch.get('finish_reason')
    return txt, usage, time.time() - t0, err


def sib_note(s):
    """把「同一英文块的兄弟中文块」和「紧邻但本次不修订的中文块」告诉模型，避免重复翻译。

    第二类是实测踩出来的：英文大块常跨到下一段，而中文那边被切成两个块，
    只有前一块配上了英文（后一块 unpaired、保持原样）。模型看到完整英文就会
    把后一块的句子也翻一遍，于是页面上同一句出现两遍
    （deep mono p6：新文本写「…无论板的厚度如何」，紧跟着的未修订块还是
    「而不管板的厚度如何。」）。
    """
    out = ''
    sib = s.get('sib') or []
    if sib:
        out += ('\n[同一段英文的其它中文块（已单独处理，绝对不要把它们的内容重复写进本段）]\n'
                + '\n'.join('  块%d: %s' % (i, t) for i, t in sib))
    below = s.get('below') or []
    if below:
        out += ('\n[紧随其后、本次保持原样的中文块——它已经把这层意思写出来了，'
                '本段不要再重复翻译英文里对应的那部分内容]\n'
                + '\n'.join('  下邻块%d: %s' % (i, t) for i, t in below))
    # 半句块：中文被 PDF 从句子中间切开，下半句在兄弟/下邻块里。实测让模型「补完这句」
    # 会和保持原样的邻块撞车（p6 zh#5 补出「…在薄结构上的性能。」，紧接的下邻块又是
    # 「上的性能，并量化…」）。所以明确要求保持半句形态。
    is_frag = bool(s.get('en_shared', 1) > 1
                   and not re.search(r'[。！？；：，、]$', s['zh_old'].strip()))
    if is_frag and (sib or below):
        out += ('\n[本段是同一段英文被 PDF 从句子中间切开的上半句：请保持半句形态，'
                '不要在结尾补句号，也不要把下半句补出来——下半句在紧随其后的中文块里]')
    return out


def build_user(items, to):
    parts = []
    for i, (en, zh, note) in enumerate(items, 1):
        parts.append("【%d】\n[英文原文]\n%s\n[已有中文译文]\n%s%s\n" % (i, en, zh, note))
    tail = ("\n请按上面的编号逐段输出修订后的中文。格式：单独一行写「【编号】」，"
            "紧接着是该段的中文正文。不要重复英文原文，不要输出解释、注释或额外说明。")
    if to == 'fast':
        tail += "\n记住：每段都必须比「已有中文译文」更短。"
    return '\n'.join(parts) + tail


def parse_batch(text, n):
    """按 【编号】 切分；编号/段数对不上就返回 None（调用方退回逐段）。"""
    if not text or not text.strip():
        return None
    marks = list(re.finditer(r'【\s*(\d+)\s*】', text))
    if not marks:
        return [text.strip()] if n == 1 else None
    out = {}
    for k, m in enumerate(marks):
        end = marks[k + 1].start() if k + 1 < len(marks) else len(text)
        out[int(m.group(1))] = text[m.end():end].strip()
    if sorted(out) != list(range(1, n + 1)):
        return None
    res = [out[i] for i in range(1, n + 1)]
    if any(not x for x in res):
        return None
    return [clean_out(x) for x in res]


def clean_out(t: str) -> str:
    t = t.strip()
    t = re.sub(r'^```[a-zA-Z]*\s*', '', t)
    t = re.sub(r'\s*```$', '', t)
    t = re.sub(r'^(中文|译文|修订稿|修订后|revised)[:：]?\s*$', '', t, flags=re.I)
    return t.strip()


def valid_out(new, old):
    """防污染：原本有中文的输出不该变成纯英文/空。"""
    if not new or len(new) < 2:
        return False
    if cjk_count(old) >= 4 and cjk_count(new) == 0:
        return False
    return True


def alloc_usage(usage, items, outs):
    p = int(usage.get('prompt_tokens') or 0)
    c = int(usage.get('completion_tokens') or 0)
    ip = [len(a) + len(b) + len(c) for a, b, c in items] or [1]
    oc = [max(1, len(o)) for o in outs] or [1]
    tp, tc = max(1, sum(ip)), max(1, sum(oc))
    return [dict(prompt=round(p * x / tp), completion=round(c * y / tc), estimated=True)
            for x, y in zip(ip, oc)]


def run_llm(segments, args, base, key, model):
    """并发跑批；批内解析失败 → 逐段单请求（记 fallback_single）。"""
    system = PROMPTS[args.to]
    batches = [segments[i:i + args.batch] for i in range(0, len(segments), args.batch)]
    counters = dict(fallback_single=0, retry_empty=0)
    usage_tot = dict(prompt=0, completion=0)
    results = [None] * len(segments)

    def handle(batch_idx, bi):
        segs = batches[batch_idx]
        items = [(s['en'], s['zh_old'], sib_note(s)) for s in segs]
        user = build_user(items, args.to)
        txt, usage, secs, err = llm_chat(base, key, model, system, user)
        if err and 'empty-output' in (err or ''):
            counters['retry_empty'] += 1
            txt, usage, secs, err = llm_chat(base, key, model, system, user)
        outs, per = None, None
        if not err:
            outs = parse_batch(txt, len(segs))
            if outs is not None:
                per = alloc_usage(usage, items, outs)
        if outs is None:
            # 退回逐段
            counters['fallback_single'] += 1
            outs, per = [], []
            for s in segs:
                u2 = build_user([(s['en'], s['zh_old'], sib_note(s))], args.to)
                t2, us2, se2, e2 = llm_chat(base, key, model, system, u2)
                if e2 and 'empty-output' in (e2 or ''):
                    counters['retry_empty'] += 1
                    t2, us2, se2, e2 = llm_chat(base, key, model, system, u2)
                got = None
                if not e2:
                    got = parse_batch(t2, 1)
                    got = got[0] if got else (clean_out(t2) or None)
                if got is None or not valid_out(got, s['zh_old']):
                    outs.append(None)
                    per.append(dict(prompt=int((us2 or {}).get('prompt_tokens') or 0),
                                    completion=int((us2 or {}).get('completion_tokens') or 0),
                                    error=e2 or 'invalid-output'))
                else:
                    outs.append(got)
                    per.append(dict(prompt=int((us2 or {}).get('prompt_tokens') or 0),
                                    completion=int((us2 or {}).get('completion_tokens') or 0),
                                    estimated=False))
                usage_tot['prompt'] += per[-1]['prompt']
                usage_tot['completion'] += per[-1]['completion']
            secs = secs or 0.0
        else:
            usage_tot['prompt'] += int((usage or {}).get('prompt_tokens') or 0)
            usage_tot['completion'] += int((usage or {}).get('completion_tokens') or 0)
        return batch_idx, outs, per, secs, err

    with cf.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as ex:
        futs = [ex.submit(handle, k, b) for k, b in enumerate(batches)]
        for f in cf.as_completed(futs):
            k, outs, per, secs, err = f.result()
            off = sum(len(b) for b in batches[:k])
            for n, s in enumerate(batches[k]):
                results[off + n] = dict(out=outs[n], usage=(per or [{}] * len(batches[k]))[n],
                                        seconds=round(secs / max(1, len(batches[k])), 1),
                                        batch=k + 1, error=err)
    return results, counters, usage_tot


# --------------------------------------------------------------------------
# ④ 写回原位
# --------------------------------------------------------------------------
def bg_for(page, rect):
    """有色表格底纹时用其颜色做擦除底色，否则白（同 patch_deep_text.py）。"""
    best = None
    for g in page.get_drawings():
        if g.get('fill') is None:
            continue
        gr = pymupdf.Rect(g['rect'])
        if gr.contains(rect) and (best is None or gr.get_area() < best[0].get_area()):
            best = (gr, g['fill'])
    if best is None:
        return (1, 1, 1)
    col = best[1]
    if min(col) > 0.985:
        return (1, 1, 1)
    return tuple(col)


def redact_rects(page, seg, blocks):
    """返回「本段自己的」抹字矩形**列表**：逐行一个，绝不取多行并集。

    教训一：抹字框只要比本段块框往下多出 0.8pt，就会把紧贴着的邻居块整行带走
    （deep mono p6 zh#7 的邻居「61 × 7 矩形网格进行训练。」实测消失，像素差里
    多出 366 个区外像素）。中文 mono 里邻居行的框常与本段行框互相咬合 1pt 以上，
    所以这里绝不对本段块框外扩。

    教训二（2026-11-22 整篇实测）：`search_for` 对跨行文本返回的是「每行一个」矩形，
    把它们并成一个框会得到一个纵跨多行的大矩形——夹在行间/行末的**上下标字形**
    （`10−6` 的 `−` 和 `6`、`w(1)` 的 `(1)`、`n_i` 的 `i`）会被一起抹掉。Gu 整篇
    实测因此消失 25 个小字号字形，其中 21 个连输出页文本层都找不回来。所以这里
    改成逐行分别抹，并对每个框单独夹回本段块框。
    """
    old = seg['zh_old']
    bb = pymupdf.Rect(seg['zh_bbox'])
    rects = []
    for probe in (old, old[:60] if len(old) > 60 else None):
        if not probe:
            continue
        try:
            rects = page.search_for(probe)
        except Exception:                                     # noqa: BLE001
            rects = []
        if rects:
            break
    how = 'search_for' if rects else 'bbox'
    clip = pymupdf.Rect(bb.x0 - 0.2, bb.y0, bb.x1 + 0.2, bb.y1)   # 不向下/向上扩
    out = []
    for r in (rects or [bb]):
        r = pymupdf.Rect(r) & clip
        if r.is_empty or r.width <= 0.5 or r.height <= 0.5:
            continue
        if not any(abs(r.x0 - o.x0) < 0.05 and abs(r.y0 - o.y0) < 0.05
                   and abs(r.x1 - o.x1) < 0.05 and abs(r.y1 - o.y1) < 0.05 for o in out):
            out.append(r)
    if not out:                                               # search_for 全落在块框外
        out, how = [bb], how + '+fallback_bbox'
    elif rects:
        how += '+per_line'
    return out, how


def below_tops(page, seg, blocks):
    """该块矩形下方「最近的其它块顶边」——只算水平有重叠的块（含图片），避免跨栏误判。"""
    bb = pymupdf.Rect(seg['zh_bbox'])
    tops = []
    for b in blocks:
        if b['kind'] == 'text' and abs(b['bbox'].x0 - bb.x0) < 0.5 and abs(b['bbox'].y0 - bb.y0) < 0.5:
            continue
        if b['bbox'].y0 < bb.y1 - 1.0:
            continue
        if bb.x1 <= b['bbox'].x0 + 1 or b['bbox'].x1 <= bb.x0 + 1:
            continue
        tops.append(b['bbox'].y0)
    tops.sort()
    return tops


def indent_info(seg, blocks):
    """段落首行缩进 → (用全角空格近似的缩进前缀, 正文左边距 base_x)。

    中文 mono 里首行缩进表现为「首行 x0 比同栏其余行/其余块大 ~2 个字宽」。
    左边距取同栏（水平重叠 ≥0.5）所有文本块的 x0 与本段非首行 x0 的最小值，
    这样续行才和原文对齐；只按首行 x0 写会让整段右移 2 个字。
    """
    bb = pymupdf.Rect(seg['zh_bbox'])
    same = [b['bbox'].x0 for b in blocks
            if b['kind'] == 'text' and x_overlap(b['bbox'], bb) >= 0.5
            and b['bbox'].y0 < bb.y1 + 2 and b['bbox'].y1 > bb.y0 - 2]
    lines = [b['lines'] for b in blocks
             if b['kind'] == 'text' and abs(b['bbox'].y0 - bb.y0) < 0.5
             and abs(b['bbox'].x0 - bb.x0) < 0.5]
    rest = [l['x0'] for ls in lines for l in ls[1:]]
    base = min(same + rest + [bb.x0]) if (same or rest) else bb.x0
    ind = seg.get('first_x0', bb.x0) - base
    size = seg['size']
    base = min(base, bb.x0)
    if ind >= 0.7 * size:
        return '\u3000' * max(1, int(round(ind / size))), base
    return '', base


_SCRATCH = None


def scratch_rc(text, box, size):
    """在与正式页面无关的空白页上试写，返回 insert_textbox 的 rc（>=0 表示放得下）。

    实测：insert_textbox 放不下时一个字都不写（返回负值 = 还差的净空高度）。
    所以写回前必须先预演，否则一旦抹掉旧文字又写不进去，就是静默丢字。
    """
    global _SCRATCH
    if _SCRATCH is None:
        _SCRATCH = pymupdf.open()
        _SCRATCH.new_page(width=595, height=842)
    page = _SCRATCH[0]
    if len(page.get_contents()):                     # 清掉上一次试写的字，保持空白
        page.add_redact_annot(page.rect)
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                             graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                             text=pymupdf.PDF_REDACT_TEXT_REMOVE)
    return page.insert_textbox(box, text, fontsize=size, fontname=FONT_IN_PDF,
                              fontfile=FONT, align=0, color=(0, 0, 0), lineheight=1.25)


def font_name_for(page):
    """挑一个本页还没被占用的字体资源名来嵌 msyh。

    坑：gu2d_deep_mono2.pdf 里本来就有一个叫 'FarEast' 的微软雅黑子集
    （之前 patch_deep_text.py 打进去的）。再 insert_textbox(fontname='FarEast',
    fontfile=msyh) 会**复用旧子集**：旧子集缺新字的 ToUnicode 映射，
    写出来的字能看、但抽取全是 \\x00（实测 p6 三段都变成一串 NUL）。
    换个没用过的名字才会真正嵌入新字体。
    """
    used = set()
    try:
        for f in page.get_fonts():
            used.add(f[4])
    except Exception:
        pass
    name, k = FONT_IN_PDF, 1
    while name in used:
        name = '%sRev%d' % (FONT_IN_PDF, k)
        k += 1
    return name


def write_back(doc, segments, report_pairs, args):
    """抹字 → 写新中文。返回 (fit 统计, 每段的写回信息)。

    分三段走：① 预演定档（不碰正式页面）→ ② 只抹「确定能写出」的段 → ③ 按预演结果写。
    预演都不成的段保留原文（fit=kept_old），宁可不改，不可丢字。
    """
    info = {}
    by_page = {}
    for i, (seg, rp) in enumerate(zip(segments, report_pairs)):
        if not rp.get('changed'):
            continue
        by_page.setdefault(seg['page'] - 1, []).append((i, seg))

    # ① 预演：为每段选出 (stage, size, box)；放不下就记 kept_old
    plans = {}
    for pidx, lst in sorted(by_page.items()):
        page = doc[pidx]
        blocks = page_blocks(page)
        for i, seg in lst:
            rp = report_pairs[i]
            bb = pymupdf.Rect(seg['zh_bbox'])
            tops = below_tops(page, seg, blocks)
            prefix, base = indent_info(seg, blocks)
            text = prefix + rp['zh_new']
            x1 = min(bb.x1 + 2.0, page.rect.width - 20.0)
            # 原框 = 段落自己的矩形；可扩框 = 向下扩到「下方最近块顶边 − 2pt」
            box_orig = pymupdf.Rect(base, bb.y0 - 0.5, x1, max(bb.y1, bb.y0 + seg['size']))
            ext_bottom = max(bb.y1, (tops[0] - 2.0) if tops else doc[pidx].rect.height - 30.0)
            box_ext = pymupdf.Rect(box_orig.x0, box_orig.y0, box_orig.x1, ext_bottom)
            shrink = sorted({round(seg['size'] - 0.25 * k, 2) for k in range(1, 9)} |
                            {round(MIN_SIZE_FLOOR, 2)}, reverse=True)
            shrink = [s for s in shrink if s <= seg['size'] and s >= MIN_SIZE_FLOOR - 1e-6]
            stages = [('ok', box_orig, [seg['size']]), ('shrunk', box_orig, shrink),
                      ('tight', box_ext, shrink), ('overflow', box_ext, [MIN_SIZE_FLOOR])]
            pick = None
            for stage, box, sizes in stages:
                if stage in ('tight', 'overflow') and box.height <= box_orig.height + 1e-6:
                    continue                       # 原框与可扩框一样高 → 无扩张空间
                for sz in sizes:
                    if sz < MIN_SIZE_FLOOR - 1e-6:
                        continue
                    if scratch_rc(text, box, sz) >= 0:
                        pick = (stage, round(sz, 2), pymupdf.Rect(box))
                        break
                if pick:
                    break
            plans[i] = dict(pick=pick, text=text, box_orig=box_orig, box_ext=box_ext,
                            prefix=prefix, base=base)

    # ② 抹字（只抹预演成功的段）。抹之前记下「不该动的块」的文字，写完后自检有没有被带走。
    pre = {}
    for pidx, lst in sorted(by_page.items()):
        page = doc[pidx]
        tgt = {tuple(round(v, 1) for v in seg['zh_bbox']) for _, seg in lst}
        items = []
        for b in page_blocks(page):
            if b['kind'] != 'text':
                continue
            if tuple(round(v, 1) for v in b['bbox']) in tgt:
                continue
            txt = re.sub(r'\s+', '', b['text'])
            if len(txt) >= 6:
                items.append(([round(v, 1) for v in b['bbox']], txt))
        pre[pidx] = items

    for pidx, lst in sorted(by_page.items()):
        page = doc[pidx]
        blocks = page_blocks(page)
        dirty = False
        for i, seg in lst:
            if plans[i]['pick'] is None:
                continue
            rects, how = redact_rects(page, seg, blocks)
            red = [[round(v, 2) for v in r] for r in rects]   # 逐行，每框已夹在本段块框内
            info.setdefault(i, {}).update(redact_how=how, redact=red)
            rp['redact'] = red
            rp['redact_how'] = how
            for r in rects:
                page.add_redact_annot(r, fill=bg_for(page, r))
            dirty = True
        if dirty:
            page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                                  graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                                  text=pymupdf.PDF_REDACT_TEXT_REMOVE)

    # ③ 按预演结果写
    for pidx, lst in sorted(by_page.items()):
        page = doc[pidx]
        fn = font_name_for(page)                       # 本页只嵌一次 msyh
        for i, seg in lst:
            rp = report_pairs[i]
            pl = plans[i]
            pick = pl['pick']
            rec = info.setdefault(i, {})
            rec.update(box_orig=[round(v, 1) for v in pl['box_orig']],
                       box_ext=[round(v, 1) for v in pl['box_ext']],
                       indent=len(pl['prefix']), base=round(pl['base'], 1))
            if pick is None:                            # 放不下 → 保留原文，不丢字
                rp['fit'] = 'kept_old'
                rp['fit_size'] = None
                rp['write_box'] = None
                rp['written'] = False
                rp['changed'] = False
                print('  !! p%d 新文本在 6pt 也放不下（原框 %.1fpt 高、可扩到 %.1fpt），'
                      '已保留原译文不写：%s'
                      % (seg['page'], pl['box_orig'].height, pl['box_ext'].height,
                         seg['zh_old'][:26]))
                continue
            stage, size, box = pick
            rc = page.insert_textbox(box, pl['text'], fontsize=size, fontname=fn,
                                     fontfile=FONT, align=0, color=(0, 0, 0), lineheight=1.25)
            if rc < 0:                                  # 预演与实写不一致（不该发生）
                print('  !! p%d 预演说能放下但实写失败 rc=%.2f，该段可能丢字，请人工检查'
                      % (seg['page'], rc))
            rec.update(fit=stage, fit_size=size, box=[round(v, 1) for v in box], rc=round(rc, 2))
            rp['fit'] = stage
            rp['fit_size'] = size
            rp['write_box'] = [round(v, 1) for v in box]
            rp['written'] = rc >= 0
            if stage == 'overflow':
                print('  !! p%d overflow：新文本只在 6pt + 下扩后放得下，请人工检查是否挤压下一段：%s'
                      % (seg['page'], seg['zh_old'][:26]))

    # ④ 丢字自检：写完再看一遍，非目标块的文字有没有被抹字带走
    lost = []
    for pidx, items in sorted(pre.items()):
        page = doc[pidx]
        whole = re.sub(r'\s+', '', page.get_text())
        for bb, txt in items:
            if txt[:24] not in whole:
                lost.append(dict(page=pidx + 1, bbox=bb, text=txt[:60]))
    if lost:
        print('  !! 丢字自检：有 %d 个未修改的块在写回后找不到文字（抹字框可能吃到了邻居）：' % len(lost))
        for x in lost[:8]:
            print('     p%d %s %s' % (x['page'], x['bbox'], x['text'][:40]))
    info['_lost'] = lost
    return info


# --------------------------------------------------------------------------
# 报告
# --------------------------------------------------------------------------
def print_diff(segments, report_pairs):
    print('\n' + '=' * 78)
    print('修订差异清单（只列 changed 的段落，每段截断 200 字）')
    print('=' * 78)
    n = 0
    for seg, rp in zip(segments, report_pairs):
        if not rp.get('changed'):
            continue
        n += 1
        print('[%d] p%-2d zh#%-3d %4.1fpt→%-5s fit=%-8s %4d→%-4d 字  dist=%.1f ratio=%.2f'
              % (n, seg['page'], seg['zh_stream'], seg['size'], rp.get('fit_size') or '-',
                 rp.get('fit') or '-', rp['zh_old_len'], rp['zh_new_len'],
                 seg['dist'], seg['ratio']))
        print('    旧: ' + rp['zh_old'][:200].replace('\n', ' '))
        print('    新: ' + (rp['zh_new'] or '')[:200].replace('\n', ' '))
    if not n:
        print('（没有段落发生变化）')


def main():
    ap = argparse.ArgumentParser(
        prog='revise_pdf.py',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description='修订档：在已有中文 mono 译文基础上逐段修订（--to deep 升级 / --to fast 降级）并写回原位。',
        epilog='''示例
  # 1) 免费验证配对（不调 LLM、不写 PDF）
  python -X utf8 revise_pdf.py gu2d_en.pdf gu2d_mono_fixed.pdf out.pdf --to deep \\
         --pages 6 --dry-run --report dry6.json
  # 2) 小规模真实修订（省钱调试，只改前 3 个已配对段落）
  python -X utf8 revise_pdf.py gu2d_en.pdf gu2d_mono_fixed.pdf out_p6.pdf --to deep \\
         --pages 6 --limit 3 --report p6.json
  # 3) 反向降级为快速版
  python -X utf8 revise_pdf.py gu2d_en.pdf gu2d_deep_mono2.pdf out_fast.pdf --to fast \\
         --pages 6 --limit 3 --report p6_fast.json
''')
    ap.add_argument('en_pdf', help='英文原文 PDF')
    ap.add_argument('zh_in_pdf', help='已有的中文译文 mono PDF（不要传带右栏批注的成品）')
    ap.add_argument('out_pdf', help='输出 PDF（--dry-run 时不写）')
    ap.add_argument('--to', choices=('deep', 'fast'), default='deep',
                    help='deep=在现有译文上升级为深度版；fast=降级为简短通俗快速版')
    ap.add_argument('--pages', default=None, help='只处理指定页，1 基，如 "1-3,5"')
    ap.add_argument('--dry-run', action='store_true',
                    help='只做配对与报告：不调用 LLM、不写 PDF（免费）')
    ap.add_argument('--report', default='revise_report.json', help='报告 JSON 路径')
    ap.add_argument('--batch', type=int, default=8, help='每条 LLM 请求塞几段（默认 8）')
    ap.add_argument('--min-cjk', type=int, default=8, help='中文候选块最少 CJK 字数（默认 8）')
    ap.add_argument('--jobs', type=int, default=2, help='并发请求数（默认 2）')
    ap.add_argument('--include-tables', action='store_true',
                    help='也修订小字号块（默认 <7pt 视为表内文字，跳过）')
    ap.add_argument('--max-reuse', type=int, default=4,
                    help='一个英文大块最多可服务几个中文段（英文 PDF 常把多段并成一块，默认 4）')
    ap.add_argument('--reuse-report', default=None,
                    help='复用上一次的报告 JSON 里的 zh_new 直接走写回，不再调用 LLM（省钱复跑/重排版用）')
    ap.add_argument('--limit', type=int, default=None, help='只修订前 N 个已配对段落（省钱调试）')
    args = ap.parse_args()

    # 参数/输入校验统一走 util（全仓约定：退出码 2）
    util.need_file(args.en_pdf, '英文原文')
    util.need_file(args.zh_in_pdf, '中文译文')
    util.check_in_out(args.zh_in_pdf, args.out_pdf)
    en_doc = pymupdf.open(args.en_pdf)
    zh_doc = pymupdf.open(args.zh_in_pdf)
    w = zh_doc[0].rect.width
    if w > 700:
        util.die('%s 页宽 %.1fpt > 700，看起来是带右栏批注的成品 PDF，不是 mono 译文。'
                 '请改用 *_mono*.pdf。' % (args.zh_in_pdf, w))
    if en_doc.page_count != zh_doc.page_count:
        util.warn('页数不同（en=%d zh=%d），按较小者处理' % (en_doc.page_count, zh_doc.page_count))
    npages = min(en_doc.page_count, zh_doc.page_count)
    pages = [p - 1 for p in util.parse_pages(args.pages, npages)] or list(range(npages))
    print('=' * 78)
    print('revise_pdf.py   en=%s' % args.en_pdf)
    print('                zh=%s' % args.zh_in_pdf)
    print('                to=%s  pages=%s  batch=%d  jobs=%d  min_cjk=%d  tables=%s  dry_run=%s'
          % (args.to, args.pages or 'ALL', args.batch, args.jobs, args.min_cjk,
             args.include_tables, args.dry_run))
    print('=' * 78)

    t0 = time.time()
    segments, unpaired, pstats = build_pairs(en_doc, zh_doc, pages, args)
    print('① 配对：页 %d 个 | 候选中文块 %d 段 / 候选英文块 %d 段 | 成功配对 %d 段 | 未配对中文块 %d 段'
          % (len(pages), pstats['zh_cand'], pstats['en_cand'], pstats['pairs'], pstats['unpaired']))
    if pstats['to_revise'] != pstats['pairs']:
        print('   本次实际修订 %d 段（--limit 截断）' % pstats['to_revise'])
    print('   逐页 (页: 中候选/英候选/配对/未配对)：%s'
          % '  '.join('%d: %d/%d/%d/%d' % (p, v['zh'], v['en'], v['pairs'], v['unpaired'])
                      for p, v in pstats['per_page'].items()))
    mcount = {}
    for s in segments:
        mcount[s['mode'][0]] = mcount.get(s['mode'][0], 0) + 1
    print('   本次修订的配对档位：%s'
          % '  '.join('%s %d' % (k, v) for k, v in sorted(mcount.items(), key=lambda x: -x[1])))
    if 'dist_median' in pstats:
        print('   y 距离：中位 %.1fpt 均值 %.1fpt P90 %.1fpt 最大 %.1fpt'
              % (pstats['dist_median'], pstats['dist_mean'], pstats['dist_p90'], pstats['dist_max']))
    for u in unpaired:
        print('   · unpaired p%d (%s) %r' % (u['page'], u['reason'], u['zh'][:44]))
        if u.get('en'):
            print('     ↳ 最近英文(%.1fpt)：%r' % (u['en_dist'], u['en'][:88]))
    if args.limit:
        segments = segments[:args.limit]
        print('   --limit %d → 本次只修订前 %d 个已配对段落' % (args.limit, len(segments)))

    # 每段的报告骨架
    report_pairs = []
    for s in segments:
        report_pairs.append(dict(
            page=s['page'], en=s['en'], zh_old=s['zh_old'], zh_new=None, changed=None,
            fit='skipped', tokens=None, seconds=None,
            zh_old_len=len(re.sub(r'\s', '', s['zh_old'])), zh_new_len=None,
            en_words=n_words(s['en']), zh_cjk=cjk_count(s['zh_old']),
            dist=s['dist'], tol=s['tol'], ratio=s['ratio'],
            size=s['size'], zh_bbox=s['zh_bbox'], en_bbox=s['en_bbox'],
            zh_stream=s['zh_stream'], mode=s['mode'], cross_page=s['cross_page'],
            en_shared=s['en_shared'], en_ctx_len=s['en_ctx_len'],
            # frag：本段中文是「同一段英文被 PDF 拆开的一块」（多对一配对），且旧译文
            # 结尾没有句末标点 → 它是半句，修订后不该明显变长（否则可能吞掉邻块内容）。
            frag=bool(s['en_shared'] > 1 and not re.search(r'[。！？；：，、]$', s['zh_old'].strip())),
            sib=[t[0] for t in s['sib']],
            below=[t[0] for t in s['below']],
            en_block=s['en_block']))

    counters = dict(fallback_single=0, retry_empty=0)
    usage_tot = dict(prompt=0, completion=0)
    llm_secs = 0.0
    fatal = None
    model_used = None
    if args.reuse_report and segments and not args.dry_run:
        old = json.loads(Path(args.reuse_report).read_text(encoding='utf-8'))
        idx = {(p['page'], p['zh_stream']): p for p in old.get('pairs', [])}
        hit = miss = 0
        for i, s in enumerate(segments):
            rp = report_pairs[i]
            op = idx.get((s['page'], s['zh_stream']))
            if not op or not op.get('zh_new') or not op.get('changed'):
                miss += 1
                continue
            rp['zh_new'] = op['zh_new']
            rp['zh_new_len'] = len(re.sub(r'\s', '', op['zh_new']))
            rp['changed'] = True
            rp['fit'] = 'pending'
            hit += 1
        print('② 模型修订：--reuse-report 复用 %s（命中 %d 段 / 本章节未命中 %d 段，本次不调用 LLM）'
              % (args.reuse_report, hit, miss))
    elif not args.dry_run and segments:
        api = get_gateway()
        base, key = api['apiUrl'], api['apiKey']
        model = model_used = api.get('model') or DEFAULT_MODEL
        print('② 模型修订：model=%s  gateway=%s  （%d 段 / %d 批）'
              % (model, base, len(segments), (len(segments) + args.batch - 1) // args.batch))
        results, counters, usage_tot = run_llm(segments, args, base, key, model)
        for i, s in enumerate(segments):
            rp = report_pairs[i]
            r = results[i] or {}
            rp['tokens'] = r.get('usage')
            rp['seconds'] = r.get('seconds')
            llm_secs += r.get('seconds') or 0.0
            new = r.get('out')
            if r.get('error') and not new:
                rp['fit'] = 'failed'
                rp['changed'] = False
                rp['zh_new'] = None
                if 'insufficient_user_quota' in (r['error'] or '') or 'HTTP 403' in (r['error'] or ''):
                    fatal = r['error']
                continue
            if new is None or not valid_out(new, s['zh_old']):
                rp['fit'] = 'failed'
                rp['changed'] = False
                print('   !! p%d 第 %d 段 输出无效/为空，保持原文' % (s['page'], i + 1))
                continue
            rp['zh_new'] = new
            rp['zh_new_len'] = len(re.sub(r'\s', '', new))
            same = re.sub(r'\s', '', new) == re.sub(r'\s', '', s['zh_old'])
            rp['changed'] = not same
            rp['fit'] = 'pending' if not same else 'unchanged'
        print('   完成：%d 批并发，fallback 逐段 %d 次，空返回重试 %d 次，耗时 %.1fs'
              % ((len(segments) + args.batch - 1) // args.batch, counters['fallback_single'],
                 counters['retry_empty'], llm_secs))
        if fatal:
            print('   !! LLM 额度不足：%s' % fatal)
            print('   !! 已把本页报告留在磁盘；余额恢复后原命令直接重跑即可（脚本不缓存失败结果）。')

    # 相邻 changed 段的重复检查（多对一补齐的副作用）：中文段落被 PDF 拆成多块，
    # 而英文是一个大块时，模型可能把整段话写进每一块 → 输出里出现重复段落。
    # 这里只标记 + 给出可操作的开关（--max-reuse 1 关闭多对一），不擅自删字。
    def _grams(s, n=10):
        s = re.sub(r'\s', '', s or '')
        return {s[k:k + n] for k in range(max(0, len(s) - n + 1))}

    for a in range(len(report_pairs)):
        ra = report_pairs[a]
        ra['dup_overlap'] = False
        if not ra.get('changed') or not ra.get('zh_new'):
            continue
        for b in range(a + 1, len(report_pairs)):
            rb = report_pairs[b]
            if rb['page'] != ra['page'] or rb['zh_stream'] - ra['zh_stream'] > 4:
                break
            if not rb.get('changed') or not rb.get('zh_new'):
                continue
            ov = _grams(ra['zh_new'], 10) & _grams(rb['zh_new'], 10)
            if len(ov) >= 3:
                ra['dup_overlap'] = rb['dup_overlap'] = True
                print('   ~ p%d zh#%d 与 zh#%d 新文本重复 %d 个 10-gram（多对一补齐副作用）'
                      % (ra['page'], ra['zh_stream'], rb['zh_stream'], len(ov)))
            break

    for rp in report_pairs:
        if rp.get('frag') and rp.get('changed') and rp.get('zh_new_len') \
                and rp['zh_new_len'] > 1.3 * rp['zh_old_len']:
            rp['frag_grew'] = True
            print('   ~ p%d zh#%d 是半句块但修订后长了 %.0f%%（%d→%d 字），'
                  '若与邻块重复可用 --max-reuse 1 关闭多对一补齐'
                  % (rp['page'], rp['zh_stream'],
                     100 * (rp['zh_new_len'] / rp['zh_old_len'] - 1),
                     rp['zh_old_len'], rp['zh_new_len']))

    changed = sum(1 for rp in report_pairs if rp['changed'])
    # 重复尾巴检查：中文段落被 PDF 拆成多块时，模型可能把「下一块」的内容也补进本块。
    # 这里只做标记，不改写：若本段新文本的结尾与同页下一个中文块的开头明显重合 → dup_tail。
    zh_all = []
    for p in pages:
        zh_all += [b | dict(page=p + 1) for b in page_blocks(zh_doc[p])]
    for rp in report_pairs:
        rp['dup_tail'] = False
        if not rp.get('changed') or not rp.get('zh_new'):
            continue
        nxt = [b for b in zh_all if b['page'] >= rp['page'] and b['bbox'].y0 > rp['zh_bbox'][3] - 1.0]
        if not nxt:
            continue
        nb = min(nxt, key=lambda b: (b['page'], b['bbox'].y0))
        norm = lambda x: re.sub(r'[\s。，、；：！？…（）()\[\]【】“”‘’"\'·]', '', x)
        a, b = norm(rp['zh_new']), norm(nb['text'])
        tail, head = a[-8:], b[:8]
        dup = bool(len(tail) >= 6 and (tail in head or head in tail))
        if not dup:                       # 允许「补了句号」这类差异：再看最长重合后缀/前缀
            for k in range(min(12, len(a), len(b)), 3, -1):
                if a[-k:] == b[:k]:
                    dup, tail, head = True, a[-k:], b[:k]
                    break
        if dup:
            rp['dup_tail'] = True
            print('   ~ p%d 段%d 尾巴与下一块开头重合（可能重复）：%r | %r'
                  % (rp['page'], rp['zh_stream'], tail, head))
    tight = overflow = 0
    lost_neighbours = []
    if not args.dry_run and changed:
        print('③ 写回原位：抹掉旧中文 → insert_textbox 写新中文（%d 段）' % changed)
        try:
            winfo = write_back(zh_doc, segments, report_pairs, args)
            lost_neighbours = winfo.get('_lost') or []
        except Exception as ex:                               # noqa: BLE001
            msg = repr(ex)
            if 'Permission denied' in msg or 'cannot remove file' in msg:
                util.die('无法写 %s（文件被其它程序占用）。请关闭 PDF 阅读器后重跑。' % args.out_pdf)
            raise
        changed = sum(1 for rp in report_pairs if rp['changed'])
        tight = sum(1 for rp in report_pairs if rp['fit'] == 'tight')
        overflow = sum(1 for rp in report_pairs if rp['fit'] == 'overflow')
        print('   fit：%s' % ', '.join(
            '%s=%d' % (k, sum(1 for rp in report_pairs if rp['fit'] == k))
            for k in ('ok', 'shrunk', 'tight', 'overflow', 'kept_old', 'unchanged', 'failed')))
        zh_doc.subset_fonts()
        util.atomic_save(zh_doc, args.out_pdf, garbage=4, deflate=True)
        print('   已写出 %s' % args.out_pdf)

    if args.dry_run:
        print('③ 写回：--dry-run 已跳过（不调用 LLM、不写 PDF）')
    print_diff(segments, report_pairs)

    total_secs = round(time.time() - t0, 1)
    changed = sum(1 for rp in report_pairs if rp['changed'])
    failed = sum(1 for rp in report_pairs if rp['fit'] == 'failed')
    kept_old = sum(1 for rp in report_pairs if rp['fit'] == 'kept_old')
    overwritten = sum(1 for rp in report_pairs if rp['fit'] == 'overflow')
    summary = dict(
        pairs=len(segments), changed=changed,
        unchanged=len(segments) - changed - failed - kept_old,
        unpaired=len(unpaired),
        failed=failed,
        tight=sum(1 for rp in report_pairs if rp['fit'] == 'tight'),
        overflow=overwritten, kept_old=kept_old,
        rescue=sum(1 for rp in report_pairs if 'rescue' in (rp.get('mode') or [])),
        lost_neighbours=len(lost_neighbours),
        dup_overlap=sum(1 for rp in report_pairs if rp.get('dup_overlap')),
        dup_tail=sum(1 for rp in report_pairs if rp.get('dup_tail')),
        fallback_single=counters['fallback_single'], retry_empty=counters['retry_empty'],
        total_prompt_tokens=usage_tot['prompt'], total_completion_tokens=usage_tot['completion'],
        total_seconds=total_secs, llm_seconds=round(llm_secs, 1))
    char_delta = sum((rp['zh_new_len'] or 0) - rp['zh_old_len'] for rp in report_pairs
                     if rp['changed'])
    summary['chars_old'] = sum(rp['zh_old_len'] for rp in report_pairs)
    summary['chars_new'] = sum(rp['zh_new_len'] or rp['zh_old_len'] for rp in report_pairs)
    summary['chars_delta'] = char_delta
    # 兜底配对（mode=rescue）单独成表：这批是「英文块比中文段粗」时靠位置包含挂上去的，
    # 风险最高，必须能一眼抽查有没有配错段。
    rescue_rows = [dict(page=rp['page'], zh_stream=rp['zh_stream'], zh_old=rp['zh_old'],
                        en=rp['en'], en_block=rp.get('en_block'), dist=rp['dist'],
                        ratio=rp['ratio'], en_shared=rp.get('en_shared'),
                        zh_bbox=rp.get('zh_bbox'), en_bbox=rp.get('en_bbox'))
                   for rp in report_pairs if 'rescue' in (rp.get('mode') or [])]
    if rescue_rows:
        print('\n' + '=' * 78)
        print('兜底配对抽查表（mode=rescue，共 %d 段：同栏 + y 被英文块包住，未过字数比闸门）'
              % len(rescue_rows))
        print('=' * 78)
        for r in rescue_rows:
            print('p%-3d zh#%-3d dist=%-6.1f ratio=%-5.2f 共享英文块 %s 段'
                  % (r['page'], r['zh_stream'], r['dist'], r['ratio'], r['en_shared']))
            print('   英文上下文: %s' % re.sub(r'\s+', ' ', r['en'])[:110])
            print('   中文旧文  : %s' % r['zh_old'][:60])
    report = dict(
        meta=dict(en_pdf=str(Path(args.en_pdf).resolve()),
                  zh_in_pdf=str(Path(args.zh_in_pdf).resolve()),
                  out_pdf=str(Path(args.out_pdf).resolve()),
                  to=args.to, pages=args.pages or 'ALL', batch=args.batch, jobs=args.jobs,
                  min_cjk=args.min_cjk, include_tables=args.include_tables,
                  max_reuse=args.max_reuse,
                  dry_run=bool(args.dry_run), limit=args.limit,
                  model=model_used,
                  pairing=dict(tolerance='max(30, 0.8*max(h_en,h_zh)+12)',
                               hard_gate='|dy| <= max(60, 1.5*tol) and 0.35 <= CJK/words <= 4.5',
                               tie_break='max matches -> min band[1.2,3.5] deviation -> min |dy|',
                               order='same page, PDF content-stream order, monotone no-crossing',
                               attach='一对一单调匹配(主线) + 纵向包住的多对一补齐(每英文块<=--max-reuse, 要求水平重叠>=0.5)',
                               rescue='兜底档：严格闸门后仍空的中文块，只要同栏(x重叠>=0.5)且 y 被某英文块包住(±15pt)'
                                      '就挂上去，不看字数比、每英文块<=max(--max-reuse,8)；报告里 mode 含 rescue',
                               en_context='多对一时按组 y 区间线性映射取英文行并收敛到句边界'),
                  generated_at=time.strftime('%Y-%m-%d %H:%M:%S')),
        summary=summary, lost_neighbours=lost_neighbours, rescue_pairs=rescue_rows,
        pairs=report_pairs, unpaired=unpaired)

    Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')
    print('\n' + '=' * 78)
    print('汇总：配对 %d 段 | changed %d | unchanged %d | unpaired %d | failed %d | tight %d | overflow %d'
          ' | kept_old %d | rescue %d'
          % (summary['pairs'], summary['changed'], summary['unchanged'], summary['unpaired'],
             summary['failed'], summary['tight'], summary['overflow'], summary['kept_old'],
             summary['rescue']))
    print('       fallback_single %d | retry_empty %d | prompt_tokens %d | completion_tokens %d'
          % (summary['fallback_single'], summary['retry_empty'], summary['total_prompt_tokens'],
             summary['total_completion_tokens']))
    if summary['kept_old'] or summary['dup_overlap'] or summary['dup_tail'] or summary['lost_neighbours']:
        print('       风险：kept_old %d（放不下未写）| dup_overlap %d | dup_tail %d | 邻居被抹字带走 %d'
              % (summary['kept_old'], summary['dup_overlap'], summary['dup_tail'],
                 summary['lost_neighbours']))
    if summary['rescue']:
        print('       提示：rescue %d 段是「同栏 + 纵向被英文块包住」的兜底配对（英文块比中文段粗），'
              '建议抽查报告里的 mode=rescue 段' % summary['rescue'])
    print('       字数 %d → %d（Δ%+d）| 总耗时 %.1fs（其中 LLM %.1fs）'
          % (summary['chars_old'], summary['chars_new'], summary['chars_delta'],
             summary['total_seconds'], summary['llm_seconds']))
    print('       报告 → %s' % args.report)

    # 退出码（全仓约定）：0 全好 | 1 有需人工处理的项 | 2 用法/输入错 | 3 产物已写但有确定性缺陷
    code = 0
    if summary['lost_neighbours'] or summary['failed']:
        code = 3
    elif (summary['unpaired'] or summary['tight'] or summary['overflow']
          or summary['kept_old'] or summary['dup_overlap'] or summary['dup_tail']):
        code = 1
    reasons = []
    if summary['unpaired']:
        reasons.append('unpaired %d' % summary['unpaired'])
    if summary['tight']:
        reasons.append('tight %d' % summary['tight'])
    if summary['overflow']:
        reasons.append('overflow %d' % summary['overflow'])
    if summary['kept_old']:
        reasons.append('kept_old %d' % summary['kept_old'])
    if summary['dup_overlap'] or summary['dup_tail']:
        reasons.append('dup %d' % (summary['dup_overlap'] + summary['dup_tail']))
    if summary['lost_neighbours']:
        reasons.append('邻居被抹字带走 %d' % summary['lost_neighbours'])
    if summary['failed']:
        reasons.append('failed %d' % summary['failed'])
    print('退出码 %d%s' % (code, ('（需人工处理：' + '、'.join(reasons) + '）') if code else '（全好）'))
    print('=' * 78)
    sys.exit(code)


if __name__ == '__main__':
    main()
