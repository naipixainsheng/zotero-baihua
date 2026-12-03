# -*- coding: utf-8 -*-
"""把"新引擎重译的页"与"旧免费引擎重译的页"拼成同一份 22 页中文 mono。

用法： python merge.py <新译文.pdf> <旧译文.pdf> <out.pdf> <新译文占用的页码,如 2-11>

退出码：0=正常 / 2=用法或输入错误（页数不等、页号超范围、参数缺失）
"""
import sys
from pathlib import Path
import pymupdf

import util

sys.stdout.reconfigure(encoding='utf-8')

USAGE = '用法：python merge.py <新译文.pdf> <旧译文.pdf> <out.pdf> <新译文占用的页码,如 2-11>'


def parse(spec, n):
    """返回 (选中页集合, 超出 1..n 的页号)。范围写反/写法非法直接报错退出。"""
    out = set()
    for part in str(spec).replace('，', ',').split(','):
        part = part.strip()
        if not part:
            continue
        if '-' in part:
            a, b = part.split('-', 1)
            a, b = a.strip(), b.strip()
            if not (a.isdigit() and b.isdigit()):
                util.die(f'看不懂的页码写法：{part!r}（示例：2-11,13）')
            a, b = int(a), int(b)
            if a > b:
                util.die(f'页范围写反了：{part}（应为 小-大）')
            out |= set(range(a, b + 1))
        elif part.isdigit():
            out.add(int(part))
        else:
            util.die(f'看不懂的页码写法：{part!r}（示例：2-11,13）')
    bad = sorted(p for p in out if not 1 <= p <= n)
    return {p for p in out if 1 <= p <= n}, bad


def main(new_pdf, old_pdf, out_pdf, new_pages):
    util.need_file(new_pdf, '新译文 PDF')
    util.need_file(old_pdf, '旧译文 PDF')
    new, old = pymupdf.open(new_pdf), pymupdf.open(old_pdf)
    if new.page_count != old.page_count:
        util.die(f'两份 PDF 页数不等（新 {new.page_count} 页，旧 {old.page_count} 页），无法逐页拼接')
    sel, bad = parse(new_pages, new.page_count)
    if bad:
        util.die(f'页码超出范围（1-{new.page_count}）：{bad}')
    if not sel:
        util.die(f'没有选中任何页：{new_pages!r}')
    out = pymupdf.open()
    for i in range(new.page_count):
        src = new if (i + 1) in sel else old
        out.insert_pdf(src, from_page=i, to_page=i)
    util.atomic_save(out, out_pdf, garbage=4, deflate=True)   # P23：临时文件 + os.replace
    print(f'{out_pdf}  {Path(out_pdf).stat().st_size/1048576:.2f} MB  {out.page_count} 页')
    print('  新引擎页:', sorted(sel))
    print('  旧引擎页:', sorted(set(range(1, new.page_count + 1)) - sel))
    return 0


if __name__ == '__main__':
    if len(sys.argv) != 5:
        print(USAGE, file=sys.stderr)
        sys.exit(2)
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]))
