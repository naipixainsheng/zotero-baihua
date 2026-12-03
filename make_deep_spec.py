# -*- coding: utf-8 -*-
r"""组装「深度版」规格：沿用快版的 pages/anchors，换掉 src、digests（与可选的右栏 col）。

用法：
  python make_deep_spec.py --pages spec_gu2d_fixed.json --digests digests_deep.json \
      --src gu2d_mono_deep.pdf --out spec_gu2d_deep.json --out-pdf F:\...\Gu2022_..._深度版.pdf \
      [--col col_deep.json]

--pages ：提供 pages[]（marks/col）的既有 spec
--digests：7 张详解页的 JSON（数组，元素形如 {after,title,sub,blocks}），或带 digests 键的对象
--col   ：可选，{"1":[{k,t,d}...], ...} 覆盖每页右栏；缺省则沿用 --pages 里的 col
--src   ：深度版 mono PDF 的路径（写进 spec.src）
--out   ：写出的 spec 路径
--out-pdf：成品路径（写进 spec.out）
"""
import argparse
import json
import pathlib

import util

util.fix_console()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--pages', required=True)
    ap.add_argument('--digests', required=True)
    ap.add_argument('--col')
    ap.add_argument('--src', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--out-pdf', required=True)
    a = ap.parse_args()

    util.need_file(a.src, '--src 指向的 mono PDF')

    spec = json.load(open(a.pages, encoding='utf-8'))
    dj = json.load(open(a.digests, encoding='utf-8'))
    digests = dj['digests'] if isinstance(dj, dict) else dj
    col = json.load(open(a.col, encoding='utf-8')) if a.col else None

    spec['src'] = str(pathlib.Path(a.src).resolve())
    spec['out'] = str(pathlib.Path(a.out_pdf).resolve())
    spec['digests'] = digests

    # P32：after 必须落在 spec 的 pages 里，否则该详解页会被下游静默丢弃
    page_nos = {int(p['src']) for p in spec['pages']}
    bad = [d.get('after') for d in digests if d.get('after') not in page_nos]
    if bad:
        util.die('详解页 digests[].after=%s 不在 pages 里（可选页号：%s），会被静默丢弃；'
                 '请先修正 digests 的 after 再生成 spec' % (bad, sorted(page_nos)))
    orph = util.orphan_digests(spec)
    if orph:
        util.warn('详解页 after=%s 落在 only_pages 之外，拼装时会丢失' % orph)

    n_col = 0
    if col:
        for pg in spec['pages']:
            key = str(pg['src'])
            if key in col:
                pg['col'] = col[key]
                n_col += 1
            else:
                print('  ! 第 %s 页在 col 文件里缺条目，沿用旧文案' % key)

    with open(a.out, 'w', encoding='utf-8') as f:
        json.dump(spec, f, ensure_ascii=False, indent=1)

    nm = sum(len(p.get('marks', [])) for p in spec['pages'])
    nc = sum(len(p.get('col', [])) for p in spec['pages'])
    print('写出 %s' % a.out)
    print('  src      = %s' % spec['src'])
    print('  out      = %s' % spec['out'])
    print('  col_w    = %s' % spec.get('col_w'))
    print('  pages    = %d（marks %d 条 / col %d 条，其中 %d 页用了新 col）'
          % (len(spec['pages']), nm, nc, n_col))
    print('  digests  = %d 张，after = %s' % (len(digests), [d['after'] for d in digests]))
    print('  only     = %s' % spec.get('only_pages'))


if __name__ == '__main__':
    main()
