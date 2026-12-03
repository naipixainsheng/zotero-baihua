# -*- coding: utf-8 -*-
"""用 Zotero pdf2zh 插件里配置的 LLM 网关跑 pdf2zh_next CLI 翻译。

用法： python run_translate.py job.json [--prefs <prefs.js>]
job.json = {"src":..., "out_dir":..., "pages":"2-3"(可选), "mode":"fast"|"deep"(默认 fast),
            "model":..., "lang_in":"en", "lang_out":"zh-CN",
            "no_dual":true, "no_mono":false, "thread":4, "qps":8,
            "glossary":..., "table_text":false, "temperature":null,
            "reasoning_effort":null, "system_prompt":...,
            "base_url":..., "api_key":...}   # 可选：绕过 prefs.js 直接指定网关
                # base_url 命中 PAID_HOSTS（计费网关）时必须另加 "i_agree_to_pay": true，
                # 否则拒绝执行 —— 见 gateway() 的说明，这是「扣费必须先问用户」的拦截点。
不修改插件的 config.toml（--disable-config-auto-save + 全部参数走命令行）。

两个档位（用户要求：深度版与省钱快速版并存，按需选）
  fast  省钱快速版 —— 沿用旧行为：deepseek-v4.1-flash-1017，qps 8 / 4 线程，不加自定义提示词。
  deep  深度版     —— deepseek-v4.1-flash-1017 + 学术论文翻译 system prompt + 表内文字翻译
                      + 低温，qps 8 / 4 线程；**不**跑自动术语抽取（省掉一整遍术语翻译）。
                      深度体现在流程（翻译质检返工 / 深度精读 / 重挂锚点 / 批判式详解页），
                      不是靠模型更贵更慢。首轮用 pro+high+术语抽取实测 2925s/12 页，本档位目标 ~20 分钟。

日程建议：先 fast 出一版看结构，需要精读的那篇用 deep。

退出码（全仓统一）：0 全好 / 1 有需人工处理的项 / 2 用法或输入错误 / 3 写了产物但有确定性缺陷。
"""
import argparse, json, os, re, sys
from pathlib import Path

import util

util.fix_console()

WORK = Path(__file__).resolve().parent

# 深度版的翻译系统提示词。pdf2zh 的 --custom-system-prompt 是**整体替换**系统提示词，
# 所以必须自己声明「我是翻译引擎」，并复述 pdf2zh 依赖的输出约定（只回译文）。
DEEP_PROMPT = (
    "You are a professional academic translation engine. Translate the given "
    "English technical paper text into Simplified Chinese. "
    "Rules: (1) keep terminology consistent with standard usage in computational "
    "mechanics and machine learning; (2) preserve ALL mathematical symbols, formulas, "
    "variable names, superscripts/subscripts, units, numbers, citation markers and "
    "figure/table numbers exactly as they are - never drop, renumber or replace a "
    "number with a placeholder; (3) never emit markup tags such as <m>, <n>, <b>, <i>; "
    "(4) split long English sentences the way Chinese academic writing does, but do not "
    "add or omit information and do not add explanations; (5) keep the original paragraph "
    "structure. Output only the translation."
)

MODES = {
    # fast 也显式写死模型：原来 model=None 会在下面回退到 prefs 里 activate:true 那条的
    # model 字段，插件一换激活项就换模型，与 SKILL.md 写死的 deepseek-v4.1-flash-1017 不符。
    'fast': dict(model='deepseek-v4.1-flash-1017', qps=8, workers=4, table_text=False,
                 save_glossary=False, prompt=None, reasoning=None, temperature=None),
    # 深度档 v2（2026-11-22 实测后调整）：换回 flash、关掉术语抽取、放开并发、思考降到 low。
    # 依据：① 数字保真来自 DEEP_PROMPT 而不是 pro（flash+该提示词同样保住 61×7）；
    #      ② pro 单段耗时约为 flash 的 1.6 倍；③ --save-auto-extracted-glossary 会多跑一遍
    #      术语翻译（首轮实测占 39% tokens），而我们已有 deepnote.py 的 glossary；
    #      ④ reasoning=high 让 flash 多吐 ~30% tokens 且译法并无改善。
    # 需要极致质量时仍可用 job 覆盖： {"mode":"deep","model":"deepseek-v4-pro","reasoning":"high"}
    'deep': dict(model='deepseek-v4.1-flash-1017', qps=8, workers=4, table_text=True,
                 save_glossary=False, prompt=DEEP_PROMPT, reasoning='low', temperature=0.2),
}

PREFS_MARK = 'extensions.zotero.pdf2zh.llmApis'


def find_prefs(explicit=None):
    """定位 Zotero 的 prefs.js。

    默认在 PROFILES 目录下自动找「prefs.js 里含 extensions.zotero.pdf2zh.llmApis」的那个
    profile（原来硬编码某个 profile 名，换 profile 就找不到）；多个命中取最新的并警告。
    """
    if explicit:
        p = Path(explicit)
        if not p.exists():
            util.die(f'--prefs 指定的 prefs.js 不存在：{p}')
        return p
    appdata = os.environ.get('APPDATA')
    if not appdata:
        util.die('环境变量 APPDATA 不存在（非 Windows？），请用 --prefs <prefs.js 路径> 指定')
    prof = Path(appdata) / 'Zotero' / 'Zotero' / 'Profiles'
    if not prof.is_dir():
        util.die(f'找不到 Zotero Profiles 目录：{prof}（可用 --prefs 指定 prefs.js）')
    hits = []
    for p in sorted(prof.glob('*/prefs.js')):
        try:
            if PREFS_MARK in p.read_text(encoding='utf-8', errors='ignore'):
                hits.append(p)
        except OSError:
            continue
    if not hits:
        util.die(f'{prof} 下没有含 {PREFS_MARK} 的 prefs.js（可用 --prefs 指定）')
    if len(hits) > 1:
        hits.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        util.warn('多个 profile 都含 pdf2zh.llmApis：'
                  + '；'.join(str(h) for h in hits) + f'，用最新的 {hits[0]}')
    return hits[0]


# 会从用户自己的账户里按量扣钱的网关。job 级覆盖一旦指向这些域名，必须在 job 里显式写
# "i_agree_to_pay": true 才放行 —— 这是「涉及扣费必须先问用户、经同意才用」的唯一技术
# 保障：走 prefs.js 那条路时是用户自己在插件里点的同意，而 job 覆盖这条路不经过 any 人工
# 确认，等于任何会话/子 agent/定时任务拿到 job 文件就能直接花钱。要加新的计费网关就加这里。
PAID_HOSTS = ('api.deepseek.com', 'api.ginka.asia')


def gateway(prefs, job=None):
    """取 LLM 网关（apiUrl / apiKey）。

    优先级：job 里的 base_url/api_key 覆盖 > Zotero 插件 prefs 里 activate:true 那条。
    job 级覆盖是为了「插件里配的网关当前网络不可达、但用户手上有另一个可用的 key」时
    不改用户的 prefs.js 也能跑（例如自建/单位内网的网关，外面连不上就超时）。

    指向 PAID_HOSTS 时要求 job 里带 "i_agree_to_pay": true，否则拒绝执行（退出码 2）。
    """
    job = job or {}
    if job.get('base_url') or job.get('api_key'):
        base = job.get('base_url') or ''
        key = job.get('api_key') or ''
        if not base or not key:
            util.die('job 里覆盖网关时 base_url 与 api_key 必须同时给出')
        paid = [h for h in PAID_HOSTS if h in base.lower()]
        if paid and job.get('i_agree_to_pay') is not True:
            util.die(f'网关 {base} 是按量计费的（命中 {", ".join(paid)}），'
                     'job 里没有 "i_agree_to_pay": true，拒绝执行。\n'
                     '  做法：先把页数/预计 token/预计花费报给用户，用户明确同意后，\n'
                     '        再手工往 job 里加 "i_agree_to_pay": true 重跑。\n'
                     '  想省这笔钱：删掉 job 里的 base_url/api_key，改走用户在 Zotero '
                     '插件里自己配的网关。')
        if paid:
            print(f'[run_translate] 注意：{base} 为计费网关，job 里已声明 i_agree_to_pay')
        print(f'[run_translate] 网关由 job 覆盖：{base}（未读取 prefs.js 里的接口）')
        return {'apiUrl': base, 'apiKey': key, 'model': job.get('gateway_model')}
    txt = Path(prefs).read_text(encoding='utf-8', errors='ignore')
    m = re.search(r'extensions\.zotero\.pdf2zh\.llmApis"\s*,\s*"((?:[^"\\]|\\.)*)"', txt)
    if not m:
        raise SystemExit('在 prefs.js 里找不到 extensions.zotero.pdf2zh.llmApis')
    apis = json.loads('"' + m.group(1) + '"')      # JS 转义串 → 真实 JSON
    apis = json.loads(apis) if isinstance(apis, str) else apis
    act = [a for a in apis if a.get('activate')]
    if not act:
        raise SystemExit('插件里没有 activate:true 的 LLM 接口')
    return act[0]


def load_job(job_path):
    """读 job.json；坏 JSON / 空文件 / 缺必填键都给中文提示并 exit 2。"""
    p = Path(job_path)
    try:
        raw = p.read_text(encoding='utf-8')
    except OSError as e:
        util.die(f'读不到 job 文件：{p}（{e.strerror or e}）')
    except UnicodeDecodeError as e:
        util.die(f'job 文件不是 UTF-8 文本：{p}（{e}）')
    if not raw.strip():
        util.die(f'job 文件是空的：{p}')
    try:
        job = json.loads(raw)
    except ValueError as e:
        util.die(f'job 文件不是合法 JSON：{p}（{e}）')
    if not isinstance(job, dict):
        util.die(f'job 文件顶层必须是 JSON 对象：{p}')
    for k in ('src', 'out_dir'):
        if not job.get(k):
            util.die(f'job 缺少必填键 "{k}"：{p}')
    util.need_file(job['src'], 'job 里的 src 源 PDF 文件')
    return job


def find_glossary(job, src):
    """显式给出就用显式的（不存在直接报错）；否则找 work\\glossary_<stem>.csv。"""
    if job.get('glossary'):
        p = Path(job['glossary'])
        if not p.exists():
            util.die(f'glossary 术语表文件不存在：{p}（显式指定了就必须存在）')
        return p
    stem = Path(src).stem
    for cand in (WORK / f'glossary_{stem}.csv',
                 WORK / f'glossary_{stem.split(".")[0]}.csv'):
        if cand.exists():
            print(f'[run_translate] 自动使用术语表 {cand}')
            return cand
    return None


def src_page_count(path):
    """尽力数源 PDF 页数（pipeline.py 用 pymupdf，这里同样优先 pymupdf → fitz → pypdf）。

    只为了把「页码超出源文件范围」在 CLI 层就拦住（如 20 页的文档写 pages="1-30"）；
    一个库都装不上 / PDF 打不开就返回 None，跳过越界校验，不影响正常翻译。
    """
    for mod in ('pymupdf', 'fitz'):
        try:
            d = __import__(mod).open(str(path))
        except ImportError:
            continue            # 这个库没装，换下一个
        except Exception:
            break               # 库装了但这份 PDF 读不了；别再碰 fitz（新版会打印弃用警告）
        try:
            return d.page_count or None
        finally:
            d.close()
    try:
        from pypdf import PdfReader
        return len(PdfReader(str(path)).pages) or None
    except Exception:
        return None


def pages_arg(pages):
    """[1,2,3,5] -> '1-3,5'：把 util.parse_pages 的规范化结果拼回页码串。"""
    out, i = [], 0
    while i < len(pages):
        j = i
        while j + 1 < len(pages) and pages[j + 1] == pages[j] + 1:
            j += 1
        out.append(str(pages[i]) if j == i else f'{pages[i]}-{pages[j]}')
        i = j + 1
    return ','.join(out)


def main(job_path, prefs=None):
    job = load_job(job_path)
    # 页码先在 CLI 层校验（util.parse_pages 对「3-1」「1..3」「超出源文件范围」都直接中文
    # 报错退出；页数取不到时只做语法/顺序校验），透传的是规范化后的串，
    # 不再把用户原串丢给 pdf2zh_next 让它抛异常。
    pages = (util.parse_pages(job['pages'], src_page_count(job['src']))
             if job.get('pages') else [])
    api = gateway(None if (job.get('base_url') or job.get('api_key')) else find_prefs(prefs),
                  job)
    mode = job.get('mode', 'fast')
    if mode not in MODES:
        util.die(f'未知 mode: {mode}（可选 {" / ".join(MODES)}）')
    m = MODES[mode]
    pick = lambda k: job[k] if job.get(k) is not None else m[k]   # noqa: E731

    model = pick('model') or api.get('model') or 'deepseek-v4.1-flash-1017'
    out_dir = Path(job['out_dir'])
    out_dir.mkdir(parents=True, exist_ok=True)

    argv = ['pdf2zh_next', job['src'],
            '--openai',
            '--openai-model', model,
            '--openai-base-url', api['apiUrl'],
            '--lang-in', job.get('lang_in', 'en'),
            '--lang-out', job.get('lang_out', 'zh-CN'),
            '--output', str(out_dir),
            '--watermark-output-mode', 'no_watermark',
            '--disable-config-auto-save',
            '--skip-scanned-detection',
            '--qps', str(pick('qps')),
            '--pool-max-workers', str(pick('workers')),
            ]
    if pages:
        argv += ['--pages', pages_arg(pages)]
    if job.get('no_dual', True):
        argv += ['--no-dual']
    if job.get('no_mono', False):
        argv += ['--no-mono']

    # ---- 深度版专属：更强提示词 / 术语表 / 术语留存 / 思考强度 / 温度 ----
    # job 里的键名是 system_prompt（见本文件顶部用法），mode 默认里叫 prompt；
    # 原来只读 prompt，写 "system_prompt" 会被静默忽略，这里两个都认。
    prompt = pick('prompt') or job.get('system_prompt')
    if prompt:
        argv += ['--custom-system-prompt', prompt]
    gloss = find_glossary(job, job['src'])
    if gloss:
        argv += ['--glossaries', str(gloss)]
    if pick('save_glossary'):
        argv += ['--save-auto-extracted-glossary']
    else:
        # 自动术语抽取会额外跑一整遍「术语翻译」（首轮实测占 36% tokens / ~30% 时间），
        # 而我们用 deepnote.py 生成的 glossary_<stem>.csv 已覆盖同一批术语。
        argv += ['--no-auto-extract-glossary']
    if pick('reasoning'):
        argv += ['--openai-reasoning-effort', str(pick('reasoning'))]
    if pick('temperature') is not None:
        argv += ['--openai-temperature', str(pick('temperature'))]
    if pick('table_text'):
        argv += ['--translate-table-text']

    print(f'[run_translate] mode = {mode} | model = {model} | base = {api["apiUrl"]}')
    print(f'[run_translate] pages = {pages_arg(pages) if pages else "ALL"} | qps = {pick("qps")} | '
          f'workers = {pick("workers")} | reasoning = {pick("reasoning")} | '
          f'temp = {pick("temperature")}')
    print(f'[run_translate] glossary = {gloss or "（无）"} | table_text = {pick("table_text")} | '
          f'save_glossary = {pick("save_glossary")} | system_prompt = {"自定义" if prompt else "默认"}')
    print(f'[run_translate] out  = {out_dir}')
    # key 走环境变量，不再作为 --openai-api-key 命令行参数暴露在本机进程列表/日志里。
    # 依据 pdf2zh_next/config/main.py:303-315 parse_env_vars：前缀 PDF2ZH_ + 字段名大写，
    # 即 PDF2ZH_OPENAI_API_KEY；优先级 CLI > env，所以这里必须去掉命令行里的 key 才会生效。
    os.environ['PDF2ZH_OPENAI_API_KEY'] = api['apiKey']
    sys.argv = argv
    from pdf2zh_next.main import cli
    try:
        cli()
    except SystemExit as e:
        code = e.code
        if isinstance(code, int) and code != 0:
            util.die(f'pdf2zh_next 异常退出（code={code}），翻译未完成', code)
        if code not in (0, None):
            util.die(f'pdf2zh_next 异常退出（code={code!r}），翻译未完成', 2)
    pdfs = sorted(out_dir.glob('*.pdf'))
    if not pdfs:
        util.die(f'pdf2zh_next 跑完了但 {out_dir} 里没有任何 .pdf 产物', 3)
    print('[run_translate] done ->', sorted(p.name for p in out_dir.iterdir()))


if __name__ == '__main__':
    ap = argparse.ArgumentParser(
        description='用 Zotero pdf2zh 插件配置的 LLM 网关跑 pdf2zh_next 翻译',
        usage='python run_translate.py job.json [--prefs <Zotero prefs.js>]')
    ap.add_argument('job', help='job JSON 路径')
    ap.add_argument('--prefs', default=None,
                    help='Zotero prefs.js 路径（默认在 PROFILES 下自动找含 pdf2zh.llmApis 的 profile）')
    a = ap.parse_args()
    main(a.job, a.prefs)
