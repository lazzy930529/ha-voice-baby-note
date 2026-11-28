"""飞书应用在多维表格上的权限自检。

用法：/usr/local/bin/python3 diag_feishu_perm.py
输出：逐个接口打印 HTTP 状态 / 飞书 code / msg，用来判断缺的是哪一种权限。
"""
import json
import urllib.error
import urllib.request

CFG = json.load(open('/Users/lwpc/ha-baby-test/bridge_config.json'))
APP_ID, APP_SECRET = CFG['app_id'], CFG['app_secret']
BASE, TBL = CFG['base_token'], CFG['table_id']


def call(method, path, data=None, token=None):
    url = path if path.startswith('http') else 'https://open.feishu.cn/open-apis' + path
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={'Content-Type': 'application/json'})
    if token:
        req.add_header('Authorization', f'Bearer {token}')
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            return r.status, json.loads(r.read() or b'{}')
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw or b'{}')
        except Exception:
            return e.code, {'raw': raw[:200].decode('utf-8', 'ignore')}
    except Exception as e:
        return -1, {'err': str(e)}


def main():
    st, r = call('POST', '/auth/v3/tenant_access_token/internal',
                 {'app_id': APP_ID, 'app_secret': APP_SECRET})
    tok = r.get('tenant_access_token')
    print(f'[token ] {st} code={r.get("code")} {r.get("msg","")}')
    if not tok:
        return

    checks = [
        ('读 Base 元信息', 'GET', f'/bitable/v1/apps/{BASE}', None),
        ('读 表列表   ', 'GET', f'/bitable/v1/apps/{BASE}/tables', None),
        ('读 字段列表 ', 'GET', f'/bitable/v1/apps/{BASE}/tables/{TBL}/fields', None),
        ('读 记录(1条)', 'GET', f'/bitable/v1/apps/{BASE}/tables/{TBL}/records?page_size=1', None),
        ('写 新建记录 ', 'POST', f'/bitable/v1/apps/{BASE}/tables/{TBL}/records',
         {'fields': {'类型': '其他', '原话': 'permission probe'}}),
    ]
    for name, m, p, d in checks:
        st, r = call(m, p, d, tok)
        code, msg = r.get('code'), r.get('msg') or r.get('err')
        print(f'[{name}] HTTP {st} code={code} msg={msg}')

    print('\n判读：')
    print(' - 读全 OK、写 403/code=91403 → 应用还是"只读"：需要在 Base 里把应用改成可编辑协作者，')
    print('   并在开放平台给应用加 bitable:app（查看、评论、编辑和管理多维表格）后重新发布版本。')
    print(' - 读也 403 → 应用根本不在该 Base 的协作者里。')


if __name__ == '__main__':
    main()
