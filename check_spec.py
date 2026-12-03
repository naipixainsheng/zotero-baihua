# -*- coding: utf-8 -*-
"""规格预检：锚点能不能搜到 + 详略是否得当（写规格后、build 之前必跑）。

用法：
  python check_spec.py <spec.json> [--json report.json] [--strict]

检查三类问题：
  A. 锚点（硬门槛）——missed = 完全搜不到；weak = 只匹配到很短的一截 / 跨行
     （build 的 `max` 默认 1，跨行的引文只会标到第一行）；ambig = 同一短语在本页多处命中
     （build 也只会标第一处，key/warn 这类整句锚点会标错位置）。
  B. 详略（软提醒）——右栏 200pt 宽、正文 8.6pt，一条批注正文超过 ~140 字会挤；
     详解页单块超过 ~450 字有溢出风险（真正溢出的兜底在 build report + verify）。
  C. 结构（软提醒）——每页 marks 6–10 / col 3–6；大节之间要有 digest（相邻 digest 间隔 >4 页提醒）。

门槛口径（与 SKILL.md §4 一致）：
  硬门槛 = missed = 0 且 weak = 0，不达标 exit 1。
  AMBIG / 详略 / 结构默认只是软提醒（不影响退出码）；加 --strict 才一起算不达标。
  末尾会打印机器可读的 `GATE=pass|warn|fail`。
"""
import argparse
import json
import pathlib
import sys

WORK = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(WORK))
import util

util.fix_console()
import pymupdf


def line_occurrences(p, q):
    """按「视觉行」数 q 在本页出现了几次。

    不能直接用 page.search_for() 的返回条数：MuPDF 会把一个数字按字体切成多段
    （实测 p6 的 '6.2978×10−3' 返回 6 段，其实是同一处的 6 个 span 碎片），
    于是「1 处」被误判成「6 处」。这里把每行的 span 文本拼起来再找，才是真正的次数。
    跨行的长引文在这里会数到 0，那种情况由 weak（used 比例 / rows>1）负责兜住。
    """
    key = ''.join(str(q).split())
    if not key:
        return 0
    n = 0
    for blk in p.get_text('dict')['blocks']:
        for ln in blk.get('lines', []):
            txt = ''.join(sp['text'] for sp in ln['spans'])
            if key in ''.join(txt.split()):
                n += 1
    return n


def main(argv=None):
    ap = argparse.ArgumentParser(description='规格预检：锚点 + 详略 + 结构')
    ap.add_argument('spec', nargs='?', default=None, help='spec JSON（默认 spec_gu2d.json）')
    ap.add_argument('--json', help='把结果也写一份 JSON 到这里')
    ap.add_argument('--strict', action='store_true',
                    help='把 AMBIG / 详略 / 结构提醒也算作不达标')
    a = ap.parse_args(argv)

    spec_path = pathlib.Path(a.spec) if a.spec else (WORK / 'spec_gu2d.json')
    if not spec_path.exists():
        util.die(f'spec 不存在：{spec_path}')
    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    util.need_file(spec.get('src'), '源 PDF')

    # 借 build.py 的 smart_search（不执行它的 main）
    ns = {'__name__': 'buildmod', '__file__': str(WORK / 'build.py')}
    exec(compile((WORK / 'build.py').read_text(encoding='utf-8'), 'build.py', 'exec'), ns)
    smart_search = ns['smart_search']

    doc = pymupdf.open(spec['src'])
    explicit = bool(spec.get('only_pages') or spec.get('asis_pages'))
    keep, only, asis = util.keep_pages(spec, doc.page_count)
    orphan = util.orphan_digests(spec)

    missed, weak, ok, ambig = [], [], 0, []
    style, struct = [], []

    if orphan:
        struct.append(('详解页会被丢弃',
                       'after %s' % orphan,
                       'digests.after 不在 only_pages/asis_pages 里 → build 现在会直接报错'))

    for pg in spec['pages']:
        pno = pg['src']
        marks = pg.get('marks', [])
        cols = pg.get('col', [])
        if explicit and pno not in keep:
            if marks or cols:
                style.append(('页不在保留集合',
                              pno,
                              'only_pages/asis_pages 里没有这一页，build 会整页丢掉，'
                              '这 %d 条 marks / %d 条 col 不会生效' % (len(marks), len(cols))))
            continue
        if pno in asis and (marks or cols):
            style.append(('asis 页写了批注',
                          pno,
                          'asis_pages 的页不加宽、不打批注，这 %d 条 marks / %d 条 col 不会生效'
                          % (len(marks), len(cols))))
        p = doc[pno - 1]
        for mk in marks:
            q = mk['q']
            rects, used, frag = smart_search(p, q)
            if not rects:
                missed.append((pno, mk['k'], q))
            else:
                ok += 1
                tot = sum(x.width for x in rects)
                occ = line_occurrences(p, q)
                if occ > 1:
                    # 真正意义上的 ambig：同一短语在本页出现 >1 次，build 只会标第一处
                    ambig.append((pno, mk['k'], q,
                                  '多处命中 %d 处 used=%d/%d' % (occ, used, len(q))))
                if len(q) >= 12 and (used < len(q) * 0.75 or len(rects) > 1):
                    # 跨行也算 weak：build 的 max 默认 1，只会标到合并后的第一行
                    weak.append((pno, mk['k'], q, 'used=%d/%d rows=%d w=%.1f'
                                 % (used, len(q), len(rects), tot)))
            n = mk.get('n', '')
            if mk['k'] in ('key', 'warn', 'term'):
                # 批注 content 是点开高亮后在 Zotero 侧栏显示的文字，可以比右栏长；
                # 但超过 ~150 字在侧栏要滚好几屏，读者不会看。
                if len(n) > 150:
                    style.append(('mark 太长', pno, '%d 字：%s…' % (len(n), n[:24])))
                elif len(n) < 8:
                    style.append(('mark 太短', pno, '%d 字：%s' % (len(n), n)))
        # 右栏溢出是最常见的版式事故：200pt 宽、8.6pt 字号，一页大约 26 字/行 × 86 行
        col_chars = sum(len(c.get('t', '')) + len(c.get('d', '')) for c in cols)
        if col_chars > 1600:
            style.append(('右栏总量偏大', pno, '%d 字（约 1600 字是 8.6pt 的上限）' % col_chars))
        for c in cols:
            d = c.get('d', '')
            if len(d) > 140:
                style.append(('右栏条太长', pno, '%d 字：%s…' % (len(d), d[:24])))
            elif len(d) < 15:
                style.append(('右栏条太短', pno, '%d 字：%s' % (len(d), d)))
        if marks and not (6 <= len(marks) <= 10):
            struct.append(('marks 条数', pno, len(marks)))
        if cols and not (3 <= len(cols) <= 6):
            struct.append(('col 条数', pno, len(cols)))

    for d in spec['digests']:
        for b in d['blocks']:
            t = b.get('p', '')
            if len(t) > 450:
                style.append(('详解块太长', 'after p%d' % d['after'], '%d 字：%s…' % (len(t), t[:24])))
            elif len(t) < 25 and not b.get('h'):
                style.append(('详解块太短', 'after p%d' % d['after'], '%d 字：%s' % (len(t), t)))

    # 结构：digest 间距
    srcs = sorted(pg['src'] for pg in spec['pages']) or [doc.page_count]
    dig_after = sorted(d['after'] for d in spec['digests'])
    prev = 0
    for x in dig_after + [max(srcs)]:
        if x - prev > 4:
            struct.append(('digest 间隔过大', '%d→%d' % (prev, x), '%d 页没有详解页' % (x - prev)))
        prev = x

    total = sum(len(pg.get('marks', [])) for pg in spec['pages'])
    print('spec =', spec_path.name)
    print('marks total', total, '| ok', ok, '| MISSED', len(missed),
          '| WEAK', len(weak), '| AMBIG(多处命中)', len(ambig))
    for m in missed:
        print('   MISSED p%-3d %-5s %s' % m)
    for m in weak:
        print('   WEAK   p%-3d %-5s %r %s' % (m[0], m[1], m[2], m[3]))
    for m in ambig:
        print('   AMBIG  p%-3d %-5s %r %s' % (m[0], m[1], m[2], m[3]))
    print('--- 详略提醒', len(style))
    for s in style:
        print('   %-14s p%-9s %s' % s)
    print('--- 结构提醒', len(struct))
    for s in struct:
        print('   %-14s %-9s %s' % s)
    print('--- 逐页')
    for pg in spec['pages']:
        print('  p%-3d marks=%d col=%d' % (pg['src'], len(pg.get('marks', [])), len(pg.get('col', []))))
    for d in spec['digests']:
        cnt = sum(len(b.get('p', '')) for b in d['blocks'])
        print('  digest after p%-3d blocks=%d chars=%d  %s'
              % (d['after'], len(d['blocks']), cnt, d['title']))

    hard = (len(missed) == 0 and len(weak) == 0)
    soft = len(ambig) + len(style) + len(struct)
    if not hard:
        gate = 'fail'
    elif soft and a.strict:
        gate = 'fail'
    elif soft:
        gate = 'warn'
    else:
        gate = 'pass'
    print('--- 门槛：硬门槛（missed=0 且 weak=0）%s | AMBIG %d | 详略 %d | 结构 %d | --strict=%s'
          % ('通过' if hard else '不通过', len(ambig), len(style), len(struct), a.strict))
    print('GATE=' + gate)

    if a.json:
        pathlib.Path(a.json).write_text(json.dumps({
            'spec': spec_path.name, 'marks_total': total, 'ok': ok,
            'missed': missed, 'weak': [list(w) for w in weak],
            'ambig': [list(x) for x in ambig],
            'style': style, 'struct': struct, 'orphan_digests': orphan,
            'gate_pass': hard, 'gate': gate,
        }, ensure_ascii=False, indent=1), encoding='utf-8')
        print('report ->', a.json)

    return 0 if gate != 'fail' else 1


if __name__ == '__main__':
    sys.exit(main())
