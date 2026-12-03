# -*- coding: utf-8 -*-
"""回答用户问题：深度版能不能「在快速版译文基础上修订」，这样会不会更快更省？

v2 设计（修正 v1 的两个缺陷：输出被 max_tokens 截断、用错的指标）
- 样本 = 5 段真实英文。其中 3 段带**真实的快速版缺陷**（从 work\\gu2d_mono_fixed.pdf 抄的现场），
  2 段是健康样本，用来测「修订会不会把本来没问题的句子改坏」。
- arm：fresh（DEEP_PROMPT 从英文重译） vs revise_full（给「英文+快速版中文」，输出完整修订稿）。
- 指标：每段的缺陷是否被修好 / 健康样本被改动的幅度（相似度）/ prompt 与 completion token。

样本来自 Gu 2022（Physics-informed neural networks for analysis of 2D thin-walled structures）：
  A p6  快速版把「a 61 × 7 rectangular grid」整个删掉，只剩「网络使用矩形网格进行训练」
  B p4  一整句引导语完全没翻，PDF 里还是英文
  C p11 数据可用性声明完全没翻，PDF 里还是英文
  D p3  健康样本（公式密集句）
  E p10 健康样本（结论长句）

用法： python _bench_revise_v2.py
"""
import difflib
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _bench_models import SAMPLES, call  # noqa: E402
from run_translate import gateway, DEEP_PROMPT  # noqa: E402

MODEL = 'deepseek-v4.1-flash-1017'
PLAIN_PROMPT = "你是一个翻译引擎，把用户给你的英文翻译成简体中文。只输出译文。"

REVISE_FULL_PROMPT = """你是一位学术论文译文的修订编辑。用户会给你英文原文和一份已有的中文译文（可能有误译、漏译、术语不统一或未翻译的片段）。

请在已有译文的基础上修订，输出修订后的完整中文译文。要求：
- 逐句对照英文原文，改正误译与漏译；特别注意数字、单位、上下标、公式符号、图表编号与引文编号是否与英文一致，缺失的要补回来。
- 统一术语；把未翻译的英文片段译成中文。
- 没有问题的句子保持原样，不要为了不同而改写。
- 只输出中文译文，不要输出任何解释。"""

# (名称, 英文原文, 快速版底稿, 该段「算修好」的判据说明, 判据函数名)
EN_A = ("The easiest way for this example is to choose all m × n points on a regular grid "
        "which fall within and on the domain. Here in this example, the network is trained "
        "by using a 61 × 7 rectangular grid, regardless of the thickness of the plate.")
ZH_A = ("对于这个例子来说，最简单的方法是选择所有落在域内和域上的规则网格的<m>× </m><n>点。"
        "在这个例子中，网络使用矩形网格进行训练，而不管板的厚度如何。")

EN_B = ("For a homogeneous, isotropic and linear elastic solid, the following stress "
        "equilibrium equations can be obtained:")
ZH_B = EN_B                                  # 快速版原样留着英文
  
EN_C = "Data will be made available on request."
ZH_C = EN_C                                  # 快速版原样留着英文

EN_D = SAMPLES[1][1]                         # p3 公式密集句
EN_E = SAMPLES[2][1]                         # p10 结论长句

NUM_FORMS = ('61 x 7', '61 × 7', '61x7', '61×7')


def cjk_count(t):
    return sum(1 for c in t if '\u4e00' <= c <= '\u9fff')


def ok_A(t):
    """A 段：数字 61 × 7 必须回来"""
    return any(f in t for f in NUM_FORMS)


def ok_translated(t):
    """B/C 段：必须真的译成中文了（中文字 >= 8 且英文占比 < 50%）"""
    if cjk_count(t) < 8:
        return False
    latin = sum(1 for c in t if c.isascii() and c.isalpha())
    return latin / max(1, len(t)) < 0.5


def ask(base, key, system, user, max_tokens=4096):
    body = {
        "model": MODEL,
        "temperature": 0.2,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "max_tokens": max_tokens,
    }
    req = urllib.request.Request(
        base.rstrip('/') + "/chat/completions",
        data=json.dumps(body).encode('utf-8'),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    t0 = time.time()
    try:
        d = json.load(urllib.request.urlopen(req, timeout=300))
    except urllib.error.HTTPError as e:
        return None, None, time.time() - t0, "HTTP %s %s" % (e.code, e.read()[:160].decode('utf-8', 'replace'))
    except Exception as e:
        return None, None, time.time() - t0, repr(e)[:160]
    dt = time.time() - t0
    ch = (d.get('choices') or [{}])[0]
    txt = (ch.get('message', {}) or {}).get('content', '') or ''
    u = d.get('usage', {}) or {}
    fin = ch.get('finish_reason')
    return txt, u, dt, (None if txt.strip() else "空输出 finish=%s" % fin)


def main():
    api = gateway()
    base, key = api['apiUrl'], api['apiKey']
    print("gateway = %s   model = %s\n" % (base, MODEL))

    # ---- 造快速版底稿（D/E 现场用普通提示词翻，模拟一次廉价初翻）----
    drafts = {'A-p6(丢61×7)': ZH_A, 'B-p4(留英文)': ZH_B, 'C-p11(留英文)': ZH_C}
    for nm, key_n, en in (('D-p3(健康)', 'p3', EN_D), ('E-p10(健康)', 'p10', EN_E)):
        txt, u, dt, err = ask(base, key, PLAIN_PROMPT, en)
        if err:
            print("  [%s] 底稿失败 %s" % (nm, err))
            continue
        drafts[nm] = txt
        print("  [%s] 快速版底稿 %.1fs: %s" % (nm, dt, txt.replace("\n", " ")[:100]))
    print()

    items = [
        ('A-p6(丢61×7)', EN_A, ok_A, '数字 61 × 7 回来'),
        ('B-p4(留英文)', EN_B, ok_translated, '整句译成中文'),
        ('C-p11(留英文)', EN_C, ok_translated, '整句译成中文'),
        ('D-p3(健康)', EN_D, None, '不被无谓改写'),
        ('E-p10(健康)', EN_E, None, '不被无谓改写'),
    ]

    rows = []
    for arm in ('fresh', 'revise_full'):
        print("#" * 78)
        print("# arm = %s" % arm)
        for nm, en, judge, label in items:
            draft = drafts.get(nm)
            if draft is None:
                continue
            if arm == 'fresh':
                txt, u, dt, err = ask(base, key, DEEP_PROMPT, en)
            else:
                txt, u, dt, err = ask(
                    base, key, REVISE_FULL_PROMPT,
                    "【英文原文】\n%s\n\n【已有中文译文】\n%s" % (en, draft))
            if err:
                print("  [%s] ERROR %s" % (nm, err))
                continue
            sim = difflib.SequenceMatcher(None, draft, txt).ratio()
            flag = ''
            if judge:
                flag = ('✅ ' if judge(txt) else '❌ ') + label
            else:
                flag = '与底稿相似度 %.0f%%' % (sim * 100)
            u = u or {}
            rows.append((arm, nm, dt, u.get('prompt_tokens') or 0,
                         u.get('completion_tokens') or 0, flag))
            print("  [%s] %.1fs  prompt=%d out=%d  %s"
                  % (nm, dt, u.get('prompt_tokens') or 0, u.get('completion_tokens') or 0, flag))
            print("       " + txt.replace("\n", " ")[:140])
        print()

    print("=" * 78)
    print("%-12s %-16s %8s %9s %9s  %s" % ("arm", "样本", "耗时", "prompt", "out", "结果"))
    for r in rows:
        print("%-12s %-16s %7.1fs %9d %9d  %s" % (r[0], r[1], r[2], r[3], r[4], r[5]))
    print()
    for arm in ('fresh', 'revise_full'):
        rs = [r for r in rows if r[0] == arm]
        if rs:
            print("%-12s 合计 %5.1fs  prompt=%d  out=%d"
                  % (arm, sum(r[2] for r in rs), sum(r[3] for r in rs), sum(r[4] for r in rs)))


if __name__ == '__main__':
    main()
