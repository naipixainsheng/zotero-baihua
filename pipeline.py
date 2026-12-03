# -*- coding: utf-8 -*-
"""大白话详解版流水线 —— 一个入口跑完全程。

子命令：
  lib                       列出 Zotero 文库里的顶层文献 + 它们的 PDF 附件（含已有的中文 mono）
  scout  <pdf> [--paths]    勘察一本 PDF：每页字数、内容流大小、矢量路径数、重页标记
  text   <pdf> <pages> <dir>把指定页导出成 pNN.txt（供写批注时核对锚点）
  new    <src.pdf> <out.pdf> <pages>  生成规格骨架 spec_*.json（每页空的 marks/col）
  build  <spec.json>        生成成品（调 build.py）
  verify [spec.json]        验收（页数/页宽/批注数/正文逐像素/详解页溢出）
  attach <父条目key> <成品.pdf> <标题> [已有附件key]  上传/替换 Zotero 附件
  translate <job.json>      调 pdf2zh 用你自己的网关翻译（run_translate.py，job 里可写 mode=fast|deep）
  qa     <mono.pdf> [--en <原文.pdf>] [--json qa.json] [--pages 1-22]
                            翻译质检：控制符 / 占位符 / 英文残留 / 缺数字 / 末页截断（qa_translate.py）
  deep   <mono.pdf> [--en <原文.pdf>] [--out deep_x.md] [--glossary g.csv]
                            深度精读辅材：结构地图 / 公式清单 / 表格数据 / 图表清单 / 术语表 / 候选锚点（deepnote.py）
  fixtext <in.pdf> <out.pdf> 修 pdf2zh 写坏 ToUnicode 留下的 U+0001/U+0003 控制符空格（fix_text_layer.py）
  revise <原文en.pdf> <待改的中文.pdf> <out.pdf> [--to deep|fast] [--pages 1-3] [--dry-run]
                             修订档：把英文段与中文段配对后交给模型改，写回 PDF 原位置（revise_pdf.py）

两个档位：fast（省钱快速，旧行为）/ deep（深度版：更强模型 + 更准提示词 + 质检返工）。
约定见 SKILL.md（zotero-baihua）。
"""
import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.request

import pymupdf

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import util

util.fix_console()

WORK = pathlib.Path(__file__).resolve().parent
ZOT = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 绕过系统代理
LOCAL = 'http://127.0.0.1:23119/api/users/0'
# pdf2zh_next 只装在翻译服务端的独立解释器里（本机 Python 没有）。
# 用环境变量 PDF2ZH_PYTHON 直接指向该解释器，或设 PDF2ZH_HOME 指向服务端根目录（取其 env\python.exe）。
_ENV_PY = os.environ.get('PDF2ZH_PYTHON')
_HOME = os.environ.get('PDF2ZH_HOME')
PY_ENV = pathlib.Path(_ENV_PY) if _ENV_PY else pathlib.Path(
    _HOME or '.') / 'env' / 'python.exe'


def get_json(url, with_headers=False):
    """读 Zotero 本地 API。Zotero 没开时给中文提示，不要抛原始 traceback。"""
    try:
        with ZOT.open(url, timeout=30) as r:
            data = json.loads(r.read().decode('utf-8'))
            return (data, r.headers) if with_headers else data
    except OSError as e:
        util.die(f'连不上 Zotero 本地 API（{LOCAL}）：{e}\n'
                 f'请确认 Zotero 已启动，并在「设置 → 高级」里勾选本地 API。')


def get_all(path_q, page_size=100, cap=5000):
    """分页取满。Zotero 默认每页 100 条，旧实现不翻页 → 条目多时静默截断。"""
    out, start, total = [], 0, None
    while start < cap:
        sep = '&' if '?' in path_q else '?'
        data, hdr = get_json(f'{LOCAL}{path_q}{sep}limit={page_size}&start={start}&format=json',
                             with_headers=True)
        out += data
        total = int(hdr.get('Total-Results', len(out)) or 0)
        start += page_size
        if not data or start >= total:
            break
    if total is not None and len(out) < total:
        util.warn(f'{path_q} 只取到 {len(out)}/{total} 条，结果可能不完整')
    return out


def parse_pages(s, n=None):
    return util.parse_pages(s, n)


# ------------------------------------------------------------------ lib
def cmd_lib(_):
    tops = get_all('/items/top')
    atts = get_all('/items?itemType=attachment')
    by_parent = {}
    for a in atts:
        d = a['data']
        by_parent.setdefault(d.get('parentItem'), []).append(d)
    for t in tops:
        d = t['data']
        print(f"\n[{d['key']}] {d.get('title', '')[:80]}")
        for a in by_parent.get(d['key'], []):
            fn = a.get('filename', '')
            kind = ''
            if 'mono' in fn:
                kind = '  ← 中文 mono'
            if 'dual' in fn:
                kind = '  ← 双语对照'
            print(f"    {a['key']}  {fn[:70]}{kind}")


# ------------------------------------------------------------------ scout
def cmd_scout(a):
    doc = pymupdf.open(a.pdf)
    print(f"{pathlib.Path(a.pdf).name}  {doc.page_count} 页  {pathlib.Path(a.pdf).stat().st_size/1048576:.2f} MB")
    heavy = []
    for i, page in enumerate(doc):
        txt = page.get_text()
        cjk = len(re.findall(r'[\u4e00-\u9fff]', txt))
        lat = len(re.findall(r'[A-Za-z]', txt))
        cs = sum(len(doc.xref_stream_raw(x) or b'') for x in (page.get_contents() or []))
        paths = ''
        if a.paths:
            n = len(page.get_drawings())
            paths = f" {n:6d}路径"
            if n > 5000:
                heavy.append(i + 1)
        elif cs > 200 * 1024:
            heavy.append(i + 1)
        print(f"  p{i+1:>3}  {page.rect.width:6.1f}x{page.rect.height:6.1f}  "
              f"汉字{cjk:5d} 拉丁{lat:5d}  内容流{cs/1024:9.1f} KB{paths}")
    if heavy:
        print(f"⚠ 重页（拖慢 Zotero 阅读器）：{heavy}")
    print(f"提示：重页可用 spec 的 raster_pages 栅格化，但会改变画面精度（用户可能不接受）。")


# ------------------------------------------------------------------ text
def cmd_text(a):
    import dump_text
    return dump_text.main(a.pdf, a.dir, a.pages)


# ------------------------------------------------------------------ new
def cmd_new(a):
    util.need_file(a.src, '源 PDF')
    src = pymupdf.open(a.src)
    W0, H0 = src[0].rect.width, src[0].rect.height
    pages = util.parse_pages(a.pages, src.page_count)
    if not pages:
        util.die('页码解析结果为空，无法生成骨架')
    sizes = {(round(p.rect.width, 1), round(p.rect.height, 1)) for p in src}
    if len(sizes) > 1:
        util.warn(f'源 PDF 各页尺寸不一致 {sorted(sizes)}；骨架按第一页 {W0:.2f}x{H0:.2f} 生成，'
                  f'build/verify 也按这个尺寸校验')
    spec = {
        "src": str(pathlib.Path(a.src).resolve()),
        "out": str(pathlib.Path(a.out).resolve()),
        "col_w": 200,
        "only_pages": pages,
        "pages": [{"src": p, "legend": p == pages[0], "marks": [], "col": []} for p in pages],
        "digests": [],
    }
    path = a.spec or str(WORK / f"spec_{pathlib.Path(a.out).stem}.json")
    pathlib.Path(path).write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding='utf-8')
    print(f"已生成骨架 {path}（{len(pages)} 页，源页 {W0:.2f}x{H0:.2f}）")
    print("下一步：用 `text` 导出各页文本，按「每页 6–10 条 marks + 3–6 条 col + 每节一张 digest」填写。")


# ------------------------------------------------------------------ build
def cmd_build(a):
    return subprocess.call([sys.executable, str(WORK / 'build.py'), a.spec])


# ------------------------------------------------------------------ verify
def cmd_verify(a):
    print('spec =', a.spec)
    util.need_file(a.spec, 'spec')
    spec = json.loads(pathlib.Path(a.spec).read_text(encoding='utf-8'))
    util.need_file(spec.get('out'), '成品 PDF')
    util.need_file(spec.get('src'), '源 PDF')
    out = pymupdf.open(spec['out'])
    src = pymupdf.open(spec['src'])
    W0, H0 = src[0].rect.width, src[0].rect.height
    # 页序必须与 build.py 一致：only_pages/asis_pages 之外的源页根本不在成品里。
    # 旧实现假定「每个源页都在输出里」，于是任何子集成品都会 IndexError。
    order, keep, only, asis = util.page_order(spec, src.page_count)
    src_idx = {p: i for i, (k, p) in enumerate(order) if k == 'src'}
    digest_idx = [i for i, (k, _) in enumerate(order) if k == 'digest']
    raster = set(int(x) for x in spec.get('raster_pages', []))
    bad, notes = [], []
    print(f"输出 {out.page_count} 页 | 源 {src.page_count} 页 | 保留源页 {len(src_idx)} | "
          f"详解 {len(digest_idx)} 张 | {pathlib.Path(spec['out']).stat().st_size/1048576:.2f} MB")
    if len(order) != out.page_count:
        bad.append(f'页数不符：按 spec 应为 {len(order)} 页，成品是 {out.page_count} 页')

    def norm(t):
        return ''.join(ch if ord(ch) >= 32 else ' ' for ch in t)

    total = 0
    for p in range(1, src.page_count + 1):
        idx = src_idx.get(p)
        if idx is None:
            continue          # 本页按 spec 就不该出现在成品里
        if idx >= out.page_count:
            bad.append(f'p{p} 索引越界（成品只有 {out.page_count} 页）')
            continue
        pg = out[idx]
        # asis_pages 的页按设计是原宽原样保留，只有加宽页才该是 W0+col_w
        want_w = W0 if p in asis else W0 + spec['col_w']
        if abs(pg.rect.width - want_w) > 0.6 or abs(pg.rect.height - H0) > 0.6:
            bad.append(f"p{p} 页宽异常 {pg.rect.width:.2f}x{pg.rect.height:.2f}"
                       f"（期望 {want_w:.2f}x{H0:.2f}）")
        total += util.count_annots(out, pg)     # 不实例化 annot 对象，见 SKILL §9
        clip = pymupdf.Rect(0, 0, W0, H0)
        # annots=False：这一项要查的是「正文有没有被挪动」，高亮批注本来就该改像素，
        # 带上 annots 后差异只剩覆盖面积，页均 9 条批注就能顶到 1.2% 阈值而全是假阳性。
        x = pg.get_pixmap(clip=clip, dpi=80, annots=False)
        y = src[p - 1].get_pixmap(clip=clip, dpi=80)
        if (x.width, x.height) != (y.width, y.height):
            bad.append(f"p{p} 渲染尺寸不一致")
            continue
        d_pct = 100.0 * sum(1 for u, v in zip(x.samples, y.samples) if abs(u - v) > 40) / len(x.samples)
        if p in raster:
            (notes if d_pct <= 4.0 else bad).append(f"p{p} 已栅格化，像素差异 {d_pct:.2f}%")
        elif d_pct > 1.2:
            bad.append(f"p{p} 正文像素差异 {d_pct:.3f}%")
        t1 = norm(src[p - 1].get_text()).strip()[:40]
        if t1 and t1 not in norm(pg.get_text()):
            bad.append(f"p{p} 源文本缺失: {t1[:20]!r}")
    for k, idx in enumerate(digest_idx):
        if idx >= out.page_count:
            bad.append(f'详解{k+1} 索引越界（成品只有 {out.page_count} 页）')
            continue
        pg = out[idx]
        if abs(pg.rect.width - (W0 + spec['col_w'])) > 0.6:
            bad.append(f"详解{k+1} 页宽异常 {pg.rect.width:.2f}")
        pm = pg.get_pixmap(dpi=60)
        last = 0
        for yy in range(pm.height - 1, -1, -1):
            row = pm.samples[(yy * pm.width) * pm.n:(yy * pm.width + pm.width) * pm.n]
            if any(v < 200 for v in row):
                last = yy
                break
        if last * 72.0 / 60 > H0 - 20:
            bad.append(f"详解{k+1}(out#{idx+1}) 底部墨迹到 {last*72.0/60:.0f}pt，可能溢出")
    # build 自报的「装不下（文字被裁）」只有渲染时才暴露，成品上看不出来 → 读它旁边的 report
    rp = pathlib.Path(str(spec['out']) + '.report.json')
    if rp.exists():
        try:
            rep = json.loads(rp.read_text(encoding='utf-8'))
            for b in rep.get('bad', []):
                bad.append(f'build 自报：{b}')
            if rep.get('page_count') != out.page_count:
                bad.append(f"build 自报 {rep.get('page_count')} 页，成品 {out.page_count} 页")
        except (OSError, ValueError) as e:
            notes.append(f'build report 读取失败：{e}')
    else:
        notes.append(f'没有 {rp.name}（无法核对右栏/详解页是否被裁）')
    print(f"批注总数 {total}")
    print("说明：", notes if notes else "无")
    print("异常项：", bad if bad else "无")
    return 1 if bad else 0


# ------------------------------------------------------------------ attach
def cmd_attach(a):
    import attach_zotero
    return attach_zotero.main(a.parent, a.pdf, a.title, a.existing,
                              reset=bool(getattr(a, 'reset', False)))


def cmd_translate(a):
    # pdf2zh_next 只装在翻译服务端的 env 里，必须用它跑 run_translate.py
    if PY_ENV.exists():
        return subprocess.call([str(PY_ENV), str(WORK / 'run_translate.py'), a.job])
    util.warn(f'找不到服务端解释器 {PY_ENV}')
    util.warn('改用本机 Python；本机没装 pdf2zh_next，这一条大概率会失败。')
    util.warn('正确做法：设环境变量 PDF2ZH_PYTHON 指向服务端 env\\python.exe，再跑 run_translate.py')
    return subprocess.call([sys.executable, str(WORK / 'run_translate.py'), a.job])


def _run_tool(script, argv):
    p = WORK / script
    if not p.exists():
        print(f'缺少 {p}（此子命令由 zotero-baihua 的工具链提供）')
        return 2
    return subprocess.call([sys.executable, str(p)] + [str(x) for x in argv])


def cmd_qa(a):
    argv = [a.mono] + (['--en', a.en] if a.en else []) + \
           (['--json', a.json] if a.json else []) + (['--pages', a.pages] if a.pages else [])
    return _run_tool('qa_translate.py', argv)


def cmd_deep(a):
    argv = [a.mono] + (['--en', a.en] if a.en else []) + \
           (['--out', a.out] if a.out else []) + (['--glossary', a.glossary] if a.glossary else [])
    return _run_tool('deepnote.py', argv)


def cmd_fixtext(a):
    return _run_tool('fix_text_layer.py', [a.src, a.out])


def cmd_revise(a):
    argv = [a.en, a.zh, a.out] + \
           (['--to', a.to] if a.to else []) + (['--pages', a.pages] if a.pages else []) + \
           (['--dry-run'] if a.dry_run else []) + (['--report', a.report] if a.report else []) + \
           (['--batch', str(a.batch)] if a.batch is not None else []) + \
           (['--min-cjk', str(a.min_cjk)] if a.min_cjk is not None else []) + \
           (['--jobs', str(a.jobs)] if a.jobs is not None else []) + \
           (['--include-tables'] if a.include_tables else []) + \
           (['--max-reuse', str(a.max_reuse)] if a.max_reuse is not None else []) + \
           (['--reuse-report', a.reuse_report] if a.reuse_report else []) + \
           (['--limit', str(a.limit)] if a.limit is not None else [])
    return _run_tool('revise_pdf.py', argv)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('lib').set_defaults(f=cmd_lib)

    s = sub.add_parser('scout'); s.add_argument('pdf'); s.add_argument('--paths', action='store_true')
    s.set_defaults(f=cmd_scout)

    s = sub.add_parser('text'); s.add_argument('pdf'); s.add_argument('pages'); s.add_argument('dir')
    s.set_defaults(f=cmd_text)

    s = sub.add_parser('new'); s.add_argument('src'); s.add_argument('out')
    s.add_argument('pages'); s.add_argument('--spec')
    s.set_defaults(f=cmd_new)

    s = sub.add_parser('build'); s.add_argument('spec'); s.set_defaults(f=cmd_build)
    s = sub.add_parser('verify'); s.add_argument('spec')
    s.set_defaults(f=cmd_verify)

    s = sub.add_parser('attach'); s.add_argument('parent'); s.add_argument('pdf')
    s.add_argument('title'); s.add_argument('existing', nargs='?')
    s.add_argument('--reset', action='store_true')
    s.set_defaults(f=cmd_attach)

    s = sub.add_parser('translate'); s.add_argument('job'); s.set_defaults(f=cmd_translate)

    s = sub.add_parser('qa'); s.add_argument('mono')
    s.add_argument('--en'); s.add_argument('--json'); s.add_argument('--pages')
    s.set_defaults(f=cmd_qa)

    s = sub.add_parser('deep'); s.add_argument('mono')
    s.add_argument('--en'); s.add_argument('--out'); s.add_argument('--glossary')
    s.set_defaults(f=cmd_deep)

    s = sub.add_parser('fixtext'); s.add_argument('src'); s.add_argument('out')
    s.set_defaults(f=cmd_fixtext)

    s = sub.add_parser('revise'); s.add_argument('en'); s.add_argument('zh'); s.add_argument('out')
    s.add_argument('--to', choices=['deep', 'fast']); s.add_argument('--pages')
    s.add_argument('--dry-run', action='store_true'); s.add_argument('--report')
    s.add_argument('--batch', type=int); s.add_argument('--min-cjk', dest='min_cjk', type=int)
    s.add_argument('--jobs', type=int); s.add_argument('--include-tables', action='store_true')
    s.add_argument('--max-reuse', dest='max_reuse', type=int)
    s.add_argument('--reuse-report', dest='reuse_report')
    s.add_argument('--limit', type=int)
    s.set_defaults(f=cmd_revise)

    a = ap.parse_args()
    sys.exit(a.f(a) or 0)


if __name__ == '__main__':
    main()
