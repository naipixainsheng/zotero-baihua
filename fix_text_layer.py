#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fix_text_layer.py —— 修复 pdf2zh 译文 PDF 文字层里的 C0 控制符（本该是空格）

症状
    PyMuPDF 抽出的文本里混入 U+0001 / U+0003（例如
    "边界元工程分析<U+0001>145<U+0001>(2022)"）。字形本身是空白，渲染没问题，
    但复制/粘贴、搜索、重排阅读会出错。

根因（实测两种形态，本脚本都处理）
    A. ToUnicode CMap 里显式把某个 CID 映射成了 <0001>/<0003>；
    B. 某个**实际被使用的** CID 在 ToUnicode 里根本没有条目，阅读器回退成
       "Unicode = CID"（MuPDF/PyMuPDF 实测行为），于是 CID 1 抽出来就是 U+0001。
       gu2d_mono.pdf 属于这种：坏 CMap 里根本没有 "0001" 字样，只有"缺失"。

修法
    只重写各字体的 /ToUnicode 流：把"有效 Unicode ∈ 坏集合"的 CID 改成 U+0020。
    不动内容流、不动字体描述符、不动字形数据 => 渲染字节级不变。

用法
    python fix_text_layer.py <in.pdf> <out.pdf> [--bad 0x01,0x03] [--dry-run]
    python fix_text_layer.py --check <pdf>          # 统计每页控制符
    python fix_text_layer.py --verify <a.pdf> <b.pdf>   # 文本/渲染一致性自检

退出码（全仓约定）
    0 = 全部正常
    1 = 跑完了但有需人工处理的项（--check 发现坏符 / --verify 发现差异）
    2 = 用法或输入错误（参数错、文件不存在）
    3 = 已写出产物但仍存在确定性缺陷（有的 ToUnicode 流改不了）
"""

from __future__ import annotations

import argparse
import difflib
import os
import re
import shutil
import sys
from collections import Counter, defaultdict

import pymupdf

import util

util.fix_console()

DEFAULT_BAD = (0x01, 0x03)
SPACE_UNITS = "0020"          # UCS-2 空格
MAX_FORM_DEPTH = 12

# ---------------------------------------------------------------- CMap 解析

_BFCHAR = re.compile(rb"(\d+)(\s+)beginbfchar(.*?)endbfchar", re.S)
_BFRANGE = re.compile(rb"(\d+)(\s+)beginbfrange(.*?)endbfrange", re.S)
_CODESPACE = re.compile(rb"(\d+)(\s+)begincodespacerange(.*?)endcodespacerange", re.S)
_PAIR = re.compile(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>")
_HEXTOK = re.compile(rb"<([0-9A-Fa-f]*)>")
_ENTRY = re.compile(
    rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(?:<([0-9A-Fa-f]+)>|\[([^\]]*)\])"
)


class CMapError(Exception):
    """ToUnicode CMap 结构异常（宁可报错，不写出坏文件）。"""


_notes: set[str] = set()


def _note(msg: str) -> None:
    """记一条自动降级的提示（不静默；同一条只打一次，避免扫描循环里刷屏）。"""
    if msg in _notes or len(_notes) >= 50:
        return
    _notes.add(msg)
    util.warn(msg)


def units_of(hexstr: str) -> list[str]:
    """把 <...> 里的十六进制串切成 2 字节（4 个 hex 位）一组。"""
    h = hexstr.strip()
    if len(h) == 0 or len(h) % 4:
        return [h] if h else []
    return [h[i:i + 4] for i in range(0, len(h), 4)]


def patch_units(hexstr: str, bad: set[int]) -> tuple[str, int]:
    """把映射值里落在坏集合中的 UTF-16 单元换成空格，返回 (新值, 改了几处)。"""
    out, n = [], 0
    for u in units_of(hexstr):
        if len(u) == 4 and int(u, 16) in bad:
            out.append(SPACE_UNITS)
            n += 1
        else:
            out.append(u)
    return "".join(out), n


def dst_is_bad(hexstr: str, bad: set[int]) -> bool:
    return patch_units(hexstr, bad)[1] > 0


def _parse_bfrange_body(body: bytes) -> list[dict]:
    entries, pos = [], 0
    for mo in _ENTRY.finditer(body):
        if body[pos:mo.start()].strip():
            raise CMapError("beginbfrange 段内存在无法解析的内容")
        pos = mo.end()
        lo_h, hi_h = mo.group(1).decode(), mo.group(2).decode()
        lo, hi = int(lo_h, 16), int(hi_h, 16)
        if hi < lo:
            raise CMapError("beginbfrange 的 CID 区间上界小于下界")
        if mo.group(3) is not None:
            e = {"lo": lo, "hi": hi, "lo_h": lo_h, "hi_h": hi_h,
                 "dst_start": mo.group(3).decode(), "dst_list": None,
                 "span": mo.span(), "text": mo.group(0)}
        else:
            lst = [h.decode() for h in _HEXTOK.findall(mo.group(4))]
            e = {"lo": lo, "hi": hi, "lo_h": lo_h, "hi_h": hi_h,
                 "dst_start": None, "dst_list": lst,
                 "span": mo.span(), "text": mo.group(0)}
        entries.append(e)
    if body[pos:].strip():
        raise CMapError("beginbfrange 段内存在无法解析的内容")
    return entries


def parse_cmap(data: bytes) -> dict[int, str]:
    """解析 ToUnicode CMap，返回 {代码: 目标 hex 串}。结构不对就抛 CMapError。"""
    mapping: dict[int, str] = {}
    for mo in _BFCHAR.finditer(data):
        cnt, body = int(mo.group(1)), mo.group(3)
        pairs = list(_PAIR.finditer(body))
        if len(pairs) != cnt:
            raise CMapError(f"beginbfchar 声明 {cnt} 项，实际解析出 {len(pairs)} 项")
        if _PAIR.sub(b"", body).strip():
            raise CMapError("beginbfchar 段内存在无法解析的内容")
        for p in pairs:
            mapping[int(p.group(1), 16)] = p.group(2).decode()
    for mo in _BFRANGE.finditer(data):
        cnt, body = int(mo.group(1)), mo.group(3)
        entries = _parse_bfrange_body(body)
        if len(entries) != cnt:
            raise CMapError(f"beginbfrange 声明 {cnt} 项，实际解析出 {len(entries)} 项")
        for e in entries:
            if e["dst_list"] is not None:
                if len(e["dst_list"]) != e["hi"] - e["lo"] + 1:
                    raise CMapError("beginbfrange 数组项数与 CID 区间长度不符")
                for i, d in enumerate(e["dst_list"]):
                    mapping[e["lo"] + i] = d
            else:
                base, nb = int(e["dst_start"], 16), len(e["dst_start"])
                for c in range(e["lo"], e["hi"] + 1):
                    mapping[c] = "%0*X" % (nb, base + (c - e["lo"]))
    return mapping


def codespace_width(data: bytes) -> int:
    """从 begincodespacerange 推断源代码字节宽度，默认 2。"""
    widths = []
    for mo in _CODESPACE.finditer(data):
        for h in _HEXTOK.findall(mo.group(3)):
            w = len(h) // 2
            if w:
                widths.append(w)
    return max(widths) if widths else 2


# ---------------------------------------------------------------- CMap 改写

def repair_cmap(data: bytes, insert_codes: set[int], bad: set[int]) -> tuple[bytes, dict]:
    """改写一个 ToUnicode CMap：

    * 所有显式把 CID 映射到 bad 集合里某个值的条目 -> 改写成 U+0020（与是否被使用无关）；
    * insert_codes 里的代码在 CMap 里缺失时新增 <code><0020>（这些是阅读器用
      "Unicode = CID" 回退、因而在文本层现形为控制符的代码）。
    """
    stats = {"bfchar_patched": 0, "bfrange_patched": 0, "inserted": 0,
             "blocks": 0, "insert_codes": sorted(insert_codes)}
    try:
        covered = set(parse_cmap(data).keys())
    except CMapError:
        raise
    insert = [c for c in sorted(insert_codes) if c not in covered]
    width = codespace_width(data)
    edits: list[tuple[int, int, bytes]] = []

    # --- bfchar 段：改坏值 + 插入缺失项 ---
    for mo in _BFCHAR.finditer(data):
        body = mo.group(3)
        pairs = list(_PAIR.finditer(body))
        if _PAIR.sub(b"", body).strip():
            raise CMapError("beginbfchar 段内存在无法解析的内容")
        lines, changed = [], False
        for p in pairs:
            src_h, dst = p.group(1).decode(), p.group(2).decode()
            new_dst, n = patch_units(dst, bad)
            if n:
                stats["bfchar_patched"] += n
                changed = True
            lines.append(f"<{src_h}><{new_dst}>")
        if insert:
            changed = True
            for c in insert:
                lines.append(f"<{c:0{width * 2}X}><{SPACE_UNITS}>")
            stats["inserted"] += len(insert)
            insert = []
        if changed:
            stats["blocks"] += 1
            blk = f"{len(lines)} beginbfchar\n" + "\n".join(lines) + "\nendbfchar"
            edits.append((mo.start(), mo.end(), blk.encode("ascii")))

    # --- bfrange 段：拆分含坏值的区间 ---
    for mo in _BFRANGE.finditer(data):
        entries = _parse_bfrange_body(mo.group(3))
        out, changed = [], False
        for e in entries:
            lo, hi = e["lo"], e["hi"]
            w = len(e["lo_h"])
            if e["dst_list"] is not None:
                dsts = e["dst_list"]
                if len(dsts) != hi - lo + 1:
                    raise CMapError("beginbfrange 数组项数与 CID 区间长度不符")
                patched = [patch_units(d, bad) for d in dsts]
                if any(n for _, n in patched):
                    changed = True
                    for i, (nd, n) in enumerate(patched):
                        stats["bfrange_patched"] += n
                        out.append(f"<{lo + i:0{w}X}><{lo + i:0{w}X}>[<{nd}>]")
                else:
                    out.append(e["text"].decode("latin-1"))
                continue
            base, nb = int(e["dst_start"], 16), len(e["dst_start"])
            rows, any_bad = [], False
            for c in range(lo, hi + 1):
                h = "%0*X" % (nb, base + (c - lo))
                nd, n = patch_units(h, bad)
                if n:
                    any_bad = True
                rows.append((c, h, nd, n))
            if not any_bad:
                out.append(e["text"].decode("latin-1"))
                continue
            changed = True
            run: list[tuple[int, str]] = []
            for c, h, nd, n in rows:
                if n:
                    if run:
                        out.append(f"<{run[0][0]:0{w}X}><{run[-1][0]:0{w}X}><{run[0][1]}>")
                        run = []
                    out.append(f"<{c:0{w}X}><{c:0{w}X}><{nd}>")
                    stats["bfrange_patched"] += n
                else:
                    run.append((c, h))
            if run:
                out.append(f"<{run[0][0]:0{w}X}><{run[-1][0]:0{w}X}><{run[0][1]}>")
        if changed:
            stats["blocks"] += 1
            blk = f"{len(out)} beginbfrange\n" + "\n".join(out) + "\nendbfrange"
            edits.append((mo.start(), mo.end(), blk.encode("ascii")))

    # --- 一个 bfchar 段都没有时，自己造一个 ---
    if insert:
        blk = (f"{len(insert)} beginbfchar\n"
               + "\n".join(f"<{c:0{width * 2}X}><{SPACE_UNITS}>" for c in insert)
               + "\nendbfchar\n")
        pos = data.rfind(b"endcmap")
        if pos < 0:
            # rfind 返回 -1 时旧代码把新块插到最后一个字节之后 = CMap 定义之外，
            # 结果是「报告重写了 N 个流、坏符一个都没少」的静默失效。宁可报错。
            raise CMapError("ToUnicode 流里既没有 bfchar 段也没有 endcmap，"
                            "无法把新块插进 CMap，拒绝改写")
        edits.append((pos, pos, blk.encode("ascii")))
        stats["inserted"] += len(insert)
        stats["blocks"] += 1

    if not edits:
        return data, stats

    edits.sort(key=lambda t: t[0])
    for a, b in zip(edits, edits[1:]):
        if b[0] < a[1]:
            raise CMapError("内部错误：改写区域重叠")
    buf, cur = bytearray(), 0
    for s, t, rep in edits:
        buf += data[cur:s] + rep
        cur = t
    buf += data[cur:]
    return bytes(buf), stats


def verify_cmap(old: bytes, new: bytes, insert_codes: set[int], bad: set[int]) -> None:
    """改写后自检，不通过就抛异常（宁可报错也不写出坏文件）。

    不变量：1) 旧映射逐条按「逐单元改写」后的样子保留 —— 坏单元变 U+0020，
    同一个值里其余单元原样保留（`<00030020>` -> `<00200020>`，不是整值变 `0020`）；
    2) insert_codes 里原本缺失的代码补成 U+0020；3) 改写后不存在任何坏值；
    4) 条目数不减少。
    """
    om, nm = parse_cmap(old), parse_cmap(new)
    for c, v in om.items():
        want = patch_units(v, bad)[0]          # 该值被逐单元改写后应长的样子
        got = nm.get(c)
        if got == want:
            continue
        if dst_is_bad(v, bad):
            raise CMapError(f"坏值 <{v}> 未被正确改写：代码 {c} -> <{got}>，期望 <{want}>")
        raise CMapError(f"代码 {c} 的原有映射被改坏：<{v}> -> <{got}>")
    for c in insert_codes:
        if c in om:
            continue                            # 旧映射里已有，按上面的逐条校验
        got = nm.get(c)
        if got is None:
            raise CMapError(f"代码 {c} 改写后仍然缺失")
        if got != SPACE_UNITS:
            raise CMapError(f"代码 {c} 改写后不是空格：<{got}>")
    for c, v in nm.items():
        if dst_is_bad(v, bad):
            raise CMapError(f"改写后仍存在坏值：代码 {c} -> <{v}>")
    if len(nm) < len(om):
        raise CMapError("改写后映射条目减少")


# ------------------------------------------------------- 内容流：实际用到的代码

_WS = b"\x00\t\n\x0c\r "
_DELIM = b"()<>[]{}/%"
_NUM = re.compile(rb"[+-]?(\d+\.?\d*|\.\d+)$")


def _tokens(data: bytes):
    """极简 PDF 内容流分词器。遇到内联图像(BI/ID...EI)就放弃本流。"""
    i, n = 0, len(data)
    while i < n:
        c = data[i]
        if c in _WS:
            i += 1
            continue
        if c == 0x25:                                   # %
            j = data.find(b"\n", i)
            i = n if j < 0 else j + 1
            continue
        if c == 0x28:                                   # (
            depth, i, buf = 1, i + 1, bytearray()
            while i < n and depth:
                ch = data[i]
                if ch == 0x5C:
                    i += 1
                    if i < n:
                        buf.append(data[i])
                        i += 1
                    continue
                if ch == 0x28:
                    depth += 1
                elif ch == 0x29:
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                buf.append(ch)
                i += 1
            yield ("str", _unescape(bytes(buf)))
            continue
        if c == 0x3C:                                   # < or <<
            if i + 1 < n and data[i + 1] == 0x3C:
                yield ("<<", b"")
                i += 2
                continue
            j = data.find(b">", i)
            if j < 0:
                raise CMapError("内容流里出现未闭合的十六进制字符串")
            h = re.sub(rb"\s+", b"", data[i + 1:j]).decode("ascii", "ignore")
            if len(h) % 2:
                h += "0"
            try:
                yield ("str", bytes.fromhex(h))
            except ValueError:
                raise CMapError("内容流里的十六进制字符串含非法字符")
            i = j + 1
            continue
        if c == 0x3E:                                   # >>
            i += 1
            if i < n and data[i] == 0x3E:
                i += 1
            continue
        if c == 0x5B:
            yield ("[", b"")
            i += 1
            continue
        if c in (0x5D, 0x7B, 0x7D):
            yield ("]", b"")
            i += 1
            continue
        if c == 0x2F:                                   # /Name
            j = i + 1
            while j < n and data[j] not in _WS and data[j] not in _DELIM:
                j += 1
            yield ("name", data[i + 1:j])
            i = j
            continue
        j = i
        while j < n and data[j] not in _WS and data[j] not in _DELIM:
            j += 1
        if j == i:
            i += 1
            continue
        tok = data[i:j]
        i = j
        if _NUM.match(tok):
            yield ("num", tok)
        else:
            if tok == b"BI":
                yield ("inline_image", b"")
                return
            yield ("kw", tok)


def _unescape(raw: bytes) -> bytes:
    out, i = bytearray(), 0
    simple = {0x6E: 10, 0x72: 13, 0x74: 9, 0x62: 8, 0x66: 12,
              0x28: 40, 0x29: 41, 0x5C: 92}
    while i < len(raw):
        ch = raw[i]
        if ch == 0x5C and i + 1 < len(raw):
            nxt = raw[i + 1]
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
                continue
            if 0x30 <= nxt <= 0x37:
                j = i + 1
                while j < len(raw) and j < i + 4 and 0x30 <= raw[j] <= 0x37:
                    j += 1
                out.append(int(raw[i + 1:j], 8) & 0xFF)
                i = j
                continue
            out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    return bytes(out)


def _scan_stream(data: bytes, name2xref: dict[str, int], width_of: dict[int, int],
                 used: dict[int, Counter]) -> bool:
    """统计一条内容流里各字体实际用到的代码。返回 False 表示放弃（内联图像）。"""
    cur, stack = None, []
    for kind, val in _tokens(data):
        if kind == "inline_image":
            return False
        if kind == "str":
            stack.append(("str", val))
            continue
        if kind == "[":
            stack.append(("mark", b""))
            continue
        if kind == "]":
            arr = []
            while stack and stack[-1][0] != "mark":
                k, v = stack.pop()
                if k == "str":
                    arr.append(v)
            if stack:
                stack.pop()
            stack.append(("arr", arr))
            continue
        if kind in ("name", "num"):
            stack.append((kind, val))
            continue
        if kind == "kw":
            op = val
            if op == b"Tf":
                names = [v for k, v in stack if k == "name"]
                if names:
                    cur = name2xref.get(names[-1].decode("latin-1"))
            elif op in (b"Tj", b"'", b'"'):
                for k, v in reversed(stack):
                    if k == "str":
                        _count(cur, v, width_of, used)
                        break
            elif op == b"TJ":
                for k, v in reversed(stack):
                    if k == "arr":
                        for s in v:
                            _count(cur, s, width_of, used)
                        break
            stack = []
    return True


def _count(font_xref, raw: bytes, width_of: dict[int, int], used) -> None:
    if font_xref is None or not raw:
        return
    if width_of.get(font_xref, 2) == 2:
        for k in range(0, len(raw) - 1, 2):
            used[font_xref][int.from_bytes(raw[k:k + 2], "big")] += 1
    else:
        for b in raw:
            used[font_xref][b] += 1


def _res_dict(doc, xref: int, key: str) -> dict[str, int]:
    """取对象的 Resources/... 子字典里的 /Name -> xref 映射。"""
    out: dict[str, int] = {}
    kind, val = doc.xref_get_key(xref, key)
    if kind == "xref":
        obj = doc.xref_object(int(val.split()[0]), compressed=True)
    elif kind == "dict":
        obj = val
    else:
        return out
    for m in re.finditer(r"/([^\s/\[\]<>(){}]+)\s+(\d+)\s+0\s+R", obj):
        out[m.group(1)] = int(m.group(2))
    return out


def collect_used_codes(doc):
    """返回 ({font_xref: Counter(代码->次数)}, {font_xref: 代码字节宽度}, 无法扫描的字体集合)。"""
    used: dict[int, Counter] = defaultdict(Counter)
    width_of: dict[int, int] = {}
    forced: set[int] = set()
    seen_forms: set[int] = set()

    def walk(xref: int, content: bytes, depth: int) -> None:
        if depth > MAX_FORM_DEPTH or not content:
            return
        fonts = _res_dict(doc, xref, "Resources/Font")
        for fx in fonts.values():
            if fx in width_of:
                continue
            kind, val = doc.xref_get_key(fx, "ToUnicode")
            w = 2
            if kind == "xref":
                try:
                    w = codespace_width(doc.xref_stream(int(val.split()[0])))
                except Exception as exc:
                    _note(f"字体 xref={fx} 的 ToUnicode 宽度取不到（{exc}），按 2 字节处理")
                    w = 2
            width_of[fx] = w
        try:
            ok = _scan_stream(content, fonts, width_of, used)
        except CMapError as exc:
            print(f"  警告：对象 xref={xref} 的内容流无法安全分词（{exc}），"
                  f"该处按最坏情况保守处理", file=sys.stderr)
            ok = False
        if not ok:
            # 内联图像/异常流没法安全分词：退化为"坏代码都算用到"，宁可多补映射
            forced.update(fonts.values())
        for xo in _res_dict(doc, xref, "Resources/XObject").values():
            if xo in seen_forms:
                continue
            _sk, sv = doc.xref_get_key(xo, "Subtype")
            if (sv or "").strip().lstrip("/") != "Form":
                continue
            seen_forms.add(xo)
            walk(xo, doc.xref_stream(xo), depth + 1)

    for pno in range(doc.page_count):
        walk(doc[pno].xref, doc[pno].read_contents(), 0)
    return used, width_of, forced


# ---------------------------------------------------------------- 修复主流程

def collect_fonts(doc) -> dict[int, str]:
    names: dict[int, str] = {}
    for pno in range(doc.page_count):
        for f in doc[pno].get_fonts(full=True):
            names.setdefault(f[0], f[3])
    return names


def all_font_xrefs(doc) -> dict[int, str]:
    """扫描整份文档里所有 /Type /Font 对象（含只出现在 Form XObject 里的字体）。"""
    out: dict[int, str] = {}
    for fx in range(1, doc.xref_length()):
        try:
            kind, val = doc.xref_get_key(fx, "Type")
        except Exception as exc:
            _note(f"读取对象 xref={fx} 的 /Type 失败（{exc}），跳过该对象")
            continue
        if kind != "name" or val != "/Font":
            continue
        try:
            k2, v2 = doc.xref_get_key(fx, "BaseFont")
            base = v2.lstrip("/") if k2 == "name" else "?"
        except Exception as exc:
            _note(f"字体 xref={fx} 读不到 BaseFont（{exc}），用 ? 占位")
            base = "?"
        out[fx] = base
    return out


def plan_repairs(doc, bad: set[int]):
    """返回 (plan, skipped, unparsed, blocked, used)。

    plan 项：(font_xref, font_name, tu_xref, insert_codes, explicit_bad, used_bad)
      insert_codes  ToUnicode 里缺失、但内容流实际用到且代码本身在 bad 集合里（回退成控制符）
      explicit_bad  ToUnicode 里显式映射到 bad 值的 CID
      used_bad      {代码: 使用次数}（仅供报告）
    skipped  字体存在但 ToUnicode 不是可改写的 xref（且确实用到坏码）
    unparsed ToUnicode 解析不了、但该字体没用到坏码（跳过也不影响产物）
    blocked  ToUnicode 解析不了、该字体确实用到坏码（不能改，产物必然仍有坏符）
    """
    used, width_of, forced = collect_used_codes(doc)
    fonts = collect_fonts(doc)
    for fx, base in all_font_xrefs(doc).items():
        fonts.setdefault(fx, base)
    plan, skipped, unparsed, blocked = [], [], [], []
    for fx in sorted(fonts.keys() | used.keys()):
        name = fonts.get(fx, "?")
        try:
            kind, val = doc.xref_get_key(fx, "ToUnicode")
        except Exception as exc:
            _note(f"字体 xref={fx} {name} 的 ToUnicode 读不到（{exc}），按无法修复处理")
            if fx in forced or any(c in bad for c in used.get(fx, {})):
                blocked.append((fx, name, None, f"读 ToUnicode 失败：{exc}"))
            continue
        if kind != "xref":
            if fx in forced or any(c in bad for c in used.get(fx, {})):
                skipped.append((fx, name, f"ToUnicode={kind}，无法修复"))
            continue
        tu = int(val.split()[0])
        codes = Counter(used.get(fx, {}))
        if fx in forced:
            for c in bad:
                codes.setdefault(c, 0)
        try:
            cmap = parse_cmap(doc.xref_stream(tu))
        except CMapError as exc:
            # 解析不了就绝不能改；若该字体确实用到坏码，产物必然仍有坏字符 -> 记缺陷
            if any(c in bad for c in codes):
                blocked.append((fx, name, tu, str(exc)))
                continue
            unparsed.append((tu, name, str(exc)))
            continue
        explicit = {c for c, d in cmap.items() if dst_is_bad(d, bad)}
        insert = set()
        width = width_of.get(fx, 2)
        for code in codes:
            if code in cmap or code not in bad:
                continue
            if width in (1, 2):
                # ToUnicode 缺失 + 阅读器回退 "Unicode = CID"。
                # 1 字节 CMap 也有这个回退：raissi 的 MTMI（Type1, 1 字节代码空间）
                # 缺 <03>/<05>/<08>，抽出来就是 U+0003/U+0005/U+0008（实测 P21 span
                # font='MTMI' text='\x05'），旧代码只管 2 字节，静默漏掉。
                insert.add(code)
            else:
                print(f"  警告：字体 xref={fx} {name} 的 ToUnicode 是 {width} 字节代码空间，"
                      f"暂不支持补缺失映射（用到坏码 {code}），该处坏符可能仍在",
                      file=sys.stderr)
        if explicit or insert:
            used_bad = {c: n for c, n in codes.items() if c in bad}
            plan.append((fx, name, tu, insert, explicit, used_bad))
    return plan, skipped, unparsed, blocked, used


def _open(path: str, what: str):
    """打开 PDF；不存在/不是 PDF 都给中文提示 + exit 2，绝不甩 traceback。

    先看 %PDF 头是有必要的：PyMuPDF 1.28 会把普通文本文件当文档打开，随后读
    页面内容时**进程级段错误**（0xC0000005，try/except 也拦不住），必须挡在门外。
    """
    util.need_file(path, what)
    try:
        with open(path, "rb") as fh:
            head = fh.read(1024)
    except OSError as exc:
        util.die(f"{what}读不了：{exc}")
    if b"%PDF" not in head:
        util.die(f"{what}不是 PDF（前 1KB 里没有 %PDF 头）：{path}")
    try:
        doc = pymupdf.open(path)
    except Exception as exc:
        util.die(f"{what}打不开（文件损坏或不是 PDF？）：{exc}")
    if doc.page_count <= 0:
        # 截断/损坏的 PDF 会被 MuPDF 当成 0 页文档打开；这种输入不能当"干净"处理
        doc.close()
        util.die(f"{what}里一页都没有（文件可能被截断或损坏）：{path}")
    return doc


def _report_defects(defects: list[str]) -> None:
    util.warn(f"产物里仍有 {len(defects)} 处确定性缺陷，退出码 3：")
    for d in defects:
        print(f"    {d}", file=sys.stderr)


def _emit_copy(inp: str, outp: str, why: str, defects: list[str]) -> int:
    """无需改动任何 ToUnicode 时，把输入逐字节复制到输出。

    不重写整份 PDF 的理由：一是别白写（22 页实测 save 约 1~2 s，主要成本是前面的
    只读扫描，挡不住；能省的是写盘这一步），二是别用重新序列化过的内容（/ID、
    对象顺序都会变）去覆盖调用方给的原路径。复制后产物与输入严格逐字节相同。
    """
    try:
        shutil.copyfile(inp, outp)
    except OSError as exc:
        util.die(f"写不出 {outp}：{exc}")
    print(f"已写出: {outp}（{why}，逐字节复制输入，未重新序列化）")
    if defects:
        _report_defects(defects)
        return 3
    return 0


def cmd_fix(inp: str, outp: str, bad: set[int], dry_run: bool) -> int:
    util.need_file(inp, "输入 PDF")
    util.check_in_out(inp, outp)
    if os.path.normcase(os.path.abspath(inp)) == os.path.normcase(os.path.abspath(outp)):
        # util.check_in_out 只比字符串，Windows 路径不区分大小写，这里再兜一层
        util.die(f"输入与输出不能是同一个文件：{inp}")

    doc = _open(inp, "输入 PDF")
    print(f"输入: {inp}  ({doc.page_count} 页)")
    plan, skipped, unparsed, blocked, used = plan_repairs(doc, bad)

    if unparsed:
        print(f"警告：{len(unparsed)} 个 ToUnicode 流无法解析，已跳过（未改动）：", file=sys.stderr)
        for tu, name, why in unparsed:
            print(f"    xref={tu} {name}: {why}", file=sys.stderr)

    if not plan:
        print(f"未发现需要修复的条目（坏字符集合 {sorted(hex(b) for b in bad)}，"
              f"扫描了 {len(used)} 个用到字体的内容流；{len(skipped)} 个字体/CMap 被跳过），无需修改。")
    total = 0
    by_tu: dict[int, dict] = {}
    for fx, name, tu, insert, explicit, used_bad in plan:
        parts = []
        if explicit:
            parts.append("显式坏值 CID " + ",".join(str(c) for c in sorted(explicit)))
        if insert:
            parts.append("缺失 CID " + ",".join(
                f"{c}(使用 {used_bad.get(c, 0)} 次)" for c in sorted(insert)))
        detail = "；".join(parts)
        # 同一 ToUnicode 流可能被多个字体对象共用
        note = "（与其它字体共用同一 ToUnicode 流）" if tu in by_tu else ""
        print(f"  字体 xref={fx} {name}  ToUnicode xref={tu}: {detail} -> U+0020 {note}")
        total += len(explicit) + len(insert)
        by_tu.setdefault(tu, {"insert": set(), "fonts": []})
        by_tu[tu]["insert"] |= insert
        by_tu[tu]["fonts"].append(f"{fx}:{name}")

    if dry_run:
        print(f"[dry-run] 需要修复 {len(plan)} 个字体（{len(by_tu)} 个 ToUnicode 流）、"
              f"共 {total} 个代码，未写出文件。")
        doc.close()
        return 0

    defects: list[str] = []
    for fx, name, tu, why in blocked:
        defects.append(f"字体 xref={fx} {name}：{why}，未修复")
    for fx, name, why in skipped:
        defects.append(f"字体 xref={fx} {name}：{why}")

    if not by_tu:
        # 没有任何 ToUnicode 需要改动：不重写 PDF（见 _emit_copy 说明）
        doc.close()
        return _emit_copy(inp, outp, "无需修复", defects)

    changed = 0
    for tu, info in by_tu.items():
        insert = info["insert"]
        data = doc.xref_stream(tu)
        try:
            new, _st = repair_cmap(data, insert, bad)
            if new == data:
                continue
            verify_cmap(data, new, insert, bad)
        except CMapError as exc:
            defects.append(f"ToUnicode xref={tu}（字体 {'、'.join(info['fonts'])}）：{exc}")
            continue
        doc.update_stream(tu, new, compress=True)
        changed += 1

    if changed == 0:
        # 计划里有条目，但一个流都没能改（要么实测无变化，要么全被 CMapError 挡下）
        doc.close()
        return _emit_copy(inp, outp, "实际无需改动" if not defects else "未能改写任何 ToUnicode 流",
                          defects)

    util.atomic_save(doc, outp, garbage=4, deflate=True)
    doc.close()
    print(f"已写出: {outp}（重写了 {changed} 个 ToUnicode 流）")
    if defects:
        _report_defects(defects)
        return 3
    return 0



def cmd_check(path: str, bad: set[int]) -> int:
    doc = _open(path, "输入 PDF")
    bs = sorted(bad)
    heads = " ".join(f"U+{b:04X}".rjust(8) for b in bs)
    print(f"文件: {path}  页数: {doc.page_count}")
    print(f"{'page':>4} {heads} {'U+FFFD':>8} {'其它C0':>8}")
    tot = Counter()
    for pno in range(doc.page_count):
        t = doc[pno].get_text()
        row = [t.count(chr(b)) for b in bs]
        fffd = t.count("\ufffd")
        other = sum(1 for c in t if ord(c) < 0x20 and c not in "\t\n\r\x0c")
        other -= sum(row)
        print(f"{pno + 1:>4} " + " ".join(f"{v:>8}" for v in row)
              + f" {fffd:>8} {other:>8}")
        for b, v in zip(bs, row):
            tot[b] += v
        tot["fffd"] += fffd
        tot["other"] += other
    print(f"{'合计':>4} " + " ".join(f"{tot[b]:>8}" for b in bs)
          + f" {tot['fffd']:>8} {tot['other']:>8}")
    doc.close()
    residue = sum(tot[b] for b in bs) + tot["fffd"] + tot["other"]
    if residue:
        print(f"发现 {residue} 个需人工处理的坏字符（退出码 1）。")
        return 1
    return 0


def _norm(text: str, bad: set[int]) -> str:
    for b in bad:
        text = text.replace(chr(b), " ")
    return text


def _collapse_ws(s: str) -> str:
    """把连续空白压成一个空格（不做 strip，保留首尾空白差异）。"""
    return re.sub(r"\s+", " ", s)


def _diff_ops(na: str, nb: str):
    """返回 (差异段列表, 差异字符总数, 是否只差空白, 首个差异的上下文)。"""
    sm = difflib.SequenceMatcher(None, na, nb, autojunk=False)
    ops = [op for op in sm.get_opcodes() if op[0] != "equal"]
    nchar = sum((i2 - i1) + (j2 - j1) for _, i1, i2, j1, j2 in ops)
    only_ws = all((na[i1:i2] + nb[j1:j2]).strip() == "" for _, i1, i2, j1, j2 in ops)
    ctx = None
    if ops:
        _, i1, i2, j1, j2 = ops[0]
        ctx = (na[max(0, i1 - 12):i2 + 12], nb[max(0, j1 - 12):j2 + 12])
    return ops, nchar, only_ws, ctx


def cmd_verify(a: str, b: str, bad: set[int]) -> int:
    da = _open(a, "待校验文件 A")
    db = _open(b, "待校验文件 B")
    if da.page_count != db.page_count:
        print(f"页数不同: {da.page_count} vs {db.page_count}", file=sys.stderr)
        return 2
    print(f"A: {a}\nB: {b}\n页数: {da.page_count}   坏字符集合: {sorted(hex(x) for x in bad)}")
    hdr = (f"{'page':>4} {'A坏符':>6} {'B坏符':>6} {'文本(坏符→空格)':>16} "
           f"{'文本(压空白)':>12} {'差异字符':>8} {'仅空白':>7} "
           f"{'像素最大差':>10} {'不同字节':>10}")
    print(hdr)
    ok = True
    n_exact = n_coll = 0
    tot_char = 0
    n_text_bad = n_bad_left = 0
    for pno in range(da.page_count):
        ta, tb = da[pno].get_text(), db[pno].get_text()
        ca = sum(ta.count(chr(x)) for x in bad)
        cb = sum(tb.count(chr(x)) for x in bad)
        # 两侧同一口径：B 侧残留坏符由 cb 单独判，不要把它报成"文本差异"
        na, nb = _norm(ta, bad), _norm(tb, bad)
        same_exact = (na == nb)
        same_coll = (_collapse_ws(na) == _collapse_ws(nb))
        _, nchar, only_ws, ctx = _diff_ops(na, nb)
        tot_char += nchar
        pa = da[pno].get_pixmap(dpi=72)
        pb = db[pno].get_pixmap(dpi=72)
        size_diff = (pa.width, pa.height) != (pb.width, pb.height)
        if size_diff:
            # 尺寸不同就没法逐字节比，按"存在渲染差异"处理（旧代码这里会 IndexError）
            diff, maxd, pix = -1, 255, "尺寸不同"
        elif pa.samples != pb.samples:
            x = pa.samples
            y = pb.samples
            diff = sum(1 for i in range(len(x)) if x[i] != y[i])
            maxd = max((abs(x[i] - y[i]) for i in range(len(x))), default=0)
            pix = str(diff)
        else:
            diff, maxd, pix = 0, 0, "0"
        n_exact += same_exact
        n_coll += same_coll
        if not (same_coll and only_ws and diff == 0 and maxd == 0):
            ok = False
            n_text_bad += 1
        if cb:
            ok = False
            n_bad_left += 1
        # 每页都打印一行（逐页证据）
        name = f"{pno + 1:>4}"
        print(f"{name} {ca:>6} {cb:>6} {('一致' if same_exact else '不一致'):>16} "
              f"{('一致' if same_coll else '不一致'):>12} {nchar:>8} "
              f"{('是' if only_ws else '否'):>7} {maxd:>10} {pix:>10}")
        if size_diff:
            print(f"       提示：第 {pno + 1} 页渲染尺寸不同 "
                  f"{pa.width}×{pa.height} vs {pb.width}×{pb.height}，按存在差异处理")
        if not same_exact and ctx:
            print(f"       例: {ctx[0]!r} -> {ctx[1]!r}")
    print(f"文本严格一致: {n_exact}/{da.page_count} 页；"
          f"压空白后一致: {n_coll}/{da.page_count} 页；差异字符合计 {tot_char}")
    if ok:
        print("结论：坏符全部消除；所有文本差异都只是连续空白个数（无任何非空白差异）；"
              f"{da.page_count} 页渲染像素完全一致。")
    else:
        why = []
        if n_bad_left:
            why.append(f"B 侧 {n_bad_left} 页仍有坏符")
        if n_text_bad:
            why.append(f"{n_text_bad} 页存在非空白文本差异或渲染差异")
        print("结论：" + "；".join(why or ["存在差异"]) + "，请人工检查！")
    da.close()
    db.close()
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="修复 pdf2zh 译文 PDF 中 ToUnicode 映射到 C0 控制符的缺陷")
    ap.add_argument("paths", nargs="*", help="<in.pdf> <out.pdf>，或配合 --check/--verify")
    ap.add_argument("--bad", default=",".join(hex(b) for b in DEFAULT_BAD),
                    help="坏字符代码集合，默认 0x01,0x03")
    ap.add_argument("--check", action="store_true", help="自检：统计每页控制符个数")
    ap.add_argument("--verify", action="store_true", help="比较两个 PDF 的文本与渲染一致性")
    ap.add_argument("--dry-run", action="store_true", help="只分析不写出")
    args = ap.parse_args(argv)

    bad = set()
    for part in re.split(r"[,\s]+", args.bad.strip()):
        if not part:
            continue
        try:
            v = int(part, 0)
        except ValueError:
            util.die(f"--bad 无法解析：{part!r}（例：--bad 0x1,0x3）")
        if not 0 <= v <= 0x10FFFF:
            util.die(f"--bad 超出 Unicode 范围（0..0x10FFFF）：{part!r}")
        bad.add(v)
    if not bad:
        util.die("--bad 为空")

    if not args.paths:
        ap.print_help()
        util.die("缺少输入路径（示例：fix_text_layer.py in.pdf out.pdf，或 --check x.pdf）")

    if args.check:
        return cmd_check(args.paths[0], bad)
    if args.verify:
        if len(args.paths) != 2:
            util.die("--verify 需要两个 PDF 路径：--verify <基准.pdf> <改后.pdf>")
        return cmd_verify(args.paths[0], args.paths[1], bad)
    if len(args.paths) != 2:
        ap.print_help()
        util.die("需要 <in.pdf> <out.pdf> 两个路径（或配合 --check/--verify）")
    return cmd_fix(args.paths[0], args.paths[1], bad, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
