# -*- coding: utf-8 -*-
"""对比 deepseek-v4-pro 与 deepseek-v4.1-flash-1017 在真实论文段落上的速度/质量。
用与深度档完全相同的 system prompt 与温度，单段翻译，串行计时。
用法： python _bench_models.py
"""
import json, sys, time, urllib.error, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_translate import gateway, DEEP_PROMPT  # noqa: E402

# 三段真实原文：① 快版翻丢数字的那句 ② 公式密集的方法句 ③ 结论里的长句
SAMPLES = [
    ("p6-丢数字句",
     "In the following simulations, the collocation points are selected on a 61 x 7 "
     "rectangular grid, regardless of the thickness of the plate. It can be observed that "
     "the present method achieves high accuracy even when the length-to-thickness ratio "
     "reaches 10-8."),
    ("p3-公式密集句",
     "The loss function consists of three terms corresponding to the underlying PDE, the "
     "Dirichlet and Neumann boundary conditions, respectively. These three sets of "
     "training/config points are sampled independently, and the weighting coefficients "
     "lambda_u and lambda_q are updated adaptively by gradient normalization."),
    ("p10-结论长句",
     "The proposed method requires no mesh generation and remains accurate for extremely "
     "thin coatings whose thickness is nine orders of magnitude smaller than the substrate, "
     "which is far beyond the aspect-ratio limit of conventional finite elements."),
]

CASES = [
    ("flash", "deepseek-v4.1-flash-1017", "high"),
    ("flash/low", "deepseek-v4.1-flash-1017", None),
    ("pro", "deepseek-v4-pro", "high"),
    ("pro/low", "deepseek-v4-pro", None),
]


def call(base, key, model, text, reasoning):
    body = {
        "model": model,
        "temperature": 0.2,
        "messages": [{"role": "system", "content": DEEP_PROMPT},
                     {"role": "user", "content": text}],
        "max_tokens": 2048,
    }
    if reasoning:
        body["reasoning_effort"] = reasoning
    req = urllib.request.Request(
        base.rstrip('/') + "/chat/completions",
        data=json.dumps(body).encode('utf-8'),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    t0 = time.time()
    try:
        d = json.load(urllib.request.urlopen(req, timeout=300))
    except urllib.error.HTTPError as e:
        return None, time.time() - t0, "HTTP %s %s" % (e.code, e.read()[:200].decode('utf-8', 'replace'))
    except Exception as e:
        return None, time.time() - t0, repr(e)[:200]
    dt = time.time() - t0
    txt = d.get('choices', [{}])[0].get('message', {}).get('content', '')
    u = d.get('usage', {}) or {}
    return (txt, u), dt, None


def main():
    api = gateway()
    base, key = api['apiUrl'], api['apiKey']
    print("gateway =", base)
    for label, model, reasoning in CASES:
        print("\n" + "=" * 70)
        print("### %s  (model=%s, reasoning=%s)" % (label, model, reasoning))
        for name, src in SAMPLES:
            res, dt, err = call(base, key, model, src, reasoning)
            if err:
                print("  [%s] %.1fs  ERROR %s" % (name, dt, err))
                continue
            txt, u = res
            has = "61 x 7" in txt or "61 × 7" in txt
            print("  [%s] %.1fs  tok in/out=%s/%s  保住61x7=%s"
                  % (name, dt, u.get('prompt_tokens'), u.get('completion_tokens'), has))
            print("      " + txt.replace("\n", " ")[:150])


if __name__ == '__main__':
    main()
