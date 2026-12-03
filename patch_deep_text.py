# -*- coding: utf-8 -*-
"""patch_deep_text.py — 把 pdf2zh 漏译/回退成英文的零星片段就地补译成中文。

背景：深度档 12 页翻译在最后因额度耗尽，55 段回退成原文；可见后果是
  p4 一句引导语、p11 数据可用性声明 + 利益冲突声明、以及 3 张表的英文表头。
逐段重译需要额度，这里做就地补丁：擦掉英文 → 在原位置写中文（同字号、同对齐）。

原理：
  1. 用 page.search_for 精确定位原文（多行则逐行定位后取并集）；
  2. 若该区域被某个有色填充矩形（表格底纹）包住，就用它的颜色做擦除底色，
     否则用白色 —— 保证不会在底纹上留白斑；
  3. add_redact_annot + apply_redactions(graphics=NONE) 只抹文字、不动矢量线条；
  4. insert_textbox 写入中文（微软雅黑，与 build.py 右栏同字体）。

用法：
  python patch_deep_text.py <in.pdf> <out.pdf> [--patches <json>] [--verify <原.pdf>]

退出码（全仓统一）：
  0 = 全部补丁都写上
  1 = 一条都没写上（补丁总数为 0 或全未定位）→ 不写出文件，需人工处理
  2 = 用法/输入错误
  3 = 写出产物但有补丁没写上（产物有确定性缺陷）

--patches <json>：把补丁清单外置，形如
    [{"page": 4, "part": "...", "occ": 0, "new": "...", "size": 8.0, "align": 0}, ...]
  或 [[页号, 原文(或原文数组), 第几处, 译文, 字号, 对齐], ...]
**不传 --patches 时用下面的内置清单，它只适用 Gu 2022 那篇论文**（对别的论文 0 命中）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pymupdf

import util

util.fix_console()

FONT = "C:/Windows/Fonts/msyh.ttc"

# (页号1基, 原文 或 [多行原文], 第几处(仅 str 时用), 译文, 字号, 对齐 0=左 1=中)
# ⚠ 仅供 Gu 2022 使用 —— 其它论文请用 --patches <json> 传入自己的清单。
PATCHES = [
    # ── 正文：p4 式(16) 前的引导语（两行，回退成英文）
    (4,
     ["For a homogeneous, isotropic and linear elastic solid, the following",
      "stress equilibrium equations can be obtained:"],
     None,
     "对于均质、各向同性的线弹性固体，可得以下应力平衡方程：",
     8.0, 0),
    # ── p11 数据可用性 + 利益冲突声明
    (11, "Data will be made available on request.", 0,
     "数据可应要求提供。", 8.0, 0),
    (11,
     ["The authors declare that they have no known competing financial",
      "interests or personal relationships that could have appeared to influence",
      "the work reported in this paper."],
     None,
     "作者声明：他们不存在任何可能被合理认定为影响本文所报告工作的已知竞争性经济利益或个人关系。",
     8.0, 0),
    # ── p6 表2 表头（两组，各 3 列；同名表头按出现顺序逐个补）
    (6, "Exact solution", 0, "精确解", 6.4, 1),
    (6, "Exact solution", 1, "精确解", 6.4, 1),
    (6, "Present solution", 0, "当前解", 6.4, 1),
    (6, "Present solution", 1, "当前解", 6.4, 1),
    (6, "Relative errors", 0, "相对误差", 6.4, 1),
    # ── p8 表4 表头
    (8, "Relative errors", 0, "相对误差", 6.4, 1),
    (8, "Activation functions", 0, "激活函数", 6.4, 1),
    # ── p9 表6 表头（两个子域各一处）
    (9, "Present PINNs", 0, "当前 PINNs", 6.4, 1),
    (9, "Present PINNs", 1, "当前 PINNs", 6.4, 1),
    # ── p4 式(18) 后的括注
    (4, "or in index notation", 0, "或写成指标记法", 8.0, 0),
    # ── p9 表6 的切向应力表头
    (9, "Tangential stress σθ", 0, "切向应力 σθ", 6.4, 1),
]


def find_all(page, text):
    """返回该页所有命中（合并同一视觉行相邻碎块）。"""
    rects = page.search_for(text)
    if not rects:
        return []
    # 按 y 聚类成行再按 x 合并
    rects = sorted(map(pymupdf.Rect, rects), key=lambda r: (round((r.y0 + r.y1) / 2), r.x0))
    out = []
    for r in rects:
        if out and abs((r.y0 + r.y1) / 2 - (out[-1].y0 + out[-1].y1) / 2) <= 5 and r.x0 - out[-1].x1 <= 6:
            out[-1] |= r
        else:
            out.append(pymupdf.Rect(r))
    return out


def bg_for(drawings, rect):
    """若 rect 被有色填充矩形（表格底纹）包住，返回其颜色，否则白色。

    drawings 由调用方按页缓存传入（P34：同一页多条补丁不必重复 get_drawings()）。
    """
    best = None
    for g in drawings:
        if g.get("fill") is None:
            continue
        gr = pymupdf.Rect(g["rect"])
        if gr.contains(rect) and (best is None or gr.get_area() < best[0].get_area()):
            best = (gr, g["fill"])
    if best is None:
        return (1, 1, 1)
    col = best[1]
    if max(col) > 0.985 and min(col) > 0.985:      # 近白 → 当成白底
        return (1, 1, 1)
    return tuple(col)


def load_patches(path):
    """读外置补丁清单（支持对象数组或数组的数组写法）。"""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        util.die(f'补丁清单读取失败：{path}（{e}）')
    if isinstance(data, dict):
        data = data.get('patches') or data.get('PATCHES') or []
    if not isinstance(data, list):
        util.die(f'补丁清单格式错误（应为数组）：{path}')
    out = []
    for i, it in enumerate(data, 1):
        try:
            if isinstance(it, dict):
                occ = it.get('occ')
                occ = 0 if occ is None else int(occ)     # 单行原文默认取第 1 处
                out.append((int(it['page']), it.get('part', it.get('old')), occ,
                            it.get('new'), float(it.get('size', 8.0)), int(it.get('align', 0))))
            else:
                pno, part, occ, new, size, align = it
                out.append((int(pno), part, occ, new, float(size), int(align)))
        except (KeyError, TypeError, ValueError) as e:
            util.die(f'补丁清单第 {i} 条格式错误：{it!r}（{e}）')
        if not str(out[-1][3] or '').strip():
            util.die(f'补丁清单第 {i} 条缺少译文 new')
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("--patches", help="补丁清单 JSON（不传则用内置 Gu2022 清单）")
    ap.add_argument("--verify")
    a = ap.parse_args()

    util.need_file(a.src, '输入 PDF')
    util.check_in_out(a.src, a.out)
    if a.patches:
        util.need_file(a.patches, '--patches 补丁清单')
    if a.verify:
        util.need_file(a.verify, '--verify 基准 PDF')

    if a.patches:
        patches = load_patches(a.patches)
        print(f"补丁清单：{a.patches}（{len(patches)} 条）")
    else:
        patches = PATCHES
        print("=" * 74, file=sys.stderr)
        print("警告：未提供 --patches，使用**内置补丁清单**——该清单只适用 Gu 2022 那篇论文；",
              file=sys.stderr)
        print("      对其它论文必然 0 命中。请用 --patches <json> 传入本论文的补丁清单。",
              file=sys.stderr)
        print("=" * 74, file=sys.stderr)

    doc = pymupdf.open(a.src)
    jobs = []                      # (page_idx, redact_rect, color, text, size, align, box)
    draw_cache = {}                # P34：每页只 get_drawings() 一次
    for pno, part, occ, new, size, align in patches:
        if not 1 <= pno <= doc.page_count:
            util.die(f'补丁清单第 {pno} 页超出源文件范围（1-{doc.page_count}）')
        page = doc[pno - 1]
        rects = []
        if isinstance(part, str):
            hits = find_all(page, part)
            print(f"  · p{pno} {part!r} 命中 {len(hits)} 处，取第 {occ} 处")
            if len(hits) > occ:
                rects.append(hits[occ])
        else:
            for comp in part:
                hits = find_all(page, comp)
                if hits:
                    rects.append(hits[0])
                else:
                    print(f"  !! p{pno} 未定位：{comp!r}", file=sys.stderr)
            if len(rects) != len(part):
                print(f"  !! p{pno} 多行片段不齐（{len(rects)}/{len(part)}），跳过", file=sys.stderr)
                rects = []
        if not rects:
            print(f"  !! p{pno} 整条跳过（未定位到原文）", file=sys.stderr)
            continue
        union = pymupdf.Rect(rects[0])
        for r in rects[1:]:
            union |= r
        pad = 0.8
        red = pymupdf.Rect(union.x0 - pad, union.y0 - pad, union.x1 + pad, union.y1 + pad)
        if pno not in draw_cache:
            draw_cache[pno] = page.get_drawings()
        col = bg_for(draw_cache[pno], union)
        jobs.append((pno - 1, red, col, new, size, align, pymupdf.Rect(union)))

    total = len(jobs)
    if total == 0:
        print(f"\n补丁 0/{len(patches)}：清单里的补丁一条也没能定位，未做任何修改，不写出文件。",
              file=sys.stderr)
        if not a.patches:
            print("（提示：内置清单只适用 Gu 2022，请用 --patches 传入本论文的补丁清单）",
                  file=sys.stderr)
        doc.close()
        return 1

    # 擦除（只抹文字，保留矢量）
    by_page = {}
    for j in jobs:
        by_page.setdefault(j[0], []).append(j)
    for pidx, lst in by_page.items():
        page = doc[pidx]
        for _, red, col, *_ in lst:
            page.add_redact_annot(red, fill=col)
        page.apply_redactions(
            images=pymupdf.PDF_REDACT_IMAGE_NONE,
            graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
            text=pymupdf.PDF_REDACT_TEXT_REMOVE,
        )

    # 写字
    ok = 0
    for pidx, red, col, text, size, align, box in jobs:
        page = doc[pidx]
        tb = pymupdf.Rect(box.x0, box.y0 - 1.2, box.x1 + 2, box.y1 + 1.2)
        rc = page.insert_textbox(tb, text, fontsize=size, fontname="FarEast",
                                 fontfile=FONT, align=align, color=(0, 0, 0),
                                 lineheight=1.25)
        if rc < 0:
            # 放不下 → 向上扩一行再试
            tb = pymupdf.Rect(box.x0, box.y0 - size * 1.35, box.x1 + 2, box.y1 + 1.2)
            rc = page.insert_textbox(tb, text, fontsize=size, fontname="FarEast",
                                     fontfile=FONT, align=align, color=(0, 0, 0),
                                     lineheight=1.25)
        print(f"  p{pidx+1} {'OK ' if rc >= 0 else '溢'} {text[:26]}…" + ("" if rc >= 0 else f" rc={rc}"))
        ok += rc >= 0

    if ok == 0:
        print(f"\n警告：补丁 0/{total} 成功（一条都没写上），未做任何修改，不写出文件。",
              file=sys.stderr)
        doc.close()
        return 1

    doc.subset_fonts()
    util.atomic_save(doc, a.out, garbage=4, deflate=True)
    doc.close()

    if a.verify:
        old = pymupdf.open(a.verify)
        new = pymupdf.open(a.out)
        bad = 0
        for i in range(min(old.page_count, new.page_count)):
            t = new[i].get_text()
            if len(t) < len(old[i].get_text()) * 0.8:
                print(f"  !! p{i+1} 文本量骤降 {len(old[i].get_text())} → {len(t)}")
                bad += 1
        n_pages = new.page_count
        old.close()
        new.close()
        print(f"校验：{n_pages} 页，文本量异常 {bad} 页")

    if ok < total:
        print(f"\n写入 {a.out}｜补丁 {ok}/{total} 成功（{total - ok} 条没写上，产物有缺陷）",
              file=sys.stderr)
        return 3
    print(f"\n写入 {a.out}｜补丁 {ok}/{total} 成功")
    return 0


if __name__ == "__main__":
    sys.exit(main())
