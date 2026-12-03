# -*- coding: utf-8 -*-
r"""把成品 PDF 作为附件挂到 Zotero 指定条目下（走 Zotero 本地 API 的三阶段上传）。

用法:
    python attach_zotero.py <父条目key> <要挂的PDF> <附件标题> [已存在的附件key] [--reset]
若给了第 4 个参数，则复用该空附件条目，不再新建。
--reset：改名时不再 PATCH，而是「DELETE 旧附件条目 → 不带第 4 个参数新建」——
         PATCH title/filename 会让 Zotero 清空 md5/filesize，之后上传退化成
         If-None-Match: * → 必然 412（SKILL.md §8「改附件标题的坑」）。412 时本
         脚本也会打印可直接复制执行的 curl.exe 处置命令。

授权：先在 Zotero 弹框点「始终允许」，key 缓存在脚本同目录的 zotero_auth.json；
      没有缓存时会自动 POST /api/local/authorize 触发弹框（需要在 Zotero 里点一下）。

退出码（全仓统一）：0 全好 / 1 有需人工处理的项（如 412 等用户按提示重建）/
                    2 用法或输入错误 / 3 写了产物但服务器上不是本地这一份。

协议依据 Zotero 源码 chrome/content/zotero/xpcom/server/server_localAPI.js:
  阶段1 authorizeUpload (2391-2534): POST /items/<key>/file  + If-None-Match: *
        表单参数 md5/filename/filesize/mtime(毫秒)/contentType -> 200 {url, uploadKey}
  阶段2 UploadReceiver  (1284-1366): POST <url> 原始字节体 -> 201（校验 md5）
  阶段3 registerUpload  (2544-2595): POST /items/<key>/file  + If-None-Match: *
        表单参数 upload=<uploadKey> -> 204（文件移入 storage 并登记）
注意：阶段1/3 必须 application/x-www-form-urlencoded，发 JSON 会报 "MD5 hash not provided"。
"""
import hashlib, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

BASE = 'http://127.0.0.1:23119/api/users/0'
# 缓存文件跟脚本放一起（原来硬编码 F:\...\work\，换目录/换机器就失效）
AUTH = Path(__file__).resolve().parent / 'zotero_auth.json'
SERVER_ID = os.environ.get('ZOTERO_SERVER_ID', '')
sys.stdout.reconfigure(encoding='utf-8')

USAGE = ('用法: python attach_zotero.py <父条目key> <要挂的PDF> <附件标题> '
         '[已存在的附件key] [--reset]')


def die_no_zotero(e):
    """Zotero 没启动时 urllib 会甩裸 URLError（WinError 10061 目标计算机积极拒绝），
    用户会以为是脚本坏了；这里统一给中文提示并按「用法/环境错误」退出 2。"""
    print(f'错误：连不上 Zotero 本地 API（127.0.0.1:23119），请先启动 Zotero 再重试。'
          f'（{e}）', file=sys.stderr)
    sys.exit(2)


def api_key():
    if AUTH.exists():
        raw = AUTH.read_text('utf-8', errors='replace').strip()
        try:
            k = (json.loads(raw) or {}).get('key') if raw else None
        except (ValueError, AttributeError) as e:
            # 坏 JSON / 空文件：给中文提示，不再裸 JSONDecodeError
            print(f'错误：授权缓存不是合法 JSON：{AUTH}（{e}）。'
                  f'请删除该文件后重跑，Zotero 会重新弹框授权。', file=sys.stderr)
            sys.exit(2)
        if k:
            return k
        print(f'警告：授权缓存里没有 key：{AUTH}，重新请求授权…', file=sys.stderr)
    print('没有缓存的 API key，正在请求授权（请在 Zotero 弹框里点「始终允许」）…')
    body = urllib.parse.urlencode({'remember': 'true'}).encode()
    req = urllib.request.Request('http://127.0.0.1:23119/api/local/authorize', data=body,
                                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                                method='POST')
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            res = json.load(r)
    except urllib.error.URLError as e:
        die_no_zotero(e)
    AUTH.parent.mkdir(parents=True, exist_ok=True)
    AUTH.write_text(json.dumps(res, ensure_ascii=False, indent=2), 'utf-8')
    print('  已获得 key 并缓存。')
    return res['key']


KEY = None


def call(method, url, data=None, headers=None, raw=False):
    h = {'Zotero-API-Key': KEY, 'Zotero-Server-ID': SERVER_ID}
    h.update(headers or {})
    if isinstance(data, str):
        data = data.encode('utf-8')
    r = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=600) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()
    except urllib.error.URLError as e:
        die_no_zotero(e)


def safe_name(s):
    """标题 → 附件文件名主体。

    Windows 除了 \\/:*?"<>| 之外，也不允许**结尾**是点或空格
    （'Gu 2022.' / 'Gu 2022 ' 都会让 Zotero 写文件失败），这里一并去掉。
    """
    s = re.sub(r'[\\/:*?"<>|]', ' - ', str(s))
    s = re.sub(r'\s+', ' ', s).strip()
    s = s.rstrip('. ')
    return s or 'attachment'


def form(d):
    return urllib.parse.urlencode(d)


def show(tag, st, body):
    txt = body.decode('utf-8', 'replace').strip()[:400]
    print(f'{tag} -> HTTP {st}' + (f'  {txt}' if txt else ''))


# ---------------------------------------------------------------- curl 提示
def _dq(s):
    return '"' + str(s).replace('"', r'\"') + '"'


def curl_delete_cmd(key, version=None):
    parts = ['curl.exe', '-X', 'DELETE',
             f'-H "Zotero-API-Key: {KEY}"',
             f'-H "Zotero-Server-ID: {SERVER_ID}"']
    if version:
        parts.append(f'-H "If-Unmodified-Since-Version: {version}"')
    parts.append(f'"{BASE}/items/{key}"')
    return ' '.join(parts)


def curl_create_cmd(parent, title, fname):
    item = json.dumps([{"itemType": "attachment", "linkMode": "imported_file",
                        "parentItem": parent, "title": title, "filename": fname,
                        "contentType": "application/pdf"}], ensure_ascii=False)
    return ' '.join(['curl.exe', '-X', 'POST',
                     f'-H "Zotero-API-Key: {KEY}"',
                     f'-H "Zotero-Server-ID: {SERVER_ID}"',
                     '-H "Content-Type: application/json"',
                     '-d', _dq(item), f'"{BASE}/items"'])


# ---------------------------------------------------------------- 条目操作
def create_attachment(parent, title, fname):
    """不带第 4 个参数：新建附件条目（标题/文件名一次到位）。"""
    item = {"itemType": "attachment", "linkMode": "imported_file", "parentItem": parent,
            "title": title, "filename": fname, "contentType": "application/pdf"}
    st, _, body = call('POST', BASE + '/items', json.dumps([item]),
                       {'Content-Type': 'application/json'})
    show('[0] 建附件条目', st, body)
    if st not in (200, 201):
        return None
    key = json.loads(body)['successful']['0']['key']
    print('    附件 key =', key)
    return key


def delete_attachment(key, version=None):
    h = {'If-Unmodified-Since-Version': str(version)} if version else {}
    st, _, body = call('DELETE', f'{BASE}/items/{key}', headers=h)
    show('[0r] 删除旧附件条目', st, body)
    return st in (200, 204)


def rebuild_attachment(parent, title, fname, old_key, version):
    """SKILL.md §8 的处置：DELETE 旧附件条目 → 不带第 4 个参数新建。"""
    print(f'[0r] DELETE {old_key} → 新建附件条目（绕开改名导致的 md5 清空）')
    if not delete_attachment(old_key, version):
        print('错误：删除旧附件条目失败，未做进一步改动。', file=sys.stderr)
        return None
    return create_attachment(parent, title, fname)


def verify_file(key, md5, size, fname):
    """P24：核验阶段真比对本地 md5/filesize，而不是只看 HTTP 成功。"""
    st, _, body = call('GET', f'{BASE}/items/{key}')
    if st != 200:
        print(f'错误：核验失败，GET 附件条目 HTTP {st}', file=sys.stderr)
        return False
    d = json.loads(body)['data']
    srv_md5 = d.get('md5') or ''
    srv_size = d.get('filesize')
    print(f'[4] 核验: filename={d.get("filename")}  md5={srv_md5 or "(空)"}  '
          f'filesize={srv_size}  linkMode={d.get("linkMode")}')
    print(f'    本地: filename={fname}  md5={md5}  filesize={size}')
    if srv_md5 != md5:
        print(f'错误：服务器上的附件不是本地这一份（服务器上是旧版）：本地 md5={md5} / '
              f'{size}B，服务器 md5={srv_md5 or "(空)"} / {srv_size}B。', file=sys.stderr)
        return False
    # 本机 Zotero 10.0.x 的本地 API 对**所有** attachment 都返回 filesize=null（34/34 实测），
    # 拿它跟本地比会恒定误报「服务器上是旧版」并 exit 3。md5 一致已足以证明是同一份；
    # filesize 仅在服务器真给了数值时才比对。
    if srv_size not in (None, '', 0) and str(srv_size) != str(size):
        print(f'错误：md5 一致但 filesize 不符：本地 {size}B，服务器 {srv_size}B。',
              file=sys.stderr)
        return False
    if srv_size in (None, '', 0):
        print('    （服务器未回报 filesize，以 md5 为准；本地字节数 %d）' % size)
    return True


def upload(key, data, md5, fname, cond):
    """三阶段上传。返回 (最终 HTTP 码, 是否成功走完上传/登记)。412 单独返回给调用方处置。"""
    # --- 1) authorize：拿上传凭据
    params = {'md5': md5, 'filename': fname, 'filesize': str(len(data)),
              'mtime': str(int(time.time() * 1000)), 'contentType': 'application/pdf'}
    h1 = {'Content-Type': 'application/x-www-form-urlencoded'}
    h1.update(cond)
    st, _, body = call('POST', f'{BASE}/items/{key}/file', form(params), h1)
    show('[1] authorize', st, body)
    if st == 412:
        return 412, False
    if st != 200:
        return st, False
    up = json.loads(body)
    if up.get('exists') == 1:
        print('    服务器已有同一文件，无需上传（下面仍会核对 md5/filesize）。')
        return 200, True
    url, upload_key = up['url'], up['uploadKey']
    print(f'    uploadKey = {upload_key}')

    # --- 2) 发原始字节
    st, _, body = call('POST', url, data, {'Content-Type': 'application/pdf'})
    show('[2] 上传字节', st, body)
    if st != 201:
        return st, False

    # --- 3) register：登记入库
    h3 = {'Content-Type': 'application/x-www-form-urlencoded'}
    h3.update(cond)
    st, _, body = call('POST', f'{BASE}/items/{key}/file', form({'upload': upload_key}), h3)
    show('[3] register', st, body)
    if st != 204:
        return st, False
    return 204, True


def main(parent, pdf, title, existing=None, reset=False):
    global KEY
    KEY = api_key()
    pdf = Path(pdf)
    if not pdf.exists():
        print(f'错误：要挂的 PDF 不存在：{pdf}', file=sys.stderr)
        return 2
    data = pdf.read_bytes()
    md5 = hashlib.md5(data).hexdigest()
    fname = safe_name(title) + '.pdf'
    print(f'父条目: {parent}')
    print(f'文件  : {pdf.name}  {len(data)/1048576:.2f} MB  md5={md5}')

    # --- 0) 附件条目：复用（必要时改名/重建）或新建
    key, version = None, None
    if existing:
        key = existing.strip()
        print(f'[0] 复用附件条目 {key}')
        st, _, body = call('GET', f'{BASE}/items/{key}')
        if st == 200:
            info = json.loads(body)
            d, version = info['data'], info.get('version')
            need_rename = d.get('title') != title or d.get('filename') != fname
            if need_rename and reset:
                key = rebuild_attachment(parent, title, fname, key, version)
                if key is None:
                    return 1
            elif need_rename:
                st2, _, _ = call('PATCH', f'{BASE}/items/{key}',
                                 json.dumps({'title': title, 'filename': fname}),
                                 {'Content-Type': 'application/json',
                                  'If-Unmodified-Since-Version': str(info['version'])})
                print(f'[0a] 改名: {d.get("title")} -> {title}  (HTTP {st2})')
        else:
            show('[0] GET 附件条目', st, body)
    else:
        key = create_attachment(parent, title, fname)
        if key is None:
            return 1

    # --- 0b) 该附件条目若已有文件，替换时必须带 If-Match: "<现有 md5>"
    #          （只带 If-None-Match: * 会 412 "file exists"）
    st, _, body = call('GET', f'{BASE}/items/{key}')
    cur_md5, version = '', None
    if st == 200:
        info = json.loads(body)
        cur_md5 = info['data'].get('md5') or ''
        version = info.get('version')
    cond = {'If-Match': f'"{cur_md5}"'} if cur_md5 else {'If-None-Match': '*'}
    print(f'[0b] 现有文件 md5 = {cur_md5 or "(空)"} → 条件头 {cond}')

    st_code, ok = upload(key, data, md5, fname, cond)

    # --- P07：412 = 改名后 md5 被清空，上传退化成 If-None-Match: * 。给可复制的 curl 处置。
    if st_code == 412:
        print(f'错误：HTTP 412 —— 附件 {key} 的 md5 被改名清空后上传退化为 '
              f'If-None-Match: * ，服务器认为文件已存在。', file=sys.stderr)
        print('按 SKILL.md §8，正确处置是「删掉附件条目、再不带第 4 个参数新建一个」。'
              '可直接复制执行：', file=sys.stderr)
        print('  ' + curl_delete_cmd(key, version), file=sys.stderr)
        print('  ' + curl_create_cmd(parent, title, fname), file=sys.stderr)
        print(f'或者让本脚本一次做完（DELETE → 新建 → 重传）：'
              f'python attach_zotero.py {parent} "{pdf}" "{title}" --reset', file=sys.stderr)
        if not reset:
            return 1
        key = rebuild_attachment(parent, title, fname, key, version)
        if key is None:
            return 1
        cond = {'If-None-Match': '*'}
        print(f'[0b] 新条目没有文件 → 条件头 {cond}')
        st_code, ok = upload(key, data, md5, fname, cond)
        if st_code == 412:
            print('错误：重建后上传仍然 412，请按上面的 curl 命令手工处理。', file=sys.stderr)
            return 1
    if not ok:
        print(f'错误：上传流程未完成（HTTP {st_code}）。', file=sys.stderr)
        return 1

    # --- 4) 核验：本地 md5/filesize 必须与服务器一致
    if not verify_file(key, md5, len(data), fname):
        return 3
    print(f'\n完成：附件 {key} 已挂到 {parent}。')
    return 0


if __name__ == '__main__':
    args = sys.argv[1:]
    if not args:
        print(USAGE, file=sys.stderr)
        sys.exit(2)
    if args[0] in ('-h', '--help'):
        print(USAGE)
        sys.exit(0)
    reset = '--reset' in args
    pos = [a for a in args if a != '--reset']
    if len(pos) < 3 or len(pos) > 4:
        print(USAGE, file=sys.stderr)
        sys.exit(2)
    sys.exit(main(pos[0], pos[1], pos[2], pos[3] if len(pos) > 3 else None, reset))
