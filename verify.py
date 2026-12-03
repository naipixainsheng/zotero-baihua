# -*- coding: utf-8 -*-
"""样板验收：①渲染预览 PNG ②与源页做平移扫描对齐 ③列出批注 ④检查右栏有无侵入正文

用法： python verify.py <out.pdf> <src.pdf> <outdir> <prefix> [页码...]
页码指"原页号"（用于对齐比较）；默认全部。
"""
import sys
from pathlib import Path
import pymupdf
import numpy as np

import util

sys.stdout.reconfigure(encoding='utf-8')
ZOOM = 2.0
PREVIEW = 1.6


def gray(page, clip=None, zoom=ZOOM):
    pm = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip,
                         colorspace=pymupdf.csGRAY, alpha=False)
    a = np.frombuffer(pm.samples, dtype=np.uint8).reshape(pm.height, pm.width)
    return a


def best_shift(a, b, rad=8):
    """在 b 上平移扫描，返回 (dx,dy,mean|diff|) 最优值。"""
    best = (0, 0, 1e9)
    h, w = a.shape
    for dy in range(-rad, rad + 1):
        for dx in range(-rad, rad + 1):
            ys1, ys2 = max(0, dy), min(h, h + dy)
            xs1, xs2 = max(0, dx), min(w, w + dx)
            ca = a[ys1:ys2, xs1:xs2].astype(np.int16)
            cb = b[ys1 - dy:ys2 - dy, xs1 - dx:xs2 - dx].astype(np.int16)
            m = float(np.abs(ca - cb).mean())
            if m < best[2]:
                best = (dx, dy, m)
    return best


def main(out_pdf, src_pdf, outdir, prefix, pages=None):
    util.need_file(out_pdf, '成品 PDF')
    util.need_file(src_pdf, '源 PDF')
    doc = pymupdf.open(out_pdf)
    src = pymupdf.open(src_pdf)
    outd = Path(outdir)
    outd.mkdir(parents=True, exist_ok=True)
    W0 = src[0].rect.width
    print(f'输出 {doc.page_count} 页 | 源 {src.page_count} 页 | 源页宽 {W0:.2f}')

    # 源页号 → 输出页号（详解页会插入，按"源页顺序"推）
    for i, page in enumerate(doc):
        name = f'{prefix}_第{i+1}页'
        pm = page.get_pixmap(matrix=pymupdf.Matrix(PREVIEW, PREVIEW), alpha=False)
        f = outd / f'{name}.png'
        pm.save(f)
        ann = util.count_annots(doc, page)      # P36/P02：不实例化 annot 对象
        # 右栏里的文字最小 x（应 >= W0）
        colx = [b[0] for b in page.get_text('blocks') if b[0] > W0 - 1]
        print(f'  {f.name}  {pm.width}x{pm.height}  批注 {ann}  '
              f'右栏文字起点 min x={min(colx):.1f}' if colx else f'  {f.name}  无右栏文字')

    for spec in pages or []:
        try:
            sp, op = (int(x) for x in str(spec).split(':'))
        except ValueError:
            print(f'  跳过无法解析的页码参数 {spec!r}（应为 源页:输出页）', file=sys.stderr)
            continue
        if not 1 <= sp <= src.page_count or not 1 <= op <= doc.page_count:
            print(f'  跳过越界页码 {spec}（源 1-{src.page_count}，输出 1-{doc.page_count}）',
                  file=sys.stderr)
            continue
        s, o = src[sp - 1], doc[op - 1]
        clip = pymupdf.Rect(s.rect.x0, s.rect.y0, s.rect.x1, s.rect.y1)
        a = gray(s)
        b = gray(o, clip=clip)
        h = min(a.shape[0], b.shape[0]); w = min(a.shape[1], b.shape[1])
        dx, dy, m = best_shift(a[:h, :w], b[:h, :w])
        over = int((np.abs(a[:h, :w].astype(np.int16) - b[:h, :w].astype(np.int16)) > 40).sum())
        print(f'  对齐 源第{sp}页 → 输出第{op}页: 最佳平移 (dx={dx}, dy={dy}) '
              f'平均差 {m:.3f}/255  差异>40 的像素 {over}')
    doc.close(); src.close()


if __name__ == '__main__':
    if len(sys.argv) < 5:
        print('用法：python verify.py <out.pdf> <src.pdf> <outdir> <prefix> [源页:输出页 ...]',
              file=sys.stderr)
        sys.exit(2)
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5:]))
