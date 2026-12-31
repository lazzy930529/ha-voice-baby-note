#!/usr/bin/env python3
"""假的「小智接入点」：在本地冒充云端，验证 MCP 服务这一侧是否正常。

用法：
    # 终端 1（DRY，不写飞书）
    XZ_DRY=1 XZ_ENDPOINT=ws://127.0.0.1:8765/ python3 xiaozhi_mcp.py
    # 终端 2
    python3 scripts/xiaozhi_mock.py

它会依次发 initialize → tools/list → 一串 tools/call，把 spoken 打出来。
想摸底真实接入点说什么，加 --listen-only（只连不答，打印每一帧原文）。
"""
import json
import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import xiaozhi_ws  # noqa: E402

CASES = [
    ('record_feed', {'amount_ml': 120, 'milk': '配方奶', 'raw_text': '宝宝喝了120'}, '瓶喂 120 配方奶'),
    ('record_feed', {'minutes': 15, 'side': '左', 'raw_text': '亲喂15分钟左边'}, '亲喂 左 15 分钟'),
    ('record_feed', {}, '缺数值 → 应追问'),
    ('record_feed', {'amount_ml': 1200}, '异常数值 → 应拒绝'),
    ('record_pump', {'amount_ml': 100, 'side': '右'}, '吸奶 100 右'),
    ('record_solid', {'food': '米粉'}, '辅食 米粉'),
    ('record_solid', {'water_ml': 50}, '喝水 50'),
    ('record_diaper', {'type': '便便'}, '便便'),
    ('record_sleep', {'action': 'start'}, '入睡'),
    ('record_sleep', {'action': 'end'}, '醒来（DRY 下只看链路）'),
    ('record_spit', {}, '吐奶'),
    ('record_growth', {'type': '体温', 'value': 36.8}, '体温'),
    ('record_growth', {'type': '体重', 'value': 3.38}, '体重'),
    ('query_last', {'kind': '喂奶'}, '上次喂奶'),
    ('query_today', {}, '今日汇总'),
]


def send(ws, mid, method, params=None):
    msg = {'jsonrpc': '2.0', 'id': mid, 'method': method}
    if params is not None:
        msg['params'] = params
    ws.send(json.dumps(msg, ensure_ascii=False))


def wait_reply(ws, mid, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        raw = ws.recv()
        if raw is None:
            raise ConnectionError('服务端关闭了连接')
        msg = json.loads(raw)
        if msg.get('id') == mid:
            return msg
        print('  （收到无关帧）', raw[:120])
    raise TimeoutError('等不到回包 id=%s' % mid)


def spoken_of(msg):
    try:
        txt = msg['result']['content'][0]['text']
        return json.loads(txt)
    except Exception:
        return msg


def main():
    port = 8765
    if '--port' in sys.argv:
        port = int(sys.argv[sys.argv.index('--port') + 1])
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(('127.0.0.1', port))
    srv.listen(1)
    print(f'假接入点已监听 ws://127.0.0.1:{port}/ ，等 xiaozhi_mcp.py 连进来…', flush=True)
    conn, addr = srv.accept()
    print('连上了：', addr, flush=True)
    ws = xiaozhi_ws.WS.accept(conn)

    send(ws, 1, 'initialize', {'protocolVersion': '2025-06-18',
                               'capabilities': {}, 'clientInfo': {'name': 'mock-xiaozhi'}})
    r = wait_reply(ws, 1)
    print('initialize →', json.dumps(r.get('result', r), ensure_ascii=False)[:220], flush=True)
    ws.send(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}))

    send(ws, 2, 'tools/list')
    r = wait_reply(ws, 2)
    names = [t['name'] for t in r['result'].get('tools', [])]
    print('tools/list →', len(names), '个：', ', '.join(names), flush=True)

    ok = 0
    for i, (name, args, tag) in enumerate(CASES, start=3):
        print(f'\n[{i-2}/{len(CASES)}] {tag}', flush=True)
        send(ws, i, 'tools/call', {'name': name, 'arguments': args})
        r = wait_reply(ws, i)
        if 'error' in r:
            print('  ✗ 协议错误', r['error'], flush=True)
            continue
        res = spoken_of(r)
        print('  spoken:', res.get('spoken'), flush=True)
        print('  raw   :', json.dumps(res, ensure_ascii=False)[:200], flush=True)
        ok += 1

    print(f'\n完成 {ok}/{len(CASES)} 条', flush=True)
    ws.close()
    conn.close()
    srv.close()


if __name__ == '__main__':
    main()
