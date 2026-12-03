# -*- coding: utf-8 -*-
"""reanchor.py —— 换了译文（或任何源 PDF 变了）之后，把 spec 里的锚点重新对齐。

对 spec 里每一条 mark：先用 build.py 的 smart_search 试原锚点；
失败（missing / weak）时，在本页的**同一视觉行内**滑动取窗口，用 difflib 相似度
打分，把「整行内唯一可搜到」的候选排出来，最佳者若超过阈值就写回。

用法:
  python reanchor.py <spec.json> <new_pdf>                 # 只报告（dry-run）
  python reanchor.py <spec.json> <new_pdf> --write out.json [--min-ratio 0.55]
  python reanchor.py <spec.json> <new_pdf> --only 4,5,10   # 只处理这些源页
  python reanchor.py <spec.json> <new_pdf> --json rep.json
"""
import argparse
import difflib
import json
import pathlib
import sys

import pymupdf

import util

util.fix_console()

WORK = pathlib.Path(__file__).resolve().parent


def load_smart_search():
    ns = {'__name__': 'buildmod', '__file__': str(WORK / 'build.py')}
    exec(compile((WORK / 'build.py').read_text(encoding='utf-8'), 'build.py', 'exec'), ns)
    return ns['smart_search']


def line_texts(page):
    out = []
    for b in page.get_text('dict')['blocks']:
        if b.get('type') != 0:
            continue
        for ln in b['lines']:
            t = ''.join(s['text'] for s in ln['spans'])
            if t.strip():
                out.append(t.rstrip())
    return out


def candidates(page, q, min_ratio=0.55):
    """返回 [(score, cand, nhits)] —— 同一行内、search_for 唯一命中的候选。"""
    L = len(q)
    lo, hi = max(6, L - 8), min(28, L + 8)
    scored = []
    for line in line_texts(page):
        if len(line) < 6:
            continue
        for w in range(lo, hi + 1):
            if w > len(line):
                break
            for i in range(0, len(line) - w + 1):
                cand = line[i:i + w].strip()
                if len(cand) < 6:
                    continue
                r = difflib.SequenceMatcher(None, q, cand).ratio()
                if r >= min_ratio:              # 入阈值与 CLI/打印保持一致
                    scored.append((r, cand))
    # 去重 + 取相似度最高的若干条再验 search_for（search_for 贵，省着用）
    scored.sort(key=lambda x: -x[0])
    out, seen = [], set()
    for r, cand in scored:
        if cand in seen:
            continue
        seen.add(cand)
        hits = page.search_for(cand)
        if len(hits) == 1:
            out.append((r, cand, 1))
        if len(out) >= 6:
            break
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('spec')
    ap.add_argument('pdf')
    ap.add_argument('--write')
    ap.add_argument('--json')
    ap.add_argument('--only')
    ap.add_argument('--min-ratio', type=float, default=0.55)
    a = ap.parse_args()

    util.need_file(a.spec, 'spec')
    util.need_file(a.pdf, '新译文 PDF')
    if a.write:
        util.check_in_out(a.spec, a.write)

    spec_path = pathlib.Path(a.spec)
    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    doc = pymupdf.open(a.pdf)
    smart_search = load_smart_search()

    only = None
    if a.only:
        only = {int(x) for x in a.only.replace('，', ',').split(',') if x.strip()}

    report, changed, unresolved = [], 0, 0
    for pg in spec.get('pages', []):
        src = int(pg['src'])
        if only and src not in only:
            continue
        if src > len(doc):
            continue
        page = doc[src - 1]
        for mk in pg.get('marks', []):
            q = mk.get('q', '')
            if not q:
                continue
            rects, used, _ = smart_search(page, q)
            # 与 check_spec 的判据保持一致（weak 线 0.75）：只要唯一命中且用上了
            # 查询串 3/4 以上，就属于「锚点还能用」，不该再换。
            # 旧判据写的是 0.999，等于要求逐字全中——多行/连字符/空格差异的锚点
            # 会被全数误判成「需要重锚」（实测 gu2d_deep_mono2 上 1 条、
            # fast 前 3 页 17 条），且替换结果往往比原锚点更含糊。
            ok = len(rects) == 1 and used >= len(q) * 0.75
            if ok:
                continue
            cands = candidates(page, q, a.min_ratio)
            best = cands[0] if cands else None
            item = {'page': src, 'k': mk.get('k'), 'old': q,
                    'old_hits': len(rects), 'old_used': used,
                    'cands': [{'ratio': round(r, 3), 'q': c} for r, c, _ in cands]}
            # 候选要是原查询串的子串，说明原文还在、只是没全中（常见于跨行/连字符），
            # 换成更短的子串会把「41 × 11」这类关键限定词丢掉 → 保留原锚点更稳。
            if best and best[0] >= a.min_ratio and best[1] not in q:
                item['new'] = best[1]
                item['ratio'] = round(best[0], 3)
                mk['q'] = best[1]
                changed += 1
            else:
                unresolved += 1
            report.append(item)

    print('spec   = %s' % a.spec)
    print('新 PDF = %s（%d 页）' % (a.pdf, len(doc)))
    print('需要重锚的 mark：%d 条，其中已自动替换 %d 条（阈值 %.2f）'
          % (len(report), changed, a.min_ratio))
    for it in report:
        print('  p%-3d %-5s 原 %r（hits=%d used=%d）' % (it['page'], it['k'], it['old'],
                                                        it['old_hits'], it['old_used']))
        if it.get('new'):
            print('        → 换 %r  (相似度 %.2f)' % (it['new'], it['ratio']))
        else:
            print('        → 没找到够像的，需人工处理')
        for c in it['cands'][:3]:
            print('           候选 %.2f %r' % (c['ratio'], c['q']))

    if a.json:
        pathlib.Path(a.json).write_text(json.dumps(report, ensure_ascii=False, indent=1),
                                        encoding='utf-8')
        print('报告 → %s' % a.json)
    if a.write:
        pathlib.Path(a.write).write_text(json.dumps(spec, ensure_ascii=False, indent=1),
                                        encoding='utf-8')
        print('已写出新 spec → %s' % a.write)
    if unresolved:
        print('\n未命中 %d 条锚点（需人工处理）→ exit 1' % unresolved, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
