# -*- coding: utf-8 -*-
"""把 PDF 指定页的文本导出为 txt（一页一个文件），便于用 read 工具细读。

用法： python dump_text.py <pdf> <out_dir> <页码,如 2 或 2-5 或 2,3,7>
超范围的页号打印警告后忽略（不再静默丢弃）。
退出码：0 正常 / 1 有页号被忽略（需人工确认）/ 2 用法或输入错误。
"""
import sys
from pathlib import Path

import pymupdf

sys.path.insert(0, str(Path(__file__).resolve().parent))
import util  # noqa: E402

util.fix_console()

USAGE = '用法：python dump_text.py <pdf> <out_dir> <页码,如 2 或 2-5 或 2,3,7>'


def parse_pages(spec, n):
    """返回 (选中页, 超出 1..n 的页号)。超范围的页号由调用方打印，不再静默丢弃。"""
    out = []
    for part in str(spec).split(','):
        part = part.strip()
        if '-' in part:
            a, b = part.split('-')
            out += list(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    bad = sorted({p for p in out if not 1 <= p <= n})
    return [p for p in out if 1 <= p <= n], bad


def main(pdf, out_dir, pages):
    util.need_file(pdf, 'PDF')
    doc = pymupdf.open(pdf)
    try:
        sel, ignored = parse_pages(pages, doc.page_count)
    except ValueError:
        util.die(f'页码写法看不懂：{pages!r}（示例：2 / 2-5 / 2,3,7）')

    outd = Path(out_dir)
    outd.mkdir(parents=True, exist_ok=True)
    if ignored:
        util.warn(f'忽略超范围页（源共 {doc.page_count} 页）：{ignored}')
    for pno in sel:
        t = doc[pno - 1].get_text()
        f = outd / f'p{pno:02d}.txt'
        f.write_text(t, encoding='utf-8')
        print(f'{f}  {len(t)} 字')
    print('总页数', doc.page_count, '| 导出页', sel)
    if ignored:
        print('忽略超范围页', ignored)
        return 1
    return 0


if __name__ == '__main__':
    if len(sys.argv) < 4:
        print(USAGE, file=sys.stderr)
        sys.exit(2)
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3]))
