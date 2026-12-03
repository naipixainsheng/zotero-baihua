# -*- coding: utf-8 -*-
"""找出 mono 里「整段仍是英文」的段落（pdf2zh 因额度/异常回退成原文的痕迹）。

用法：python _scan_untranslated.py <mono.pdf> [latio=0.6] [minlen=12]
"""
import re
import sys

import pymupdf

# 论文里常有 U+2212（数学减号）、U+00B1 之类，Windows 控制台默认 GBK 编不出来会直接崩，
# 整份扫描白跑。所以强制 stdout 用 UTF-8（同 util.fix_console 的做法，但本脚本要能独立跑）。
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except (AttributeError, ValueError):
    pass

CJK = re.compile(r'[\u4e00-\u9fff]')
LAT = re.compile(r'[A-Za-z]')


def latin_ratio(s):
    s = re.sub(r'\s+', ' ', s).strip()
    if not s:
        return 0.0
    n_lat = len(LAT.findall(s))
    return n_lat / max(1, len(s))


def main():
    pdf = sys.argv[1]
    th = float(sys.argv[2]) if len(sys.argv) > 2 else 0.6
    minlen = int(sys.argv[3]) if len(sys.argv) > 3 else 12
    doc = pymupdf.open(pdf)
    total = 0
    for pno in range(doc.page_count):
        page = doc[pno]
        d = page.get_text('dict')
        lines = []
        for blk in d['blocks']:
            if blk.get('type') != 0:
                continue
            for ln in blk['lines']:
                txt = ''.join(sp['text'] for sp in ln['spans'])
                lines.append((round(ln['bbox'][1], 1), round(ln['bbox'][3], 1), txt))
        # 把「拉丁占比高、且连续」的行并成段
        hits = [x for x in lines if len(x[2].strip()) >= minlen
                and latin_ratio(x[2]) >= th and not CJK.search(x[2])]
        if not hits:
            continue
        print('\n== p%d：%d 行疑似未翻译 ==' % (pno + 1, len(hits)))
        for y0, y1, txt in sorted(hits):
            if re.fullmatch(r'[\d\W_]+', txt.strip()):
                continue
            total += 1
            print('  y%-6.1f %s' % (y0, txt.strip()[:110]))
        # 顺带记下整页的英文段落总数
    print('\n合计疑似未翻译行：%d' % total)


if __name__ == '__main__':
    main()
