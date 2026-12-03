# -*- coding: utf-8 -*-
"""
大白话批注 PDF 生成器  v2.1
输入：pdf2zh 产出的中文 mono PDF + 一个 JSON 规格文件
输出：每页 = [原中文页 | 右侧重点批注栏]，并在指定位置插入"大白话详解页"

实现要点：直接在原 PDF 上 set_mediabox 向右加宽（正文内容一字不动、不重新嵌入），
再在右栏画底/写字、在真实文本层上打 PDF 批注对象（Zotero 可直接看到）。
好处：文件体积≈原文件，正文文本层完好，批注锚在真文本上。

批注分级（颜色 + 形状双重区分）：
  term  术语/名词   → 青色下划线
  key   重点句      → 黄色高亮
  warn  易错/结论   → 粉色高亮
"""
import pymupdf, json, os, sys, html as H

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import util

util.fix_console()

COL_BG  = (0.955, 0.965, 0.982)
SEP     = (0.70, 0.77, 0.90)
PAGE_BG = (0.985, 0.988, 0.995)

KINDS = {
    'term': dict(shape='underline', color=(0.00, 0.58, 0.60), op=1.00, hex='#00989B', label='术语'),
    'key':  dict(shape='highlight', color=(1.00, 0.84, 0.10), op=0.42, hex='#D9A400', label='重点句'),
    'warn': dict(shape='highlight', color=(1.00, 0.42, 0.52), op=0.32, hex='#E0566E', label='易错/关键结论'),
}

FONT_CSS = """
@font-face {font-family: zh; src: url(msyh.ttc);}
@font-face {font-family: zh; src: url(msyhbd.ttc); font-weight: bold;}
* {font-family: zh; margin:0; padding:0; box-sizing:border-box;}
"""
FONT_ARCH = pymupdf.Archive(r'C:\Windows\Fonts')


def css_for(pt, extra=''):
    return FONT_CSS + f"\nbody {{font-size:{pt}pt; color:#16202e; line-height:1.45;}}\n{extra}"


def fit_html(page, rect, html, pt_hi=12.6, pt_lo=6.0, extra=''):
    """把 html 装进 rect，装不下就逐档缩小字号。返回实际字号（负数表示仍溢出）。"""
    pt = pt_hi
    while pt >= pt_lo:
        spare, scale = page.insert_htmlbox(rect, html, css=css_for(pt, extra), archive=FONT_ARCH)
        if scale > 0:
            return pt
        pt -= 0.5
    return -pt


import re


def _page_words(page, clip=None):
    """取出页面词表，并把所有词去空白后拼成一个长串，供"忽略排版"的引文匹配。"""
    ws = page.get_text('words', clip=clip) or []
    toks, spans = [], []
    for w in ws:
        t = re.sub(r'\s+', '', w[4])
        if t:
            toks.append(t)
            spans.append(w)
    return ''.join(toks), toks, spans


def _rects_for(idx, ln, toks, spans):
    """把长串上的 [idx, idx+ln) 区间映射回页面矩形，按 (block, line) 分行合并。"""
    pos, sel = 0, []
    for t, w in zip(toks, spans):
        a, b = pos, pos + len(t)
        if b > idx and a < idx + ln:
            sel.append(w)
        pos = b
    if not sel:
        return []
    rows = {}
    for w in sel:
        rows.setdefault((w[5], w[6]), []).append(w)
    return [pymupdf.Rect(min(x[0] for x in ws), min(x[1] for x in ws),
                         max(x[2] for x in ws), max(x[3] for x in ws))
            for _, ws in sorted(rows.items())]


def merge_rects(rects, gap=6.0, ytol=5.0):
    """把同一视觉行里相邻的碎矩形并成一个。

    `page.search_for` 遇到特殊字形（× − ⁻ 上下标、混合字体）会把**一个词切成好几个小矩形**，
    例如「1.9170×10−3」实测返回 6 个 rect。若只取 rects[0]，高亮就只盖住开头 5pt 的一小条。

    做法：先把 rect 按**垂直中心**聚成「行」（中心差 ≤ ytol；用 y0/y1 直接比会被上下标
    撑开的 4pt 高差拆散），行内再按 x 排序合并——不能按 (y,x) 全局排序后顺序合并，
    那样 y 略高的碎块会被排到前面，合并时算出跨界大框。
    """
    if len(rects) <= 1:
        return list(rects)
    cyt = lambda r: (r.y0 + r.y1) / 2
    lines = []  # [行的中心 y, [行内 rects]]
    for r in sorted(rects, key=lambda r: (r.y0, r.x0)):
        for ln in lines:
            if abs(cyt(r) - ln[0]) <= ytol:
                ln[1].append(r)
                break
        else:
            lines.append([cyt(r), [r]])
    out = []
    for _, items in lines:
        items.sort(key=lambda r: r.x0)
        cur = pymupdf.Rect(items[0])
        for r in items[1:]:
            if r.x0 - cur.x1 <= gap:
                cur.x1 = max(cur.x1, r.x1)
                cur.y0 = min(cur.y0, r.y0)
                cur.y1 = max(cur.y1, r.y1)
            else:
                out.append(cur)
                cur = pymupdf.Rect(r)
        out.append(cur)
    return out


def smart_search(page, q, clip=None, minlen=4, budget=200):
    """在页面上找引文，返回 (rects, 实际用到的引文长度, 实际用到的片段)。

    三级回退：
      1) 原样匹配（page.search_for，最精确）；
      2) 忽略空白的词序列匹配——pdf2zh 会给中文字间插入空格（形如
         「辨识出的 参数 λ1」「标准 神经网络 模型」），逐字匹配必然失手；
      3) 按"窗口从长到短、位置从左到右"截短引文（跨行断点常把长引文切开）。

    返回的 rects 已按「同一视觉行相邻者合并」处理（见 merge_rects）。
    """
    r = page.search_for(q.strip(), clip=clip)
    if r:
        return merge_rects(r), len(q), q
    norm, toks, spans = _page_words(page, clip)
    nq = re.sub(r'\s+', '', q)
    if len(nq) < 2 or not toks:
        return [], 0, ''
    tried = [0]

    def find(s):
        tried[0] += 1
        i = norm.find(s)
        return (s, _rects_for(i, len(s), toks, spans)) if i >= 0 else None

    got = find(nq)
    if got:
        return got[1], len(q), q
    for ln in range(len(nq) - 1, minlen - 1, -1):
        for st in range(0, len(nq) - ln + 1):
            if tried[0] > budget:
                return [], 0, ''
            got = find(nq[st:st + ln])
            if got:
                return got[1], ln, got[0]
    return [], 0, ''


# ---------------------------------------------------------------- 右栏
def col_html(items, pageno, legend=False):
    out = [f'<div style="font-size:9pt;font-weight:bold;color:#2b3a55;'
           f'border-bottom:1.2pt solid #7f9bd6;padding-bottom:3pt;margin-bottom:6pt;">'
           f'第 {pageno} 页 · 重点批注</div>']
    if legend:
        chips = ''.join(f'<span style="color:{v["hex"]}">●</span> {v["label"]}&nbsp;&nbsp;'
                        for v in KINDS.values())
        out.append(f'<div style="font-size:7.2pt;color:#5a6b85;background:#eef2fa;'
                   f'padding:3pt 4pt;margin-bottom:6pt;">{chips}</div>')
    for it in items:
        k = KINDS.get(it.get('k', 'key'), KINDS['key'])
        d = it.get('d', '')
        tip = f'<div style="color:#41506b;margin-top:1pt;">{d}</div>' if d else ''
        out.append(f'<div style="margin-bottom:6.5pt;padding-left:2pt;">'
                   f'<span style="color:{k["hex"]}">●</span> '
                   f'<span style="font-weight:bold;color:#122036;">{H.escape(it.get("t",""))}</span>'
                   f'{tip}</div>')
    return f'<div>{"".join(out)}</div>'


# ---------------------------------------------------------------- 大白话页
DIGEST_CSS = """
h1 {font-size:15pt;font-weight:bold;color:#12253f;}
h2 {font-size:11.5pt;font-weight:bold;color:#1d5c8a;margin-top:8pt;}
p  {margin-top:3.5pt;text-align:justify;}
.lead {background:#eaf3fb;border-left:3pt solid #2f7fb8;padding:6pt 8pt;margin-top:8pt;}
.box  {background:#eefaf3;border-left:3pt solid #2fa36b;padding:6pt 8pt;margin-top:7pt;}
.f    {background:#f2f6ff;border:0.6pt solid #c3d2ea;padding:5pt 7pt;margin-top:6pt;}
.rel  {background:#eefaf3;border-left:3pt solid #2fa36b;padding:6pt 8pt;margin-top:7pt;}
.crit {background:#fff5ea;border-left:3pt solid #d9822b;padding:6pt 8pt;margin-top:7pt;}
"""


def digest_html(d):
    out = [f'<div style="font-size:8.5pt;color:#6b7b95;letter-spacing:0.5pt;">'
           f'详解 · {H.escape(d.get("sub", ""))}</div>',
           f'<h1 style="margin-top:4pt;">{H.escape(d["title"])}</h1>',
           '<div style="height:1.5pt;background:#2f7fb8;margin:6pt 0 2pt 0;"></div>']
    for b in d['blocks']:
        cls = b.get('cls', '')
        h = f'<h2>{H.escape(b["h"])}</h2>' if b.get('h') else ''
        body = f'<p>{b["p"]}</p>'
        out.append(f'<div class="{cls}">{h}{body}</div>' if cls else f'{h}{body}')
    return f'<div>{"".join(out)}</div>'


# ---------------------------------------------------------------- 主流程
def build(spec_path):
    spec = json.load(open(spec_path, encoding='utf-8'))
    util.need_file(spec.get('src'), '源 PDF')
    util.check_in_out(spec['src'], spec['out'])
    doc = pymupdf.open(spec['src'])
    col_w = float(spec.get('col_w', 200))
    W0, H0 = doc[0].rect.width, doc[0].rect.height
    W = W0 + col_w
    n_src = doc.page_count
    only = set(int(x) for x in spec['only_pages']) if spec.get('only_pages') else set()
    # asis_pages：原宽原样保留、不加宽不打批注（如暂未处理的附录）
    asis = set(int(x) for x in spec.get('asis_pages', []))
    keep_any = only | asis
    # ---- 入口校验：这两类都是「静默残品」的来源，必须在动手前拦住
    for what, s in (('only_pages', only), ('asis_pages', asis)):
        badp = sorted(p for p in s if not 1 <= p <= n_src)
        if badp:
            util.die(f'{what} 里有超出源文件范围（1-{n_src}）的页码：{badp}')
    orphan = util.orphan_digests(spec)
    if orphan:
        util.die(f'digests.after={orphan} 不在 only_pages/asis_pages 里 —— '
                 f'这些详解页会被整页丢弃，而且会让 subset_fonts 失效、成品膨胀约 10 倍。'
                 f'请把对应源页加进 only_pages/asis_pages，或改 after。')
    # raster_pages：把这些源页（矢量指令极重的整页图）栅格化成图片，
    # 再叠一层不可见文字（保住检索/复制）。PDF.js 的解析算子数可降一个数量级。
    raster_set = set(int(x) for x in spec.get('raster_pages', []))
    raster_dpi = int(spec.get('raster_dpi', 300))
    raster_fmt = spec.get('raster_fmt', 'png')
    raster_q = int(spec.get('raster_q', 92))

    page_spec = {int(p['src']): p for p in spec.get('pages', [])}
    digest_after = {}
    for d in spec.get('digests', []):
        digest_after.setdefault(int(d['after']), []).append(d)

    report = []
    build_bad, crop_fail, build_soft = [], [], []
    # ---- 1) 逐页加宽 + 打批注 + 写右栏
    for i in range(doc.page_count):
        pno = i + 1
        page = doc[i]
        if keep_any and pno not in keep_any:
            continue
        if pno in asis:
            continue           # 不在本次范围的原页保持原宽原样（如暂不加批注的附录）
        if pno in raster_set:
            r0 = pymupdf.Rect(0, 0, W0, H0)
            pm = page.get_pixmap(clip=r0, dpi=raster_dpi)
            # 收集每个 span 的原文、基线原点、字号、原字体名：隐形文字层用
            # 「原字体 + 原基线」写回，抽取结果才与原页一致（检索/复制不受影响）
            spans = []
            for b in page.get_text('rawdict', clip=r0).get('blocks', []):
                for ln in b.get('lines', []):
                    for sp in ln['spans']:
                        tx = ''.join(c['c'] for c in sp['chars'])
                        if tx.strip():
                            spans.append((sp['origin'], tx, sp['size'], sp['font']))
            fonts = {}
            for f in page.get_fonts(full=True):
                try:
                    got = doc.extract_font(f[0])
                    if len(got) > 3 and got[3]:
                        fonts[f[4]] = pymupdf.Font(fontbuffer=got[3])
                except Exception as e:
                    build_soft.append(f'p{pno} 抽取字体 {f[4]} 失败：{e}（改用微软雅黑回退）')
            fallback = pymupdf.Font(fontfile=r'C:\Windows\Fonts\msyh.ttc')
            try:
                img = pm.tobytes(raster_fmt, jpg_quality=raster_q)
            except Exception as e:
                build_soft.append(f'p{pno} 位图编码 {raster_fmt} 失败：{e}（改用 png）')
                img = pm.tobytes('png')
            page = doc.new_page(pno=i, width=W, height=H0)
            page.insert_image(r0, stream=img)
            tw = pymupdf.TextWriter(r0)
            kept = 0
            for org, tx, sz, fname in spans:
                tx = ''.join(ch if ord(ch) >= 32 else ' ' for ch in tx)
                fnt = fonts.get(fname, fallback)
                try:
                    ok = all(ch == ' ' or fnt.has_glyph(ord(ch)) for ch in tx)
                except Exception as e:
                    build_soft.append(f'p{pno} 字形检查失败：{e}（该段按缺字处理）')
                    ok = False
                if not ok:
                    tx = ''.join(ch if (ch == ' ' or fnt.has_glyph(ord(ch))) else ' '
                                 for ch in tx)
                if not tx.strip():
                    continue
                try:
                    tw.append(pymupdf.Point(org[0], org[1]), tx, font=fnt, fontsize=sz)
                    kept += 1
                except Exception as e:
                    build_soft.append(f'p{pno} 隐形文字段落写入失败：{e}')
            tw.write_text(page, render_mode=3)
            doc.delete_page(i + 1)
            page = doc[i]      # 旧页已删除，必须重新取页对象（否则 page.doc 为 None）
            if kept < len(spans):
                # 隐形文字层缺段落 = 这页搜不到/复制不全，属于确定性缺陷
                build_bad.append(f'p{pno} 栅格化后隐形文字只写回 {kept}/{len(spans)} 段'
                                 f'（该页搜索/复制会缺字）')
            report.append(dict(page=pno, raster_dpi=raster_dpi,
                               spans=len(spans), kept=kept))
        else:
            # 以原 CropBox 为基准向右扩展：保留其原点偏移，否则整页内容会被平移
            # （PyMuPDF 的绘制/搜索坐标都以 CropBox 左上角为原点，与本页 rect 一致）
            cb = page.cropbox
            newbox = pymupdf.Rect(cb.x0, cb.y0, cb.x0 + W, cb.y1)
            page.set_mediabox(newbox)
            # 新版 MuPDF/PyMuPDF（1.25+）在 set_mediabox 之后已经把 CropBox 一起放宽，
            # 再显式 set_cropbox 反而抛 "CropBox not in MediaBox"。所以这里不再把异常
            # 当失败，而是以 page.rect（= MediaBox∩CropBox）的实际宽度判断右栏是否可见。
            try:
                page.set_cropbox(newbox)
            except Exception:
                pass
            if page.rect.width < W - 0.5 or page.rect.height < H0 - 0.5:
                crop_fail.append(f'p{pno} 加宽后可见区域只有 {page.rect.width:.1f}×'
                                 f'{page.rect.height:.1f}，不足 {W:.1f}×{H0:.1f}'
                                 f'（右栏会被裁掉）')
        ps = page_spec.get(pno, {})
        col = pymupdf.Rect(W0, 0, W, H0)
        page.draw_rect(col, color=None, fill=COL_BG)
        page.draw_line(pymupdf.Point(W0, 0), pymupdf.Point(W0, H0), color=SEP, width=0.9)

        hits, miss, weak = 0, [], []
        for mk in ps.get('marks', []):
            k = KINDS.get(mk.get('k', 'key'), KINDS['key'])
            rects, used, frag = smart_search(page, mk['q'], clip=pymupdf.Rect(0, 0, W0, H0))
            if not rects:
                miss.append(mk['q'])
                continue
            if used < len(mk['q']):
                weak.append(f"{mk['q']}→『{frag}』({used}/{len(mk['q'])})")
            mxn = int(mk.get('max', 1))
            if mxn <= 0:
                # max=0 时循环 0 次，report 里表现为 annots:0/missed:[]/weak:[]，
                # 与「本页本来就该没有批注」无法区分 → 显式记一笔
                weak.append(f"{mk['q']}→max={mxn} 非法，一个批注都没画")
                continue
            for r in rects[:mxn]:
                a = (page.add_underline_annot(r) if k['shape'] == 'underline'
                     else page.add_highlight_annot(r))
                a.set_colors(stroke=k['color'])
                if k['shape'] == 'highlight':
                    a.set_opacity(k['op'])
                a.set_info(title=f"大白话·{k['label']}", content=mk.get('n', mk.get('t', '')))
                a.update()
                hits += 1
        pt = None
        if ps.get('col') or ps.get('legend'):
            pt = fit_html(page, pymupdf.Rect(W0 + 11, 26, W - 9, H0 - 20),
                          col_html(ps.get('col', []), pno, ps.get('legend', False)), 8.6, 6.0)
            if pt is None or pt < 0:
                # fit_html 返回负值 = 降到 6.0pt 仍装不下，insert_htmlbox 已经裁掉了内容。
                # 旧实现只把它记进 report，不改退出码，verify/check_spec 也都不看 → 静默丢内容。
                build_bad.append(f'p{pno} 右栏装不下（降到 6.0pt 仍溢出），文字被裁')
        report.append(dict(page=pno, annots=hits, missed=miss, weak=weak, col_pt=pt))

    # ---- 2) 插入大白话详解页（从后往前插，避免位移）
    for pno in sorted(digest_after, reverse=True):
        for d in reversed(digest_after[pno]):
            dp = doc.new_page(pno=pno, width=W, height=H0)
            dp.draw_rect(pymupdf.Rect(0, 0, W, H0), color=None, fill=PAGE_BG)
            dp.draw_rect(pymupdf.Rect(0, 0, W, 5), color=None, fill=(0.18, 0.50, 0.72))
            sub = fit_html(dp, pymupdf.Rect(34, 30, W - 34, H0 - 30),
                           digest_html(d), 12.6, 8.5, DIGEST_CSS)
            if sub is None or sub < 0:
                build_bad.append(f'详解页（after p{pno}）正文装不下（降到 8.5pt 仍溢出）')
            report.append(dict(page=f'{pno}→详解', title=d['title'], body_pt=sub))

    # ---- 3) 只保留需要的页（only + asis 指定的原页 + 紧跟其后的详解页）
    n_before = doc.page_count
    if keep_any:
        pages = _pick_pages(doc, keep_any, digest_after, n_src)
        if not pages:
            util.die('保留页集合为空（only_pages/asis_pages 没匹配到任何页），拒绝产出 0 页 PDF')
        doc.select(pages)

    doc.subset_fonts()          # 关键：否则整个 msyh.ttc(19MB) 被完整嵌入
    # 注意：PyMuPDF 1.28 起 MuPDF 不再支持线性化（linear=True 会报
    # "Linearisation is no longer supported"），所以这里只做 garbage+deflate。
    util.atomic_save(doc, spec['out'], garbage=4, deflate=True)
    bad = list(crop_fail) + list(build_bad)
    print(f"输出: {spec['out']}  ({os.path.getsize(spec['out'])/1048576:.2f} MB, "
          f"{doc.page_count} 页；插入详解页后 {n_before} 页)")
    for r in report:
        print('  ', r)
    if bad:
        print('--- 需处理（build 未通过）：')
        for b in bad:
            print('   ', b)
    if build_soft:
        print('--- 提示（已自动降级，不影响交付）：')
        for b in build_soft:
            print('   ', b)
    # 把自报结果落到成品旁边：verify 用它核对「装不下」这类只有渲染时才暴露的问题
    try:
        with open(str(spec['out']) + '.report.json', 'w', encoding='utf-8') as f:
            json.dump(dict(spec=os.path.basename(str(spec_path)), out=spec['out'],
                           page_count=doc.page_count, page_count_before_select=n_before,
                           report=report, bad=bad, soft=build_soft), f,
                      ensure_ascii=False, indent=1)
    except OSError as e:
        print(f'（report JSON 写入失败：{e}）')
    return 3 if bad else 0


def _pick_pages(doc, only, digest_after, n_src):
    """算出要保留的页索引：only 指定的原页 + 插在这些页之后的详解页。

    原页 p（1-based）在插入详解页后的文档中的索引 = (p-1) + 它前面插入的详解页数。
    只遍历真实源页 1..n_src：旧实现在插页后的 doc 上遍历到 n，会为根本不存在的
    「源页」造出 pos_of 键，越界页码（如 12 页源写 only_pages:[13]）会命中某个详解页
    的位置并被静默保留。
    """
    n = doc.page_count
    pos_of, inserted_before = {}, 0
    for p in range(1, n_src + 1):
        pos_of[p] = p - 1 + inserted_before
        inserted_before += len(digest_after.get(p, []))
    keep = []
    for p in sorted(only):
        pos = pos_of.get(p)
        if pos is None or pos >= n:
            continue
        keep.append(pos)
        for j in range(len(digest_after.get(p, []))):
            if pos + 1 + j < n:
                keep.append(pos + 1 + j)
    return sorted(set(keep))


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print('用法：python build.py <spec.json>', file=sys.stderr)
        sys.exit(2)
    util.need_file(sys.argv[1], 'spec')
    sys.exit(build(sys.argv[1]) or 0)
