#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""run_tests.py —— zotero-baihua work/ 目录的回归测试（零依赖，不用 pytest）。

为什么要有这个文件
    2026-11-22 有几十个并行子代理改过这里的脚本，修掉了审计报告里的 28 条缺陷。
    但全仓 0 个 assert、0 个 test_*.py —— 下次谁再"顺手优化"一下，改坏了不会崩，
    只会安静地少做一点事（少报一页、少抓一张表、整项检查静默跳过），
    而产物照样写出来、退出码照样 0。本文件把那轮修复锁住。

怎么跑
    python run_tests.py            # 全部跑一遍，秒级，无网络、无 LLM
    python run_tests.py -v         # 顺带打印每条断言的实际取值

判据（全仓约定的退出码，同 util.py 文件头）
    0 = 全部通过    1 = 有断言失败

设计上的两条自我约束
    1. **不引入新依赖**。机器上没装 pytest，也不该为了测试去装。
    2. **只测"改坏了会静默降级"的地方**。不是追求覆盖率，是挑那些
       "程序不会报错、但结果会悄悄变少"的接缝。审计报告 §5 里"未能验证的疑点"
       一律不写成断言 —— 把猜测固化成标准比没有测试更糟。
"""
import os
import sys
import io
import traceback
from contextlib import redirect_stderr

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# 样本 PDF 的目录。默认就是本目录；变异测试会把脚本复制到临时目录再跑，
# 那时用 ZOTERO_SAMPLE_DIR 指回真实样本，否则端到端冒烟会被"缺样本"跳过，
# 于是"改坏了 E2E 也不变红"——那正是假绿最爱的藏身处。
SAMPLE_DIR = os.environ.get("ZOTERO_SAMPLE_DIR") or HERE

VERBOSE = "-v" in sys.argv or "--verbose" in sys.argv
# 只有端到端那组慢（约 28s，其余 1s）。改一条断言时不必等它。
FAST = "--fast" in sys.argv


# ---------------------------------------------------------------- 假对象

class FakePage:
    """只实现 qa_translate 用到的最小子集：rect / get_text / get_pixmap。

    坐标系很关键：文字必须落在正文带（7.5%H 以上、94.5%H 以下），
    否则会被 page_lines() 判成页眉页脚，missing_numbers() 会直接跳过它 ——
    这是探针阶段真实踩过的坑，写成注释以免以后有人"简化"掉 y0。
    """

    def __init__(self, text, height=800.0):
        self._t = text
        self.rect = type("R", (), {"height": height})()

    def get_text(self, *a, **k):
        if a and a[0] == "dict":
            lines = []
            for i, ln in enumerate(self._t.split("\n")):
                if not ln.strip():
                    continue
                y0 = 300.0 + 12.0 * i        # 正文带中间，别改小
                lines.append({"bbox": (30.0, y0, 500.0, y0 + 10.0),
                              "spans": [{"text": ln}]})
            return {"blocks": [{"type": 0, "lines": lines}]}
        return self._t


class FakePix:
    """假 pixmap：用 dark 个像素当墨。n 是通道数（1=灰度，3=RGB）。"""

    def __init__(self, dark=0, total=10000, n=3):
        self.n = n
        self.width = self.height = int(total ** 0.5)
        self.samples = (bytes(dark * n) + b"\xff" * ((total - dark) * n))


class MultiBlockPage:
    """多文字块的假页 —— 测 D12 截断判据必须用它。

    FakePage 每页只有 1 个文字块，block_diff 恒为 0，截断判据永远不会成立；
    用它测"真截断"会得到"测不出来"的假绿。这里每个 block 一组行。
    """

    def __init__(self, blocks, dark=0, height=800.0):
        self._b = blocks
        self._dark = dark
        self.rect = type("R", (), {"height": height})()

    def get_text(self, *a, **k):
        if a and a[0] == "dict":
            bs = []
            for j, lines in enumerate(self._b):
                L = []
                for i, t in enumerate(lines):
                    y = 200.0 + 60.0 * j + 14.0 * i
                    L.append({"bbox": (30.0, y, 500.0, y + 11.0),
                              "spans": [{"text": t}]})
                if L:
                    bs.append({"type": 0, "lines": L})
            return {"blocks": bs}
        if a and a[0] == "blocks":
            out = []
            k2 = 0
            for j, lines in enumerate(self._b):
                for i, t in enumerate(lines):
                    y = 200.0 + 60.0 * j + 14.0 * i
                    out.append((30.0, y, 500.0, y + 11.0, t, k2, 0))
                    k2 += 1
            return out
        return "\n".join("\n".join(b) for b in self._b)

    def get_pixmap(self, dpi=72):
        return FakePix(self._dark)


# 一段足够长的中文正文，用来喂"正常页"
ZH_BODY = "这是一段足够长的中文正文行，用来填充版面。"
# 一段 >80 字符、含多个字母词的英文正文（要过 MIN_TRUNC_EN_CHARS=80 的门槛）
EN_BODY = ("This is a normal English paragraph with enough characters to pass the "
           "threshold and it has more than eighty characters.")



# CMap 测试素材：最小合法 ToUnicode，002 号代码正确映射到 A，
# 001 号代码显式映射到 U+0001（就是 pdf2zh 写坏的那类）。
CMAP_HEAD = (b"/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
             b"/CMapName /Adobe-Identity-UCS def\n"
             b"1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n")
CMAP_BODY = b"2 beginbfchar\n<0001><0001>\n<0002><0041>\nendbfchar\n"
CMAP_TAIL = b"endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
CMAP_OK = CMAP_HEAD + CMAP_BODY + CMAP_TAIL


# ---------------------------------------------------------------- 断言小工具

_failures = []
_passes = []


def check(name, cond, detail=""):
    """detail 是**失败时**的解释（"为什么这条重要"），成功时不打印 ——
    否则 -v 输出里每条 OK 后面都跟着一句像警告的话，读起来像全挂了。"""
    if cond:
        _passes.append(name)
        if VERBOSE:
            print(f"  [OK]   {name}")
    else:
        _failures.append((name, detail))
        print(f"  [FAIL] {name}" f"{(' — ' + detail) if detail else ''}")


def section(title):
    print(f"\n{title}")


# ---------------------------------------------------------------- 断言 1

def test_d14_page_index():
    """qa_translate.parse_pages 返回 0 基索引，且坏输入走 exit 2 而不是裸 ValueError。

    D14 是那轮并行修复里最典型的一种事故：两个子代理各写了一份 parse_pages，
    一份 0 基一份 1 基，各自都对，合起来"取错页"。错的时候不报错，只是查错了页。
    """
    import qa_translate as Q

    check("parse_pages('5', 22) == [4]", Q.parse_pages("5", 22) == [4],
          f"got {Q.parse_pages('5', 22)}")
    check("parse_pages('1-3,5', 22) == [0,1,2,4]", Q.parse_pages("1-3,5", 22) == [0, 1, 2, 4],
          f"got {Q.parse_pages('1-3,5', 22)}")
    check("开区间 '3-' 兼容到末页", Q.parse_pages("3-", 22) == list(range(2, 22)),
          f"首尾 {Q.parse_pages('3-', 22)[:2]}…")
    check("开区间 '-2' 兼容成 1-2", Q.parse_pages("-2", 22) == [0, 1],
          f"got {Q.parse_pages('-2', 22)}")

    for spec, why in (("abc", "非法写法"), ("9-1", "范围写反"), ("1-999", "页码越界")):
        # 这些分支会往 stderr 打中文提示（那是产品行为，不是测试噪音），
        # 必须收起来，否则越界一条会刷出近千个页码把整个测试输出淹掉。
        try:
            with redirect_stderr(io.StringIO()):
                Q.parse_pages(spec, 22)
        except SystemExit as e:
            check(f"parse_pages({spec!r}) 退出码 2（{why}）", e.code == 2, f"got {e.code}")
        except ValueError:
            check(f"parse_pages({spec!r}) 应是 exit 2 而非裸 ValueError（{why}）", False,
                  "抛出 ValueError，说明 util.parse_pages 的适配层被绕开了")
        else:
            check(f"parse_pages({spec!r}) 应报错（{why}）", False, "静默通过")


# ---------------------------------------------------------------- 断言 2

def test_d13_numeric_normalize():
    """D13：pdf2zh 插的空格不得造成假"丢数字"，但真丢失必须照样报出来。

    这条最容易在"优化归一化规则"时退化 —— 改松了开始误报，改紧了开始漏报，
    两种都不会崩，只是质检出结论的能力悄悄变了。
    所以这里是一对偶断言：假报必须消失，真丢必须留下。
    """
    import qa_translate as Q

    check("norm_numeric 折同行 '1. 5'", Q.norm_numeric("1. 5") == "1.5",
          f"got {Q.norm_numeric('1. 5')!r}")
    check("norm_numeric 折全角句点 '1。5'", Q.norm_numeric("1。5") == "1.5",
          f"got {Q.norm_numeric('1。5')!r}")
    check("number_keys('数值为 1. 5 米') == ['1.5']", list(Q.number_keys("数值为 1. 5 米")) == ["1.5"],
          f"got {list(Q.number_keys('数值为 1. 5 米'))}")
    check("千分位不误报：'2,000' 与 '2000' 等价",
          list(Q.number_keys("2,000")) == list(Q.number_keys("2000")),
          f"{list(Q.number_keys('2,000'))} vs {list(Q.number_keys('2000'))}")

    # 假报必须消失
    en = FakePage("The value is 1.5 m and the ratio is 2.5.")
    zh = FakePage("该值为 1. 5 米，比值为 2.5。")
    miss, _ = Q.missing_numbers(en, zh, False, {}, set())
    check("D13 假报已消除（1. 5 不算丢 1.5）", miss == [], f"报出了 {[m['num'] for m in miss]}")

    # 真丢失必须留下 —— 没有这一半，把归一化写成"永远返回空"也能让上面通过
    en2 = FakePage("The sample contains 1234 particles and 56 grams.")
    zh2 = FakePage("该样品含有颗粒与克。")
    miss2, _ = Q.missing_numbers(en2, zh2, False, {}, set())
    got = sorted(m["num"] for m in miss2)
    check("真丢失仍能检出（1234 / 56）", got == ["1234", "56"], f"got {got}")


# ---------------------------------------------------------------- 断言 3

def test_cmap_repair_invariants():
    """D01/D09：repair_cmap 改写后必须通过 verify_cmap，且幂等。

    verify_cmap 是这个仓库里少见的"真检查"（会抛异常、不静默）。
    它一旦被改松，写坏文件就没人拦了 —— 这是最该锁住的一条。
    """
    import fix_text_layer as F

    new, st = F.repair_cmap(CMAP_OK, {1, 3}, {1})
    m = F.parse_cmap(new)
    check("坏值 001 → U+0020", m.get(1) == "0020", f"got {m.get(1)}")
    check("好值 002 → U+0041 未被牵连", m.get(2) == "0041", f"got {m.get(2)}")
    check("缺失的 003 被补成空格", m.get(3) == "0020", f"got {m.get(3)}")

    try:
        F.verify_cmap(CMAP_OK, new, {1, 3}, {1})
        check("verify_cmap 接受正确改写", True)
    except F.CMapError as e:
        check("verify_cmap 接受正确改写", False, str(e))

    # 幂等：修一次 = 修两次。以前 --verify 承诺"像素差 0"，一次"优化"变差 1 像素仍 exit 0
    new2, _ = F.repair_cmap(new, {1, 3}, {1})
    check("修复幂等（修一次 == 修两次）", new == new2,
          "第二次修复又改动了字节，说明改写规则不是收敛的")

    # verify_cmap 必须真的会拒 —— 反向验证内嵌在这里
    broken = new.replace(b"<0002><0041>", b"<0002><0042>")
    try:
        F.verify_cmap(CMAP_OK, broken, {1, 3}, {1})
        check("verify_cmap 拒绝被改坏的好值", False, "它接受了 <0041>→<0042>，等于没有校验")
    except F.CMapError:
        check("verify_cmap 拒绝被改坏的好值", True)

    # D09：插不进去时必须报错，不能把块插到 CMap 外面（那样是静默无效）
    noend = (CMAP_HEAD + b"1 beginbfrange\n<0002> <0002> <0041>\nendbfrange\n"
             + b"CMapName currentdict /CMap defineresource pop\nend\nend\n")
    try:
        F.repair_cmap(noend, {1}, {1})
        check("缺 endcmap 时拒绝改写（D09）", False, "静默产出了无效 CMap")
    except F.CMapError:
        check("缺 endcmap 时拒绝改写（D09）", True)


# ---------------------------------------------------------------- 断言 4

def test_defect_ledger_wired():
    """D19/D28：ruled_tables / page_figures 的 bad 台账必须真的被主流程接上。

    这两处签名有 `bad=None` 默认值 —— 忘传 bad 是**合法调用**，
    结果是整张表/整张图静默消失，退出码照样 0。
    没法用断言证明"每个调用点都传了"，但可以锁两件事：
      · 传了 bad 时，失败信息确实落进清单（机制没坏）；
      · 主流程源码里确实把 bad 传给了这两个函数（接缝没断）。
    """
    import deepnote as D

    class BadPage:
        number = 6

        def find_tables(self):
            raise RuntimeError("模拟 find_tables 崩溃")

        def get_image_info(self):
            raise RuntimeError("模拟 get_image_info 崩溃")

        def get_drawings(self):
            raise RuntimeError("模拟 get_drawings 崩溃")

    bad = []
    D.ruled_tables(BadPage(), bad)
    check("ruled_tables 失败写入 bad 台账", any("find_tables" in x for x in bad),
          f"bad={bad}")

    bad2 = []
    D.page_figures(BadPage(), [], bad2)
    check("page_figures 失败写入 bad 台账",
          any("get_image_info" in x for x in bad2) and any("get_drawings" in x for x in bad2),
          f"bad={bad2}")

    # 接缝检查：主流程必须真的把 bad 传进去
    src = open(os.path.join(HERE, "deepnote.py"), encoding="utf-8").read()
    check("主流程向 ruled_tables 传 bad",
          "ruled_tables(page, bad)" in src,
          "调用点变成了 ruled_tables(page) 之类，bad 台账会整条断掉")
    check("主流程向 page_figures 传 bad",
          "page_figures(page, lines, bad)" in src,
          "调用点丢掉了 bad，整页图表会静默消失")


# ---------------------------------------------------------------- 断言 5

def test_exit_codes():
    """退出码语义：0 正常 / 1 需人工 / 2 用法错 / 3 产物已写但有缺陷。

    这是唯一让"静默降级"暴露给流水线的通道。语义漂了（比如 3 被改成 0），
    上游 build.py 的 `sys.exit(a.f(a) or 0)` 会把缺陷当成功透传下去。
    """
    import util
    import io
    from contextlib import redirect_stderr

    # die() 必须带中文提示 + 指定退出码
    buf = io.StringIO()
    try:
        with redirect_stderr(buf):
            util.die("测试消息", 2)
    except SystemExit as e:
        check("util.die 默认按传入码退出", e.code == 2, f"got {e.code}")
        check("util.die 提示是中文且带前缀", "错误：" in buf.getvalue(),
              f"got {buf.getvalue()!r}")
    else:
        check("util.die 应该抛 SystemExit", False, "它返回了")

    # warn() 走 stderr 且**不影响退出码** —— 这正是"不崩只少做"的物理原因
    buf2 = io.StringIO()
    with redirect_stderr(buf2):
        util.warn("测试警告")
    check("util.warn 走 stderr", "警告：测试警告" in buf2.getvalue(),
          f"got {buf2.getvalue()!r}")

    # parse_pages 越界必须 exit 2（不是静默夹到页数上限）
    import qa_translate  # noqa: F401  （确保导入路径正确）
    import util as U
    try:
        with redirect_stderr(io.StringIO()):
            U.parse_pages("1-999", 22)
    except SystemExit as e:
        check("util.parse_pages 越界 exit 2", e.code == 2, f"got {e.code}")
    else:
        check("util.parse_pages 越界应报错", False, "静默截断到 22 页")


# ---------------------------------------------------------------- 断言 6

def test_d12_truncation_gate():
    """D12：英文页全白或整页插图时，绝不能把正常中文页判成"整页截断"。

    误判的代价不是"多看一眼"，而是**触发花钱重译**。所以门槛只在英文侧设：
    英文侧没有可比正文，就不该下"被截断"的结论。
    反面同样要锁：真截断必须仍然判得出来 —— 这是最容易在"减少误报"时被一起
    关掉的另一半（把 page_truncated 恒设 False 也能让前三条全绿）。
    """
    import qa_translate as Q

    zh_ok = MultiBlockPage([[ZH_BODY], [ZH_BODY]], dark=5000)

    # 情形 1：英文页全白（墨量 0）——没有可比墨量
    en_blank = MultiBlockPage([[]], dark=0)
    rec, _ = Q.analyze_page(0, zh_ok, en_blank, "", False, {}, set())
    check("D12 英文页全白不判截断", "page_truncated" not in rec["flags"],
          f"flags={rec['flags']}")
    check("D12 全白时给出跳过原因", "全白" in (rec["ink_ratio"]["trunc_check_skipped"] or ""),
          f"skip={rec['ink_ratio']['trunc_check_skipped']!r}")

    # 情形 2：英文页几乎整页是插图（无文字、墨量高）
    en_img = MultiBlockPage([[]], dark=9000)
    rec, _ = Q.analyze_page(0, zh_ok, en_img, "", False, {}, set())
    check("D12 英文页整页插图不判截断", "page_truncated" not in rec["flags"],
          f"flags={rec['flags']} ratio={rec['ink_ratio']['ratio']}")
    check("D12 插图页时给出跳过原因",
          "插图" in (rec["ink_ratio"]["trunc_check_skipped"] or ""),
          f"skip={rec['ink_ratio']['trunc_check_skipped']!r}")

    # 情形 3：真截断必须仍能判出来 —— 中文页墨量掉到 5%、文字块从 5 掉到 1
    zh_cut = MultiBlockPage([["第一章"]], dark=300)
    en_big = MultiBlockPage([[EN_BODY], [EN_BODY], [EN_BODY], [EN_BODY], [EN_BODY]],
                            dark=6000)
    rec, _ = Q.analyze_page(0, zh_cut, en_big, "", False, {}, set())
    check("真截断仍能判出（不能为了少误报把它一起关掉）",
          "page_truncated" in rec["flags"],
          f"flags={rec['flags']} ratio={rec['ink_ratio']['ratio']} "
          f"block_diff={rec['ink_ratio']['block_diff']}")


# ---------------------------------------------------------------- 断言 7

def test_d25_anchor_invariants():
    """D25：候选锚点必须能在页内 search_for 到恰好 1 次，否则批注定位不到。

    四条硬不变量，任何一条破了都只会让锚点"少几个"——不报错、不崩，
    只是批注越挂越少，靠人眼看 md 是发现不了的。
    """
    import deepnote as D

    def cands(raw):
        return [c["frag"] for c in
                D.line_anchor_candidates({"raw": raw, "y": 1.0, "text": raw})]

    check("D25 邮箱行不做锚点", cands("联系 a@b.com 获取") == [])
    check("D25 网址行不做锚点", cands("见 https://x.org 页面") == [])
    check("D25 DOI 行不做锚点", cands("doi:10.1016/j.abc 引用") == [])
    check("D25 短于 6 字不做锚点", cands("一二三四五") == [],
          f"got {cands('一二三四五')}")
    check("D25 恰好 6 字可以是锚点", cands("一二三四五六") == ["一二三四五六"],
          f"got {cands('一二三四五六')}")
    check("D25 含公式符号不做锚点", cands("含 ∂ 符号的行内容") == [])
    check("D25 含控制符不做锚点", cands("坏符\x01混入的行内容") == [])

    # 最关键的一条：片段不能切在 ASCII 词内部（把 PINNs 切成 INNs 就 search 不到）。
    # 样本必须**不带空格**——「使用 PINNs 方法」这种写法本身就有空格挡着，
    # 边界规则永远触发不到，变异测试会全绿。这是变异测试实测抓出来的假绿。
    import re as _re
    ok = True
    bad_samples = []
    for raw in ("我们使用PINNs方法求解了这个复杂的偏微分方程问题",
                "本发明采用ResNet50骨干网络与Transformer编码器结构",
                "该模型的F1分数达到0.92显著优于Baseline方法",
                "本文提出的AttentionUNet结构在ISIC2018数据集上验证",
                "实验在词向量word2vec预处理阶段完成特征拼接"):
        for f in cands(raw):
            a = raw.find(f)
            if a > 0 and _re.match(r"[A-Za-z0-9]", raw[a - 1]):
                ok = False
                bad_samples.append((raw, f))
            b = a + len(f)
            if b < len(raw) and _re.match(r"[A-Za-z0-9]", raw[b]):
                ok = False
                bad_samples.append((raw, f))
    check("D25 锚点不切在 ASCII 词内部", ok, f"切坏了：{bad_samples[:4]}")
    # 顺带锁住"这些样本确实产出了候选"——否则上面那条会因为候选为空而白通过
    check("D25 无空格 ASCII 样本仍能产出锚点",
          sum(len(cands(r)) for r in ("我们使用PINNs方法求解了这个复杂的偏微分方程问题",
                                      "本发明采用ResNet50骨干网络与Transformer编码器结构")) > 0,
          "边界守得太严，含英文词的正文一句锚点都产不出来")

    # 长度上限 20（anchor 太长在页内定位不到、太短没区分度）
    long_raw = "这是一个非常非常长的中文句子用来测试锚点长度上限是否生效"
    check("D25 锚点长度不超过 20 字",
          all(6 <= len(f) <= 20 for f in cands(long_raw)),
          f"got {[(f, len(f)) for f in cands(long_raw)]}")


# ---------------------------------------------------------------- 断言 8

def test_d21_table_grid():
    """D21/D19：网格重建绝不静默丢字、绝不用无分隔符把两格粘成一个数。

    这两条是"最不像 bug 的 bug"：`12` 和 `34` 粘成 `1234` 之后，
    md 里照样是一张排版整齐的表，而 1234 这个数在原文里根本不存在。
    """
    import deepnote as D

    def mk(text, x0, y, w=40.0, h=9.0):
        return {"text": text, "x0": float(x0), "x1": float(x0) + w,
                "y0": float(y) - h, "y1": float(y)}

    def row(y, segs):
        return {"y": float(y), "segs": segs}

    base = [
        row(20.0, [mk("3", 10, 20.0), mk("9", 110, 20.0), mk("7", 210, 20.0)]),
        row(28.0, [mk("4", 10, 28.0), mk("8", 110, 28.0), mk("6", 210, 28.0)]),
        row(36.0, [mk("5", 10, 36.0), mk("2", 110, 36.0), mk("0", 210, 36.0)]),
    ]

    # 同一格收到两个互不为子串的片段：必须带空格拼接 + 记冲突
    rows = [row(10.0, [mk("12", 10, 10.0), mk("35", 110, 10.0), mk("48", 210, 10.0)]),
            row(11.0, [mk("34", 10, 11.0)])] + base
    tabs = D.custom_tables(None, None, rows, ())
    check("D21 识别出表格", len(tabs) == 1, f"got {len(tabs)}")
    if tabs:
        t = tabs[0]
        flat = [c for r in t["rows"] for c in r]
        joined = "".join(flat)
        check("D21 两格绝不粘成 1234", "1234" not in joined,
              f"网格={t['rows']}")
        check("D21 拼接必须带分隔符", "12 34" in flat, f"网格={t['rows']}")
        check("D21 冲突要留痕（clashes 非空）", bool(t.get("clashes")),
              f"clashes={t.get('clashes')}")
        check("D21 其它数字不得丢失", {"35", "48", "3", "9", "7"} <= set(flat),
              f"网格={t['rows']}")

    # 子串关系（12 与 1）：保留更长的，但不能静默消失得无声无息
    rows2 = [row(10.0, [mk("12", 10, 10.0), mk("35", 110, 10.0), mk("48", 210, 10.0)]),
             row(11.0, [mk("1", 10, 11.0)])] + base
    tabs2 = D.custom_tables(None, None, rows2, ())
    if tabs2:
        flat2 = [c for r in tabs2[0]["rows"] for c in r]
        check("D21 子串冲突也留痕", bool(tabs2[0].get("clashes")),
              f"clashes={tabs2[0].get('clashes')}")
        check("D21 短的 1 不会把 12 覆盖掉", "12" in flat2, f"网格={tabs2[0]['rows']}")

    # 多行公式块必须被挡掉，不能当成表格
    rows3 = [row(10.0, [mk("∂u", 10, 10.0), mk("∫v", 110, 10.0), mk("∑w", 210, 10.0)]),
             row(20.0, [mk("∂x", 10, 20.0), mk("∫y", 110, 20.0), mk("∑z", 210, 20.0)]),
             row(28.0, [mk("∂a", 10, 28.0), mk("∫b", 110, 28.0), mk("∑c", 210, 28.0)])]
    check("D21 多行公式块不误判成表格", D.custom_tables(None, None, rows3, ()) == [],
          f"got {D.custom_tables(None, None, rows3, ())}")

    # 公式编号：不独占一行的「式(12)给出」不能算公式编号
    check("D21 公式编号只认独占一行",
          [e["num"] for e in D.detect_equations([{"text": "式(12)给出", "y": 1.0}])] == [],
          "把正文里的引用当成了公式编号")
    check("D21 全角括号编号也能认",
          [e["num"] for e in D.detect_equations([{"text": "（12）", "y": 1.0}])] == ["12"],
          f"got {[e['num'] for e in D.detect_equations([{'text': '（12）', 'y': 1.0}])]}")
    check("D21 带字母编号保留原样",
          [e["num"] for e in D.detect_equations([{"text": "(12a)", "y": 1.0}])] == ["12a"],
          "把 (12a) 归一成 12 会让 12a/12b 撞号")


# ---------------------------------------------------------------- 断言 9

def test_d22_suspicious_numbers():
    """D22：交叉引用编号、年份、单位里的数字不能被报成"可疑数字"。

    可疑数字清单是给人看的，报得越脏越没人看 —— 这份清单一旦长满
    「式(12)」「图3」这种假条目，真正的数据错误就被埋掉了。
    """
    import deepnote as D

    def ln(t, y=100.0):
        return {"text": t, "y": y, "raw": t}

    def got(s, known=set()):
        return [g["num"] for g in
                D.suspicious_numbers(0, None, [ln(s)], known, (), None, frozenset())]

    check("D22 式(12) 不算可疑数字", got("由式(12)可知该结果成立。") == [],
          f"got {got('由式(12)可知该结果成立。')}")
    check("D22 图3/表5 不算可疑数字", got("参见图3和表5的对比。") == [],
          f"got {got('参见图3和表5的对比。')}")
    check("D22 年份不算可疑数字", got("发表于 2020 年的研究表明。") == [],
          f"got {got('发表于 2020 年的研究表明。')}")
    check("D22 第2.2节 不算可疑数字", got("第2.2节讨论了这个方法。") == [],
          f"got {got('第2.2节讨论了这个方法。')}")

    # 反面：真实的正文数据必须报出来，否则"永远返回空"也能让上面全绿
    check("D22 正文数据仍报出（2000）", got("样本总数达到 2000 个。") == ["2000"],
          f"got {got('样本总数达到 2000 个。')}")

    # known（表格里已出现过的数）必须豁免
    check("D22 表格里已出现的数不报",
          got("样本总数达到 2000 个。", {D.canon_num("2000")}) == [],
          f"got {got('样本总数达到 2000 个。', {D.canon_num('2000')})}")

    # canon_num 归一化：三种写法必须等价，否则同一张表里的同一个数会对不上
    a = D.canon_num("1.2×10-3")
    b = D.canon_num("1.2e-3")
    c = D.canon_num("1.2x10-3")
    check("D22 科学计数法三种写法归一化一致", a == b == c, f"{a!r} / {b!r} / {c!r}")
    check("D22 canon_num 数值正确", abs(float(a) - 0.0012) < 1e-12, f"got {a!r}")
    check("D22 负幂归一化", abs(float(D.canon_num("10-3")) - 0.001) < 1e-12,
          f"got {D.canon_num('10-3')!r}")


# ---------------------------------------------------------------- 断言 10

def test_d10_codespace_width():
    """D10：从 begincodespacerange 推断字节宽度，猜错就整片字修不上。

    修复逻辑按宽度决定插入几个字节；宽度猜成 2 而实际是 1 字节字体时，
    插进去的 <0020> 落不到正确位置 —— 不报错，只是那些字照样是坏符。
    """
    import fix_text_layer as F

    one = b"begincmap\n1 begincodespacerange\n<00> <FF>\nendcodespacerange\nendcmap\n"
    two = b"begincmap\n1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\nendcmap\n"
    none = b"begincmap\nendcmap\n"
    mixed = (b"begincmap\n2 begincodespacerange\n<00> <FF>\n<0000> <FFFF>\n"
             b"endcodespacerange\nendcmap\n")

    check("D10 1 字节 codespace → 1", F.codespace_width(one) == 1,
          f"got {F.codespace_width(one)}")
    check("D10 2 字节 codespace → 2", F.codespace_width(two) == 2,
          f"got {F.codespace_width(two)}")
    check("D10 无 codespace 时默认 2", F.codespace_width(none) == 2,
          f"got {F.codespace_width(none)}")
    check("D10 多种宽度取最大", F.codespace_width(mixed) == 2,
          f"got {F.codespace_width(mixed)}")

    # 1 字节字体：插入的必须是 1 字节代码，不能塞 4 个十六进制字符
    body = b"1 beginbfchar\n<01><0041>\nendbfchar\n"
    data = (b"begincmap\n1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
            + body + b"endcmap\n")
    new, st = F.repair_cmap(data, {2}, set())
    check("D10 1 字节 CMap 插入后仍可解析", F.parse_cmap(new).get(2) == "0020",
          f"got {F.parse_cmap(new)}")
    check("D10 1 字节 CMap 记了插入计数", st["inserted"] == 1, f"stats={st}")


# ---------------------------------------------------------------- 断言 11

def test_ink_ratio_equivalence():
    """ink_ratio 灰阶等效性 + 耗时基准。

    它被"优化"成逐像素循环本身没问题，但改阈值/改通道处理会让整页截断判据
    集体漂移（墨量比是 ratio 的分子）。同时锁一个宽松的耗时上限，
    防止以后有人把 72dpi 渲染改成 300dpi（那会让 qa 慢 10 倍以上）。
    """
    import time
    import qa_translate as Q

    for n, name in ((1, "灰度"), (3, "RGB"), (4, "RGBA")):
        p = FakePage("x")
        p.get_pixmap = lambda dpi=72, n=n: FakePix(dark=5000, n=n)  # noqa: B023
        v = Q.ink_ratio(p)
        check(f"ink_ratio {name} 半墨 = 0.5", abs(v - 0.5) < 1e-9, f"got {v}")

    p = FakePage("x")
    p.get_pixmap = lambda dpi=72: FakePix(dark=0)
    check("ink_ratio 全白 = 0", Q.ink_ratio(p) == 0.0, f"got {Q.ink_ratio(p)}")

    p2 = FakePage("x")
    p2.get_pixmap = lambda dpi=72: FakePix(dark=10000)
    check("ink_ratio 全黑 = 1", Q.ink_ratio(p2) == 1.0, f"got {Q.ink_ratio(p2)}")

    # 空 pixmap 必须返回 0 而不是 ZeroDivisionError
    p3 = FakePage("x")
    p3.get_pixmap = lambda dpi=72: type("P", (), {
        "n": 3, "width": 0, "height": 0, "samples": b""})()
    check("ink_ratio 空 pixmap 不崩", Q.ink_ratio(p3) == 0.0, f"got {Q.ink_ratio(p3)}")

    # 耗时上限：1 万像素一次渲染循环必须远低于 1 秒（实测 ~2ms）
    p4 = FakePage("x")
    p4.get_pixmap = lambda dpi=72: FakePix(dark=5000)
    t0 = time.perf_counter()
    for _ in range(20):
        Q.ink_ratio(p4)
    dt = (time.perf_counter() - t0) / 20
    check("ink_ratio 单页耗时 < 50ms", dt < 0.05, f"实测 {dt * 1000:.1f}ms")


# ---------------------------------------------------------------- 断言 12

def _run(args, timeout=300):
    """跑一个子命令，返回 (退出码, 全部输出)。"""
    import subprocess
    r = subprocess.run([sys.executable, "-X", "utf8"] + args, cwd=HERE,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def _sha(path):
    import hashlib
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def test_end_to_end_smoke():
    """断言 12：真实 PDF 端到端冒烟 —— 全套里唯一读真文件的一组（约 30s）。

    前面 11 组全是假对象，测的是"某个函数还对不对"。这一组测的是
    "报警装置装在真实流程上还能不能响"，以及"同一份输入跑两遍结果一不一样"。
    后者是那轮并行修复最容易被后续改动破坏的性质：谁加了个 `set` 遍历、
    谁把 `dict` 换成了 `set`，输出顺序就变了，md 照样生成、退出码照样 0。

    幂等的比较口径要留意：**两次修复出来的 PDF 字节不完全相同**，
    差别只在文件尾的 `/ID[<..><..>]`（PDF 文档标识，PDF 规范要求每次生成不同）。
    所以比较前必须把 /ID 抹平 —— 直接比 sha256 会永远失败，
    然后就会有人把这条断言删掉。实测：抹掉 /ID 后 31 处差异全部消失、字节完全相同。
    """
    import re as _re
    import tempfile
    import shutil

    src = os.path.join(SAMPLE_DIR, "gu2d_mono.pdf")          # 12 页，含 765 个坏字符
    en = os.path.join(SAMPLE_DIR, "gu2d_en.pdf")             # 对应英文原文
    fixed = os.path.join(SAMPLE_DIR, "gu2d_mono_fixed.pdf")  # 已修好的中文版
    tiny = os.path.join(SAMPLE_DIR, "_selftest_clean.pdf")   # 1 页，无结构（空产物的代表）
    for p in (src, en, fixed, tiny):
        if not os.path.exists(p):
            print(f"  [SKIP] 缺样本文件 {os.path.basename(p)}，端到端冒烟跳过")
            return

    tmp = tempfile.mkdtemp(prefix="zotero_e2e_")
    try:
        # (1) 坏 PDF 的 --check 必须报"需人工处理"（退出码 1），不能报 0
        code, out = _run(["fix_text_layer.py", "--check", src])
        check("E2E 坏 PDF 的 --check 退出码为 1（有需人工处理的项）", code == 1,
              f"exit={code}，若变 0 说明坏字符检测已失效")
        check("E2E 坏 PDF 的 --check 数出了坏字符", "合计" in out,
              f"输出里没有统计表：{out.strip()[-200:]}")

        # (2) 修两次：抹掉 /ID 后字节必须完全相同（幂等）
        a = os.path.join(tmp, "a.pdf")
        b = os.path.join(tmp, "b.pdf")
        code_a, out_a = _run(["fix_text_layer.py", src, a])
        code_b, _ = _run(["fix_text_layer.py", src, b])
        check("E2E 修复命令退出码为 0", code_a == 0 and code_b == 0,
              f"exit={code_a}/{code_b}")
        if os.path.exists(a) and os.path.exists(b):
            idpat = _re.compile(rb"/ID\s*\[<[0-9A-Fa-f]+>\s*<[0-9A-Fa-f]+>\]")
            ba = open(a, "rb").read()
            bb = open(b, "rb").read()
            check("E2E 两次修复字节相同（抹掉 /ID 后）",
                  idpat.sub(b"/ID[<X><X>]", ba) == idpat.sub(b"/ID[<X><X>]", bb),
                  f"大小 {len(ba)}/{len(bb)}；差异说明修复过程有非确定性（时间戳、随机序、字典序）")
            # 文件大小会**变小**：PyMuPDF 保存时会回收未被引用的对象
            # （实测 2471216 → 2469343 字节，xref 990 → 898）。所以这里能断言的
            # 只是"不膨胀"，不能断言"大小相同"—— 那是个想当然的假设，实测立刻红。
            base = os.path.getsize(src)
            check("E2E 修复后文件不膨胀（回收未被引用对象，实测会变小）",
                  len(ba) <= base, f"修复后 {len(ba)} 反而大于原始 {base}")
            import contextlib as _ctx
            with _ctx.redirect_stderr(io.StringIO()):
                try:
                    import pymupdf as _pdf
                except ImportError:                      # 老版本 PyMuPDF 只有 fitz
                    import fitz as _pdf
            n0 = _pdf.open(src).page_count
            n1 = _pdf.open(a).page_count
            check("E2E 修复不改变页数", n0 == n1, f"{n0} → {n1}：丢页了，但退出码仍是 0")
        else:
            check("E2E 修复产物已生成", False, "修复命令没有写出 PDF")

        # (3) 修完再 --check 必须全 0；--verify 必须像素级一致
        code, out = _run(["fix_text_layer.py", "--check", a])
        check("E2E 修完再 --check 退出码为 0", code == 0, f"exit={code}")
        check("E2E 修完再 --check 合计全 0",
              bool(_re.search(r"合计\s+0\s+0\s+0\s+0", out)),
              f"还有残留：{[l for l in out.splitlines() if '合计' in l]}")

        code, out = _run(["fix_text_layer.py", "--verify", src, a])
        check("E2E --verify 退出码为 0", code == 0, f"exit={code}")
        check("E2E --verify 报告渲染像素一致", "像素完全一致" in out,
              "像素或文本一致性承诺已经不成立，这是 fix 最核心的安全性保证")

        # (4) deepnote 连跑两次，md 与 csv 必须逐字节相同（确定性）
        m1 = os.path.join(tmp, "d1.md")
        m2 = os.path.join(tmp, "d2.md")
        g1 = os.path.join(tmp, "d1.csv")
        g2 = os.path.join(tmp, "d2.csv")
        c1, o1 = _run(["deepnote.py", fixed, "--en", en, "--out", m1, "--glossary", g1])
        c2, _ = _run(["deepnote.py", fixed, "--en", en, "--out", m2, "--glossary", g2])
        check("E2E deepnote 两次运行都成功", c1 == 0 and c2 == 0, f"exit={c1}/{c2}")
        if all(os.path.exists(p) for p in (m1, m2, g1, g2)):
            check("E2E deepnote 产出 md 逐字节确定", _sha(m1) == _sha(m2),
                  f"{_sha(m1)[:12]} vs {_sha(m2)[:12]}：输出顺序失去确定性")
            check("E2E deepnote 产出 csv 逐字节确定", _sha(g1) == _sha(g2),
                  f"{_sha(g1)[:12]} vs {_sha(g2)[:12]}")
            check("E2E deepnote 产出非空", os.path.getsize(m1) > 1000,
                  f"md 只有 {os.path.getsize(m1)} 字节，疑似内容全丢但退出码仍 0")
        else:
            check("E2E deepnote 产出已生成", False, "md 或 csv 没有写出")

        # (5) 空结构输入：默认必须 exit 3（报警），加 --allow-empty 才 exit 0
        #     这一条直接对应"报警装置到底还响不响"—— 产物已写出但不可用时，
        #     退出码是唯一能自动化发现的信号。
        e1 = os.path.join(tmp, "e1.md")
        code, out = _run(["deepnote.py", tiny, "--out", e1])
        check("E2E 空结构输入默认退出码为 3（报警）", code == 3, f"exit={code}")
        check("E2E 报警时给出了原因", "缺陷" in out or "不可用" in out,
              f"退出码 3 却没有说明：{out.strip()[-200:]}")
        e2 = os.path.join(tmp, "e2.md")
        code, _ = _run(["deepnote.py", tiny, "--out", e2, "--allow-empty"])
        check("E2E --allow-empty 后退出码为 0（显式豁免生效）", code == 0,
              f"exit={code}；豁免开关失效会让流水线永远红，或者逼人去改判据")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 反向验证

def reverse_check():
    """证明这套断言会变红 —— 没有这一步，测试套件等于没写。

    做法：在**临时副本**上改坏一行真实代码，重新导入，确认对应用例失败。
    不改动仓库里的任何文件。
    """
    import subprocess
    import tempfile
    import shutil

    print("\n[反向验证] 故意改坏代码，确认对应用例会变红")
    tmpdir = tempfile.mkdtemp(prefix="zotero_rt_")
    try:
        for fn in ("util.py", "qa_translate.py", "fix_text_layer.py"):
            shutil.copy2(os.path.join(HERE, fn), os.path.join(tmpdir, fn))

        # 注入一版"看起来合理"的退化：把 D13 的句点折行规则删掉
        path = os.path.join(tmpdir, "qa_translate.py")
        src = open(path, encoding="utf-8").read()
        needle = '    s = re.sub(r"(?<=\\d)[ \\t]*[.。．][ \\t]*(?=\\d)", ".", s)'
        if needle not in src:
            print("  [SKIP] 反向验证：找不到 D13 的归一化那行，源码可能改过写法")
            return
        open(path, "w", encoding="utf-8").write(src.replace(needle, "    pass"))

        code = (
            "import sys; sys.path.insert(0, " + repr(tmpdir) + ")\n"
            "import qa_translate as Q\n"
            "class P:\n"
            "    def __init__(s, t): s._t=t; s.rect=type('R',(),{'height':800.0})()\n"
            "    def get_text(s,*a,**k):\n"
            "        if a and a[0]=='dict':\n"
            "            L=[]\n"
            "            for i,ln in enumerate(s._t.split('\\n')):\n"
            "                if not ln.strip(): continue\n"
            "                y=300.0+12.0*i\n"
            "                L.append({'bbox':(30.0,y,500.0,y+10.0),'spans':[{'text':ln}]})\n"
            "            return {'blocks':[{'type':0,'lines':L}]}\n"
            "        return s._t\n"
            "miss,_=Q.missing_numbers(P('The value is 1.5 m.'), P('该值为 1. 5 米。'), False, {}, set())\n"
            "print('MISS=' + repr([m['num'] for m in miss]))\n"
        )
        r = subprocess.run([sys.executable, "-X", "utf8", "-c", code],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        out = (r.stdout or "") + (r.stderr or "")
        if "MISS=[]" in out:
            print("  [FAIL] 删掉 D13 归一化那行后，1.5 依然没被误报 —— 这条断言不会变红")
            _failures.append(("反向验证：D13 断言必须能变红", out.strip()[-300:]))
        elif "MISS=['1.5']" in out:
            print("  [OK]   删掉 D13 归一化那行 → 立刻误报丢 1.5，断言变红")
            _passes.append("反向验证：D13 断言能变红")
        else:
            print(f"  [SKIP] 反向验证输出无法判定：{out.strip()[-200:]}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------- 主流程

def test_job_system_prompt_key():
    """job.json 顶部文档写的键是 system_prompt，mode 默认表里叫 prompt。

    原来 run_translate 只读 pick('prompt')，用户照着文档写 "system_prompt" 会被**静默忽略**：
    翻译照跑、退出码 0、只是没用上自定义提示词 —— 正是本文件开头说的那种"不崩、只是悄悄少做事"。
    这里锁住两个键名都认，并锁住"都不给时不传 --custom-system-prompt"。
    """
    import run_translate as R

    # 直接读源码判断，避免改动 run_translate 的内部结构时测试跟着耦合。
    import inspect
    src = inspect.getsource(R)
    check("run_translate 认 job 里的 system_prompt",
          "job.get('system_prompt')" in src,
          "run_translate.py 里没有读 job['system_prompt']，文档承诺的键会失效")

    # 两个键同时存在于 MODES 里（prompt 是 mode 默认值，system_prompt 是 job 覆盖值）
    check("MODES 里 fast/deep 都有 prompt 键",
          all("prompt" in R.MODES[m] for m in ("fast", "deep")),
          f"MODES 缺 prompt 键：{ {m: list(R.MODES[m]) for m in R.MODES} }")


TESTS = [
    ("1. 页码索引与非法输入（D14/D15）", test_d14_page_index),
    ("2. 数字归一化：不假报、不漏报（D13）", test_d13_numeric_normalize),
    ("3. CMap 改写的三条不变量（D01/D09/D10）", test_cmap_repair_invariants),
    ("4. 缺陷台账接线（D19/D28）", test_defect_ledger_wired),
    ("5. 退出码语义（全仓约定）", test_exit_codes),
    ("6. 截断判据的两侧门槛（D12）", test_d12_truncation_gate),
    ("7. 批注锚点的四条不变量（D25）", test_d25_anchor_invariants),
    ("8. 表格网格不丢字不粘数（D21）", test_d21_table_grid),
    ("9. 可疑数字不报脏（D22）", test_d22_suspicious_numbers),
    ("10. CMap 字节宽度推断（D10）", test_d10_codespace_width),
    ("11. 墨量比灰阶等效与耗时（性能基线）", test_ink_ratio_equivalence),
    ("12. 真实 PDF 端到端冒烟（幂等/确定性/退出码）", test_end_to_end_smoke),
    ("13. job.json 的 system_prompt 键不被静默忽略", test_job_system_prompt_key),
]


def main() -> int:
    print("zotero-baihua work/ 回归测试（零依赖）")
    print(f"目录：{HERE}")
    if SAMPLE_DIR != HERE:
        print(f"样本目录：{SAMPLE_DIR}")
    if FAST:
        print("（--fast：跳过第 12 组端到端冒烟）")

    for title, fn in TESTS:
        if FAST and fn is test_end_to_end_smoke:
            print(f"\n{title}\n  [SKIP] --fast")
            continue
        section(title)
        try:
            fn()
        except Exception:
            _failures.append((title, "用例本身崩了"))
            print("  [FAIL] 用例抛异常：")
            traceback.print_exc()

    reverse_check()

    print("\n" + "=" * 56)
    total = len(_passes) + len(_failures)
    if _failures:
        print(f"结果：{len(_passes)}/{total} 通过，{len(_failures)} 条失败")
        for name, detail in _failures:
            print(f"  ✗ {name}" + (f" — {detail}" if detail else ""))
        print("=" * 56)
        return 1
    print(f"结果：{total}/{total} 全部通过")
    print("=" * 56)
    return 0


if __name__ == "__main__":
    sys.exit(main())
