# -*- coding: utf-8 -*-
"""列出 PDF 各页里的章节标题行，得到"章节 → 页码"映射。

用法： python sections.py <pdf>
退出码：0 正常 / 2 用法或输入错误。
"""
import sys, re
from pathlib import Path

import pymupdf

sys.path.insert(0, str(Path(__file__).resolve().parent))
import util  # noqa: E402

util.fix_console()

HEAD = re.compile(r'^\s*(\d+(?:\.\d+)*)\.?\s+(\S.{1,50})$')
KEY = ('参考文献', '致谢', '结论', '摘要', '附录', 'References', 'Acknowledg')


def main(pdf):
    doc = pymupdf.open(pdf)
    print('总页数', doc.page_count)
    for i, page in enumerate(doc):
        for raw in page.get_text().splitlines():
            line = ' '.join(raw.split())
            if not line or len(line) > 60:
                continue
            m = HEAD.match(line)
            if m and any(ch.isalpha() or '\u4e00' <= ch <= '\u9fff' for ch in m.group(2)):
                print(f'  p{i+1:<3} [{m.group(1)}] {m.group(2)}')
            elif line.startswith(KEY) and len(line) < 30:
                print(f'  p{i+1:<3} [--] {line}')


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print('用法：python sections.py <pdf>', file=sys.stderr)
        sys.exit(2)
    util.need_file(sys.argv[1], 'PDF')
    sys.exit(main(sys.argv[1]) or 0)
