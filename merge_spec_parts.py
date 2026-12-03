# -*- coding: utf-8 -*-
"""把 4 个 spec 片段 + 详解页合并成完整 spec。

用法：
  python merge_spec_parts.py <parts 前缀> <digests.json> <src.pdf> <out.pdf> <成品spec.json>

例：
  python merge_spec_parts.py specpart digests_raissi_deep.json raissi_all_new_22p_fixed.pdf raissi_deep.pdf spec_raissi_deep.json

约定：片段文件名 specpart_a.json .. specpart_d.json，每个只含 {"pages":[...]}。
合并时按 src 排序、校验覆盖连续、每个 src 只出现一次、digests.after 必须在覆盖范围内。
"""
import json
import pathlib
import sys

import pymupdf


def main(argv):
    if len(argv) != 6:
        print(__doc__)
        return 2
    prefix, dig_path, src_pdf, out_pdf, out_spec = argv[1:]

    parts = []
    for letter in 'abcdefgh':
        p = pathlib.Path(f'{prefix}_{letter}.json')
        if p.exists():
            parts.append(p)
    if not parts:
        print(f'错误：找不到任何 {prefix}_*.json 片段')
        return 2

    pages = []
    for p in parts:
        d = json.loads(p.read_text(encoding='utf-8'))
        got = d['pages'] if isinstance(d, dict) else d
        print(f'  {p.name}: {len(got)} 页 -> src {[x["src"] for x in got]}')
        pages += got

    srcs = [int(x['src']) for x in pages]
    dup = sorted({s for s in srcs if srcs.count(s) > 1})
    if dup:
        print(f'错误：重复的 src 页号 {dup}')
        return 2

    pages.sort(key=lambda x: int(x['src']))
    srcs = [int(x['src']) for x in pages]
    n = pymupdf.open(src_pdf).page_count
    if srcs != list(range(1, n + 1)):
        print(f'错误：合并后覆盖 {srcs[0]}..{srcs[-1]} 共 {len(srcs)} 页，'
              f'但源文件 {n} 页需要连续覆盖 1..{n}')
        miss = sorted(set(range(1, n + 1)) - set(srcs))
        if miss:
            print(f'      缺少的页：{miss}')
        return 2

    digests = json.loads(pathlib.Path(dig_path).read_text(encoding='utf-8'))
    for d in digests:
        if int(d['after']) not in set(srcs):
            print(f'错误：digest after={d["after"]} 不在覆盖页里')
            return 2

    spec = {
        'src': str(src_pdf),
        'out': str(out_pdf),
        'col_w': 200,
        'only_pages': srcs,
        'pages': pages,
        'digests': digests,
    }
    for p in pages:
        p.pop('legend', None)
    pages[0]['legend'] = True

    pathlib.Path(out_spec).write_text(
        json.dumps(spec, ensure_ascii=False, indent=1), encoding='utf-8')
    tm = sum(len(p.get('marks', [])) for p in pages)
    tc = sum(len(p.get('col', [])) for p in pages)
    print(f'合并完成 -> {out_spec}')
    print(f'  pages {len(pages)} | marks {tm} | col {tc} | digests {len(digests)}')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
