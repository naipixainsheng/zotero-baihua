# -*- coding: utf-8 -*-
"""zotero-baihua 共享小工具：控制台编码 / 页码解析 / 原子写 / 「保留页」语义 / 批注计数。

全仓统一的退出码约定（SKILL.md §2 有同样的表）：
  0 = 全部正常
  1 = 跑完了但有需要人工处理的项（如锚点没挂上、补丁没命中）
  2 = 用法或输入错误（参数错、文件不存在、页范围非法）
  3 = 写了产物但存在确定性缺陷（如右栏装不下）
"""
import os
import re
import sys


# ------------------------------------------------------------------ 基础
def fix_console():
    """控制台强制 UTF-8。

    缺了这一步，中文/符号在 GBK 控制台不是「乱码」而是**直接崩**：
    deepnote.py 打印 '⚠' 时实测 UnicodeEncodeError: 'gbk' codec can't encode character '\u26a0'。
    """
    for st in (sys.stdout, sys.stderr):
        try:
            st.reconfigure(encoding='utf-8')
        except Exception:
            pass


def die(msg, code=2):
    """带中文提示的退出。默认 2 = 用法/输入错误。"""
    print(f'错误：{msg}', file=sys.stderr)
    sys.exit(code)


def warn(msg):
    print(f'警告：{msg}', file=sys.stderr)


def need_file(path, what='输入文件'):
    if not path or not os.path.exists(str(path)):
        die(f'{what}不存在：{path}')
    return str(path)


def check_in_out(src, out):
    """防止把输入就地覆盖（spec 写错时 build 会毁掉源译文）。"""
    if os.path.abspath(str(src)) == os.path.abspath(str(out)):
        die(f'输入与输出不能是同一个文件：{src}')


# ------------------------------------------------------------------ 页码
def parse_pages(s, n=None):
    """'1-3,5' -> [1,2,3,5]。范围写反、写法非法、超出 1..n 一律报错退出。

    n 为源文件页数；传了才做越界校验。
    """
    if s is None or str(s).strip() == '':
        return []
    out = []
    for part in str(s).replace('，', ',').replace('、', ',').split(','):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r'(\d+)\s*[-~]\s*(\d+)', part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                die(f'页范围写反了：{part}（应为 小-大）')
            out += list(range(a, b + 1))
        elif part.isdigit():
            out.append(int(part))
        else:
            die(f'看不懂的页码写法：{part!r}（示例：1-3,5）')
    if not out:
        die(f'页码解析结果为空：{s!r}')
    if n is not None:
        bad = sorted({p for p in out if not 1 <= p <= n})
        if bad:
            die(f'页码超出源文件范围（1-{n}）：{bad}')
    return sorted(set(out))


# ------------------------------------------------------------------ 原子写
def atomic_save(doc, out, **kw):
    """先写 <out>.tmp 再 os.replace，中断不会留下半成品 PDF。

    注意用 except BaseException：KeyboardInterrupt / SystemExit / 硬崩都要清临时文件
    （旧实现只捕 Exception，实测在 work\\ 里留下过 2.5 MB 的 tmpzim8lhcx.pdf）。
    """
    tmp = str(out) + '.tmp'
    done = False
    try:
        doc.save(tmp, **kw)
        os.replace(tmp, out)
        done = True
    except Exception as e:
        # 写不出来时给中文提示，不要甩一坨 FzErrorSystem traceback；
        # 此时 out 一定没被动过（新文件根本没建，旧文件还没被 replace）。
        die(f'写不出 {out}：{e}\n（写临时文件 + 原子替换，原文件未被改动）')
    finally:
        if not done and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


# ------------------------------------------------------------------ 保留页语义
def keep_pages(spec, n_src):
    """哪些源页会出现在成品里 —— build / verify / check_spec 必须用同一判据。

    返回 (keep, only, asis)。`only_pages` 与 `asis_pages` 都为空 = 全页
    （与 build.py 的 `keep_any` 语义一致）。
    """
    only = {int(x) for x in (spec.get('only_pages') or [])}
    asis = {int(x) for x in (spec.get('asis_pages') or [])}
    keep = only | asis
    if not keep:
        keep = set(range(1, n_src + 1))
    return keep, only, asis


def digest_map(spec):
    """{after: [digest, ...]}，按 spec 里的顺序。"""
    out = {}
    for d in spec.get('digests', []):
        out.setdefault(int(d['after']), []).append(d)
    return out


def page_order(spec, n_src):
    """成品页序 [(kind, payload), ...]，与 build.py「插页 + select」的结果严格一致。

    build 的语义：digests[].after=k 表示详解页插在源第 k 页之后（k 必须在保留页集合内，
    否则会被 select 丢掉 —— build 已改为入口直接报错）。
    """
    keep, only, asis = keep_pages(spec, n_src)
    after = digest_map(spec)
    order = []
    for p in range(1, n_src + 1):
        if p not in keep:
            continue
        order.append(('src', p))
        for d in after.get(p, []):
            order.append(('digest', d))
    return order, keep, only, asis


def orphan_digests(spec):
    """digests.after 落在保留页之外的那些源页号（会静默丢详解页的那类错误）。"""
    keys = set(digest_map(spec))
    if not keys:
        return []
    only = {int(x) for x in (spec.get('only_pages') or [])}
    asis = {int(x) for x in (spec.get('asis_pages') or [])}
    if not (only | asis):
        return []          # 全页保留，不会丢
    return sorted(keys - (only | asis))


# ------------------------------------------------------------------ 批注计数
def count_annots(doc, page):
    """数本页批注对象，但**不实例化** annot 对象。

    SKILL.md §9 的禁令：成品 PDF 上遍历 `page.annots()` 在 PyMuPDF 1.28 触发过
    进程级段错误（0xC0000005，无输出，try/except 也拦不住）。
    这里直接读页对象的 /Annots 数组，只做字符串计数。
    """
    try:
        t, v = doc.xref_get_key(page.xref, 'Annots')
    except Exception:
        return 0
    if t != 'array' or not v:
        return 0
    return len(re.findall(r'\d+\s+\d+\s+R', v))
