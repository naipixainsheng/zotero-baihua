# -*- coding: utf-8 -*-
"""fixanchor.py —— 把 spec 里的锚点对齐到**新译文**，比 reanchor.py 更激进：

区别：
  1) 归一化不只看空白，还把各种连字符（‐‑‒–—−）与全角括号统一，
     这样「反应–扩散 系统 领域」能直接按「反应扩散系统领域」命中，
     不会退化成只搜到「扩散系统领域」的半截锚点；
  2) 命中后写回的是**原始渲染文本片段**（含 pdf2zh 插的空格与连字符），
     不是归一化串，build 时 search_for 能一次命中；
  3) 归一化仍失手时才用 difflib 滑窗造候选，并强制候选在页面唯一。

用法:
  python fixanchor.py <spec.json> <pdf> [--write out.json] [--json rep.json] [--only 4,5,10]
"""
import argparse
import difflib
import json
import pathlib
import re
import sys

import pymupdf

import util

util.fix_console()

WORK = pathlib.Path(__file__).resolve().parent
DASH = '‐‑‒–—−－'
_TRANS = {ord(c): '-' for c in DASH}


def load_smart_search():
    ns = {'__name__': 'buildmod', '__file__': str(WORK / 'build.py')}
    exec(compile((WORK / 'build.py').read_text(encoding='utf-8'), 'build.py', 'exec'), ns)
    return ns['smart_search']


def norm(s, drop_dash=False):
    """归一化：去空白 + 连字符统一（drop_dash 时连字符整块丢掉）。

    返回 (归一化串, 每个归一化字符在原文中的起始下标)，下标用于把命中段还原成
    原始渲染文本（含 pdf2zh 插的空格、破折号），这样 search_for 才能一次命中。
    """
    out, idx = [], []
    for i, ch in enumerate(s):
        if ch.isspace():
            continue
        if drop_dash and ch in DASH:
            continue
        out.append(ch.translate(_TRANS))
        idx.append(i)
    return ''.join(out), idx


def visual_lines(page):
    out = []
    for b in page.get_text('dict')['blocks']:
        if b.get('type') != 0:
            continue
        for ln in b['lines']:
            t = ''.join(s['text'] for s in ln['spans'])
            if t.strip():
                out.append(t.rstrip())
    return out


def _unique(smart_search, page, cand):
    """用 build.py 的 smart_search 判唯一。

    它会把跨 span 的碎片合并成 1 个矩形；直接数 page.search_for 的 rect 个数会把
    「反应–扩散 系统 领域」这种一行多 span 的锚点误判成多命中（实测 5 个 rect）。
    """
    rects, used, _ = smart_search(page, cand)
    return len(rects) == 1 and used >= len(cand) * 0.75


def exact_in_lines(page, q, smart_search=None):
    """归一化整串命中：返回原始片段（同视觉行内、唯一命中）。"""
    for dd in (False, True):
        nq, _ = norm(q, dd)
        if len(nq) < 4:
            continue
        for line in visual_lines(page):
            nl, idx = norm(line, dd)
            i = nl.find(nq)
            if i < 0:
                continue
            a, b = idx[i], idx[i + len(nq) - 1]
            cand = line[a:b + 1].strip()
            if len(cand) < 4:
                continue
            if smart_search is None or _unique(smart_search, page, cand):
                return cand, 1.0
    return None


def _clean_bounds(line, a, b):
    """右边界必须是完整词（空格/标点/行尾）。

    滑窗容易抠出「同时保持稳定性和高预」这种半截锚点——pdf2zh 会在视觉行末尾
    把一个词劈开（页 6 的行尾正是「高预」，下一行才是「测精度」），高亮上去像
    漏字，这类候选一律不要。左边界放宽：以「在/和/与」开头在中文里读起来仍完整。
    """
    right = ' \u3000，。；：、（）()【】'
    return b + 1 >= len(line) or line[b + 1] in right


def _good_len(cand, nq_len):
    """锚点长度卡 6–20：太短看不出指向，太长高亮条会横跨半行。"""
    L = len(norm(cand, True)[0])
    return 6 <= L <= 20 and L >= max(6, nq_len * 0.6)


def fuzzy_in_lines(page, q, min_ratio=0.6, smart_search=None):
    """滑窗造候选：归一化后在视觉行内取等长窗口比对，取最像且唯一可搜的。"""
    nq, _ = norm(q, True)
    L = len(nq)
    lo, hi = max(5, L - 6), min(30, L + 6)
    scored, seen = [], set()
    for line in visual_lines(page):
        nl, idx = norm(line, True)
        if len(nl) < 6:
            continue
        for w in range(lo, hi + 1):
            if w > len(nl):
                break
            for i in range(0, len(nl) - w + 1):
                r = difflib.SequenceMatcher(None, nq, nl[i:i + w]).ratio()
                if r < min_ratio:
                    continue
                a, b = idx[i], idx[i + w - 1]
                if not _clean_bounds(line, a, b):
                    continue
                cand = line[a:b + 1].strip()
                if len(cand) < 5 or cand in seen:
                    continue
                if not _good_len(cand, L):
                    continue
                seen.add(cand)
                scored.append((r, cand))
    scored.sort(key=lambda x: -x[0])
    for r, cand in scored[:8]:
        if smart_search is None or _unique(smart_search, page, cand):
            return cand, round(r, 3)
    return None


def pick_sentence(page, q, max_len=20, smart_search=None):
    """在视觉行内取一句完整中文（按 ，。 切），挑与 q 最像且页面唯一的那句。

    译文换过之后，滑窗常常只能抠出「同时保持稳定性和高预」这种半截词；宁可换
    一句完整、同一视觉行、页面唯一的句子，锚点落在纸上才看得出指向哪里。
    """
    nq, _ = norm(q, True)
    if len(nq) < 3:
        return None
    key = nq[:3]
    best_key, best_all = None, None
    for line in visual_lines(page):
        nl, _ = norm(line, True)
        has_key = key in nl
        for seg in re.split(r'[，。；：！？,;]', line):
            cand = seg.strip(' ，。；：、')
            if not (6 <= len(cand) <= max_len):
                continue
            r = difflib.SequenceMatcher(None, nq, norm(cand, True)[0]).ratio()
            if has_key and (best_key is None or r > best_key[0]):
                best_key = (r, cand)
            if best_all is None or r > best_all[0]:
                best_all = (r, cand)
    for best in (best_key, best_all):
        if best and best[0] >= 0.45 and (
                smart_search is None or _unique(smart_search, page, best[1])):
            return best[1], round(best[0], 3)
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('spec')
    ap.add_argument('pdf')
    ap.add_argument('--write')
    ap.add_argument('--json')
    ap.add_argument('--only')
    ap.add_argument('--min-ratio', type=float, default=0.6)
    a = ap.parse_args()

    util.need_file(a.spec, 'spec')
    util.need_file(a.pdf, 'PDF')
    if a.write:
        util.check_in_out(a.spec, a.write)

    spec = json.loads(pathlib.Path(a.spec).read_text(encoding='utf-8'))
    doc = pymupdf.open(a.pdf)
    smart_search = load_smart_search()
    only = None
    if a.only:
        only = {int(x) for x in a.only.replace('，', ',').split(',') if x.strip()}

    report = []
    fixed_exact = fixed_fuzzy = keep = bad = 0
    for pg in spec.get('pages', []):
        src = int(pg['src'])
        if only and src not in only:
            continue
        if src > len(doc):
            continue
        page = doc[src - 1]
        for mk in pg.get('marks', []):
            q = (mk.get('q') or '').strip()
            if not q:
                continue
            rects, used, _snip = smart_search(page, q)
            if len(rects) == 1 and used >= len(q) * 0.75:
                keep += 1
                continue
            item = {'page': src, 'k': mk.get('k'), 'old': q,
                    'old_hits': len(rects), 'old_used': used}
            hit = exact_in_lines(page, q, smart_search)
            if hit:
                mk['q'] = hit[0]
                item.update(new=hit[0], how='exact', ratio=1.0)
                fixed_exact += 1
            else:
                alts = mk.get('alt') or []
                if isinstance(alts, str):
                    alts = [alts]
                hit, how = None, None
                # 作者给的 alt 往往正好落在不会跨行断点的位置，优先于滑窗
                for cand_q in alts:
                    h = exact_in_lines(page, cand_q, smart_search)
                    if h:
                        hit, how = h, 'alt'
                        break
                if not hit:
                    hit = fuzzy_in_lines(page, q, a.min_ratio, smart_search)
                    how = 'fuzzy'
                if not hit:
                    # 译文改写幅度大时（如「具有 512 个模态的傅里叶谱离散化」→
                    # 「采用 512 个模态的谱」），阈值放到 0.45 才能抓到干净边界的那一段
                    hit = fuzzy_in_lines(page, q, 0.45, smart_search)
                    how = 'fuzzy-lo'
                if not hit or len(norm(hit[0], True)[0]) < max(6, len(norm(q, True)[0]) * 0.85):
                    alt = pick_sentence(page, q, smart_search=smart_search)
                    if alt:
                        hit, how = alt, 'sentence'
                if hit:
                    mk['q'] = hit[0]
                    item.update(new=hit[0], how=how, ratio=hit[1])
                    fixed_fuzzy += 1
                else:
                    item.update(new=None, how='none')
                    bad += 1
            report.append(item)

    print('spec   = %s' % a.spec)
    print('PDF    = %s（%d 页）' % (a.pdf, len(doc)))
    print('锚点检查：保持 %d 条 / 归一化精确修复 %d 条 / 模糊修复 %d 条 / 未解决 %d 条'
          % (keep, fixed_exact, fixed_fuzzy, bad))
    for it in report:
        if it['new']:
            print('  p%-3d %-5s %r → %r (%s %.2f)'
                  % (it['page'], it['k'], it['old'], it['new'], it['how'], it['ratio']))
        else:
            print('  p%-3d %-5s %r  ** 未解决（hits=%d used=%d）'
                  % (it['page'], it['k'], it['old'], it['old_hits'], it['old_used']))

    if a.json:
        pathlib.Path(a.json).write_text(json.dumps(report, ensure_ascii=False, indent=1),
                                        encoding='utf-8')
        print('报告 → %s' % a.json)
    if a.write:
        pathlib.Path(a.write).write_text(json.dumps(spec, ensure_ascii=False, indent=1),
                                        encoding='utf-8')
        print('已写出 → %s' % a.write)
    if bad:
        print('\n仍有 %d 条锚点需人工处理 → exit 1' % bad, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
