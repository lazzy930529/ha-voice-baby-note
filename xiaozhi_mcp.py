#!/usr/bin/env python3
"""小智 MCP 服务：把小智的工具调用转成本地飞书桥的写入 / 查询。

并行存在于「小爱版」旁边：
- 不改 HA 自动化，小爱那条链路照原样跑
- 不直接写飞书，所有写入仍走 feishu_bridge.py（唯一个写入者、唯一一份缓存）
- 小智自己会说话，所以桥里对应的「小爱播报」会被跳过（见 create() 的 _say）

启动：python3 xiaozhi_mcp.py
试跑：python3 xiaozhi_mcp.py --check
调一个工具：python3 xiaozhi_mcp.py --tool record_feed --args '{"amount_ml":120}'
"""
import datetime as dt
import json
import os
import re
import shutil
import socket
import sys
import threading
import time
import urllib.request

import xiaozhi_ws

def _cfg_path(argv):
    if '--config' in argv:
        i = argv.index('--config')
        if i + 1 < len(argv):
            return os.path.expanduser(argv[i + 1])
    return os.environ.get('BRIDGE_CONFIG') or os.path.expanduser('~/ha-baby-test/bridge_config.json')


CFG_PATH = _cfg_path(sys.argv)
try:
    with open(CFG_PATH) as _f:
        CFG = json.load(_f)
except Exception:
    CFG = {}

XZ = CFG.get('xiaozhi') or {}
BRIDGE = (os.environ.get('XZ_BRIDGE') or XZ.get('bridge') or 'http://127.0.0.1:8735').rstrip('/')
ENDPOINT = os.environ.get('XZ_ENDPOINT') or XZ.get('endpoint') or ''
TOKEN = os.environ.get('XZ_TOKEN') or XZ.get('token') or ''
KEY = (CFG.get('write_key') or '').strip()
DRY = os.environ.get('XZ_DRY') == '1' or bool(XZ.get('dry'))
# 播报通路：xiaozhi=小智自己念（默认）；xiaomi=小智闭嘴，所有回复交给小爱念
SAY_MODE = (os.environ.get('XZ_SAY_MODE') or XZ.get('say_mode') or 'xiaozhi').strip().lower()
if SAY_MODE not in ('xiaozhi', 'xiaomi'):
    SAY_MODE = 'xiaozhi'
SAY_HOURS = (XZ.get('say_hours') or '08:00-21:00')

PROTO = '2025-06-18'


def log(*a):
    # 一律写 stderr：stdout 留给协议（官方 mcp_pipe 走 stdio 转发时，stdout 被 print 污染会直接断掉工具发现）
    print(dt.datetime.now().strftime('%m-%d %H:%M:%S'), *a, file=sys.stderr, flush=True)


# ---------------- 与飞书桥通信 ----------------

def _open(path, data=None, timeout=12):
    url = BRIDGE + path
    req = urllib.request.Request(url, data=None if data is None else json.dumps(data, ensure_ascii=False).encode(),
                                 headers={'Content-Type': 'application/json'})
    if KEY:
        req.add_header('X-Bridge-Key', KEY)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b'{}')


def bridge_get(path):
    return _open(path)


def bridge_post(path, payload, tries=2):
    last = None
    for i in range(tries):
        try:
            return _open(path, payload)
        except Exception as e:
            last = e
            if i + 1 < tries:
                time.sleep(0.6)
    raise last


# ---------------- 小工具 ----------------

def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f


def _when(minutes_ago):
    n = 0
    if minutes_ago is not None:
        try:
            n = int(minutes_ago)
        except (TypeError, ValueError):
            n = 0
    n = max(0, min(12 * 60, n))
    return dt.datetime.now() - dt.timedelta(minutes=n)


def _hm(t):
    return f'{t.hour}点{t.minute:02d}分' if t.minute else f'{t.hour}点'


def fmt_mins(n):
    n = int(n or 0)
    if n < 60:
        return f'{n}分钟'
    h, m = divmod(n, 60)
    return f'{h}小时{m}分钟' if m else f'{h}小时'


def _raw(args, *parts, subj='宝宝'):
    txt = (args.get('raw_text') or '').strip()
    bits = ['小智：' + txt] if txt else ['小智：' + subj]
    bits += [p for p in parts if p]
    return '，'.join(bits)


def _fail(spoken, hint=''):
    return {'ok': False, 'spoken': spoken, 'hint': hint or spoken}


def _say(text, tries=1):
    """让小爱念一段话（桥的 /say），失败不抛异常。"""
    try:
        return bridge_post('/say', {'text': text}, tries=tries)
    except Exception as e:
        log('代播失败', type(e).__name__, str(e)[:100])
        return {'ok': False, 'error': str(e)[:100]}


def speak(args):
    """一次性让小爱播报（小智）
    """
    text = (args.get('text') or '').strip()
    when = args.get('when')
    if not text:
        return _fail('要我说什么？')
    r = _say(text)
    if r.get('dedup'):
        return {'ok': True, 'said': True, 'spoken': '', 'summary': '刚说过，没重复'}
    if not r.get('ok'):
        return {'ok': False, 'said': True, 'spoken': '',
                'summary': r.get('error') or '没播出来',
                'note': '没播成功，如实说一句没喊出来'}
    return {'ok': True, 'said': True, 'spoken': '', 'summary': '已让小爱说：' + text}


# ---------------- 播报通路：谁来说话（可语音切换） ----------------

SAY_MODE_LABEL = {'xiaozhi': '我自己说', 'xiaomi': '小爱代播，我闭嘴'}
_SAY_ALIAS = {'xiaomi': 'xiaomi', '小爱': 'xiaomi', '小爱播报': 'xiaomi', '小爱说': 'xiaomi',
              '音箱': 'xiaomi', '小爱代播': 'xiaomi',
              'xiaozhi': 'xiaozhi', '小智': 'xiaozhi', '自己': 'xiaozhi', '自念': 'xiaozhi',
              '自己说': 'xiaozhi', '小智自己说': 'xiaozhi'}


def _save_cfg_say_mode(mode):
    """把 say_mode 写回配置文件：先备份，再原子替换，不动其它键。"""
    with open(CFG_PATH) as f:
        cfg = json.load(f)
    xz = cfg.get('xiaozhi')
    if not isinstance(xz, dict):
        xz = {}
        cfg['xiaozhi'] = xz
    if xz.get('say_mode') == mode:
        return False
    bak = CFG_PATH + '.bak-' + dt.datetime.now().strftime('%Y%m%d-%H%M%S')
    shutil.copy2(CFG_PATH, bak)
    xz['say_mode'] = mode
    tmp = CFG_PATH + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write('\n')
    os.replace(tmp, CFG_PATH)
    return True


def set_say_mode(args):
    """切换谁来说话：xiaomi=全交小爱念；xiaozhi=小智自己念；status=查当前"""
    global SAY_MODE
    want = (args.get('mode') or '').strip().lower()
    if want in ('', 'status', 'current', 'now'):
        return {'ok': True, 'say_mode': SAY_MODE, 'say_hours': SAY_HOURS,
                'spoken': f'现在是{SAY_MODE_LABEL[SAY_MODE]}，小爱播报窗口 {SAY_HOURS}。'}
    want = _SAY_ALIAS.get(want, want)
    if want not in ('xiaozhi', 'xiaomi'):
        return _fail('要切哪一种？小爱播报，还是我自己说？')
    if want == SAY_MODE:
        return {'ok': True, 'say_mode': SAY_MODE, 'changed': False,
                'spoken': f'现在就是{SAY_MODE_LABEL[want]}，没动。'}
    try:
        _save_cfg_say_mode(want)
        saved = True
    except Exception as e:
        log('写配置失败', type(e).__name__, str(e)[:100])
        saved = False
    SAY_MODE = want                      # 进程内立即生效，不用重启服务
    res = {'ok': True, 'say_mode': want, 'changed': True, 'saved': saved, 'say_hours': SAY_HOURS,
           'spoken': ('切好了，以后我说话都由小爱念。' if want == 'xiaomi'
                      else '切回来了，以后我自己说。')}
    if not saved:
        res['note'] = '配置没写进去，这次只是临时生效，重启后会退回原模式，如实告诉用户'
    elif os.environ.get('XZ_SAY_MODE'):
        res['note'] = '环境变量 XZ_SAY_MODE 会覆盖配置文件，重启后以环境变量为准'
    log('切换播报模式 →', want, 'saved' if saved else 'unsaved')
    return res


# ---------------- 记录类工具 ----------------

def record_feed(args):
    ml = _num(args.get('amount_ml'))
    mins = _num(args.get('minutes'))
    milk = args.get('milk') if args.get('milk') in ('母乳', '配方奶') else None
    side = args.get('side') if args.get('side') in ('左', '右', '双侧') else None
    if ml is not None and not (10 <= ml <= 400):
        return _fail('这个数对吗？再说一次', '奶量超出 10~400ml 常识范围')
    if mins is not None and not (1 <= mins <= 120):
        return _fail('这个数对吗？再说一次', '亲喂时长超出 1~120 分钟')
    if ml is None and mins is None:
        return _fail('喂了多少？', '既没有奶量也没有时长')
    if ml is not None:                      # 有毫升就是瓶喂，别把两个都塞进去
        mins = None
    payload = {
        'kind': '喂奶', 'time': _when(args.get('minutes_ago')).strftime('%Y-%m-%d %H:%M'),
        'source': '小智',
        'raw': _raw(args, '瓶喂' if ml is not None else '亲喂',
                    f'{int(ml) if ml is not None and float(ml).is_integer() else ml}毫升' if ml is not None else None,
                    f'{int(mins)}分钟' if mins is not None else None,
                    (side + '侧') if side else None, milk),
    }
    if milk:
        payload['milk'] = milk
    if side:
        payload['side'] = side
    if ml is not None:
        payload['amt'] = ml
    else:
        payload['minutes'] = int(mins)
    if ml is not None:
        spoken = f'呼呼，记好了，{int(ml)}毫升'
    elif side and side != '双侧':
        spoken = f'呼呼，记好了，{side}边{int(mins)}分钟'
    else:
        spoken = f'呼呼，记好了，亲喂{int(mins)}分钟'
    res = _write(payload, args)
    if res.get('need_confirm'):
        return {'ok': True, 'need_confirm': True, 'recorded': False, 'spoken': res.get('spoken'), 'note': res.get('note')}
    if res.get('dry'):
        return {'ok': True, 'summary': spoken, 'spoken': spoken}
    if res.get('dedup'):
        return {'ok': True, 'dedup': True, 'spoken': '呼呼，这条记过了'}
    if res.get('skipped'):
        return _fail('喂了多少？', res.get('reason') or '空记录')
    if not res.get('ok'):
        return _fail('没记上，再说一次', res.get('error'))
    if ml is not None:
        return {'ok': True, 'record_id': res.get('record_id'), 'summary': f'瓶喂 {int(ml)}ml', 'spoken': spoken}
    if side and side != '双侧':
        return {'ok': True, 'record_id': res.get('record_id'), 'summary': f'亲喂 {side} {int(mins)}分钟', 'spoken': spoken}
    return {'ok': True, 'record_id': res.get('record_id'), 'summary': f'亲喂 {int(mins)}分钟', 'spoken': spoken}


def record_pump(args):
    ml = _num(args.get('amount_ml'))
    side = args.get('side') if args.get('side') in ('左', '右', '双侧') else None
    mins = _num(args.get('minutes'))
    if ml is None or not (5 <= ml <= 500):
        return _fail('吸了多少毫升？', '吸奶必须带 5~500ml 的奶量')
    payload = {'kind': '吸奶', 'time': _when(args.get('minutes_ago')).strftime('%Y-%m-%d %H:%M'),
               'source': '小智', 'amt': ml,
               'raw': _raw(args, f'{int(ml) if float(ml).is_integer() else ml}毫升',
                           (side + '侧') if side else None,
                           f'{int(mins)}分钟' if mins else None, subj='妈妈')}
    if side:
        payload['side'] = side
    if mins:
        payload['minutes'] = int(mins)
    res = _write(payload, args)
    if res.get('need_confirm'):
        return {'ok': True, 'need_confirm': True, 'recorded': False, 'spoken': res.get('spoken'), 'note': res.get('note')}
    if res.get('dedup'):
        return {'ok': True, 'dedup': True, 'spoken': '呼呼，这条记过了'}
    if not res.get('ok'):
        return _fail('没记上，再说一次', res.get('error'))
    return {'ok': True, 'record_id': res.get('record_id'), 'summary': f'吸奶 {int(ml)}ml',
            'spoken': f'呼呼，记好了，吸了{int(ml)}毫升'}


def record_solid(args):
    food = (args.get('food') or '').strip()
    water = _num(args.get('water_ml'))
    if water is not None and not (1 <= water <= 300):
        return _fail('这个数对吗？再说一次', '水量超出 1~300ml')
    if not food and water is None:
        return _fail('吃了什么？', '既没有食物也没有水量')
    if water is not None and not food:
        payload = {'kind': '喝水', 'time': _when(args.get('minutes_ago')).strftime('%Y-%m-%d %H:%M'),
                   'source': '小智', 'amt': water, 'raw': _raw(args, f'{int(water)}毫升水')}
        res = _write(payload, args)
        if res.get('need_confirm'):
            return {'ok': True, 'need_confirm': True, 'recorded': False, 'spoken': res.get('spoken'), 'note': res.get('note')}
        if res.get('dedup'):
            return {'ok': True, 'dedup': True, 'spoken': '呼呼，这条记过了'}
        if not res.get('ok'):
            return _fail('没记上，再说一次', res.get('error'))
        return {'ok': True, 'record_id': res.get('record_id'), 'summary': f'喝水 {int(water)}ml',
                'spoken': f'呼呼，记好了，喝了{int(water)}毫升水'}
    payload = {'kind': '辅食', 'time': _when(args.get('minutes_ago')).strftime('%Y-%m-%d %H:%M'),
               'source': '小智', 'raw': _raw(args, food, f'{int(water)}毫升水' if water else None)}
    if water:
        payload['amt'] = water
    res = _write(payload, args)
    if res.get('need_confirm'):
        return {'ok': True, 'need_confirm': True, 'recorded': False, 'spoken': res.get('spoken'), 'note': res.get('note')}
    if res.get('dedup'):
        return {'ok': True, 'dedup': True, 'spoken': '呼呼，这条记过了'}
    if not res.get('ok'):
        return _fail('没记上，再说一次', res.get('error'))
    return {'ok': True, 'record_id': res.get('record_id'), 'summary': f'辅食 {food}',
            'spoken': '呼呼，记好了，辅食' + (food or '')}


def record_diaper(args):
    t = (args.get('type') or '').strip()
    if t not in ('尿尿', '便便', '混合'):
        return _fail('尿了还是拉了？', 'type 只能是 尿尿/便便/混合')
    kind = '尿尿' if t == '尿尿' else '便便'
    payload = {'kind': kind, 'time': _when(args.get('minutes_ago')).strftime('%Y-%m-%d %H:%M'),
               'source': '小智', 'raw': _raw(args, '尿和便' if t == '混合' else t)}
    res = _write(payload, args)
    if res.get('need_confirm'):
        return {'ok': True, 'need_confirm': True, 'recorded': False, 'spoken': res.get('spoken'), 'note': res.get('note')}
    if res.get('dedup'):
        return {'ok': True, 'dedup': True, 'spoken': '呼呼，这条记过了'}
    if not res.get('ok'):
        return _fail('没记上，再说一次', res.get('error'))
    return {'ok': True, 'record_id': res.get('record_id'), 'summary': t,
            'spoken': f'呼呼，记好了，{kind}'}


def record_spit(args):
    payload = {'kind': '吐奶', 'time': _when(args.get('minutes_ago')).strftime('%Y-%m-%d %H:%M'),
               'source': '小智', 'raw': _raw(args, '吐奶')}
    res = _write(payload, args)
    if res.get('need_confirm'):
        return {'ok': True, 'need_confirm': True, 'recorded': False, 'spoken': res.get('spoken'), 'note': res.get('note')}
    if res.get('dedup'):
        return {'ok': True, 'dedup': True, 'spoken': '呼呼，这条记过了'}
    if not res.get('ok'):
        return _fail('没记上，再说一次', res.get('error'))
    return {'ok': True, 'record_id': res.get('record_id'), 'summary': '吐奶', 'spoken': '呼呼，记好了，吐奶'}


def record_sleep(args):
    act = (args.get('action') or '').strip()
    mins = _num(args.get('minutes'))
    when = _when(args.get('minutes_ago') or mins)
    # 报了「睡了40分钟」：结束点是现在，开始点是 40 分钟前，让桥回溯
    if act not in ('start', 'end', 'sleep', 'wake'):
        return _fail('睡了还是醒了？', 'action 只能是 start/end')
    if act in ('start', 'sleep') and mins:
        payload = {'kind': '睡眠', 'time': dt.datetime.now().strftime('%Y-%m-%d %H:%M'),
                   'source': '小智', 'minutes': int(mins), 'raw': _raw(args, f'睡了{int(mins)}分钟')}
        res = _write(payload, args)
        if res.get('need_confirm'):
            return {'ok': True, 'need_confirm': True, 'recorded': False, 'spoken': res.get('spoken'), 'note': res.get('note')}
        if res.get('dedup'):
            return {'ok': True, 'dedup': True, 'spoken': '呼呼，这条记过了'}
        if not res.get('ok'):
            return _fail('没记上，再说一次', res.get('error'))
        return {'ok': True, 'record_id': res.get('record_id'), 'summary': f'睡眠 {int(mins)}分钟',
                'spoken': f'呼呼，记好了，睡了{fmt_mins(mins)}'}
    if act in ('start', 'sleep'):
        payload = {'kind': '睡眠', 'time': _when(args.get('minutes_ago')).strftime('%Y-%m-%d %H:%M'),
                   'source': '小智', 'raw': _raw(args, '睡了')}
        res = _write(payload, args)
        if res.get('need_confirm'):
            return {'ok': True, 'need_confirm': True, 'recorded': False, 'spoken': res.get('spoken'), 'note': res.get('note')}
        if not res.get('ok'):
            return _fail('没记上，再说一次', res.get('error'))
        return {'ok': True, 'record_id': res.get('record_id'), 'summary': '入睡',
                'spoken': '呼呼，记好了，开始计时'}
    payload = {'kind': '醒来', 'time': when.strftime('%Y-%m-%d %H:%M'),
               'source': '小智', 'raw': _raw(args, '醒了')}
    res = _write(payload, args)
    if res.get('need_confirm'):
        return {'ok': True, 'need_confirm': True, 'recorded': False, 'spoken': res.get('spoken'), 'note': res.get('note')}
    if res.get('dry'):
        return {'ok': True, 'spoken': '呼呼，记好了'}
    if not res.get('ok'):
        return _fail('没记上，再说一次', res.get('error'))
    if not res.get('closed'):
        return _fail('刚才没在睡', res.get('reason') or '没有未闭合的睡眠')
    return {'ok': True, 'record_id': res.get('record_id'), 'summary': f'醒来，睡了{fmt_mins(res.get("minutes"))}',
            'spoken': f'呼呼，记好了，睡了{fmt_mins(res.get("minutes"))}'}


def record_growth(args):
    t = (args.get('type') or '').strip()
    v = _num(args.get('value'))
    rule = {'体温': (34, 42, '℃', 1), '体重': (0.5, 30, 'kg', 2), '身高': (30, 120, 'cm', 1)}
    if t not in rule:
        return _fail('体温、体重还是身高？', 'type 只能是 体温/体重/身高')
    lo, hi, unit, prec = rule[t]
    if v is None or not (lo <= v <= hi):
        return _fail('这个数对吗？再说一次', f'{t} 超出 {lo}~{hi}{unit}')
    payload = {'kind': t, 'time': _when(args.get('minutes_ago')).strftime('%Y-%m-%d %H:%M'),
               'source': '小智', 'value': v, 'raw': _raw(args, f'{t}{v}{unit}')}
    res = _write(payload, args)
    if res.get('need_confirm'):
        return {'ok': True, 'need_confirm': True, 'recorded': False, 'spoken': res.get('spoken'), 'note': res.get('note')}
    if res.get('dedup'):
        return {'ok': True, 'dedup': True, 'spoken': '呼呼，这条记过了'}
    if not res.get('ok'):
        return _fail('没记上，再说一次', res.get('error'))
    talk = {'体温': f'呼呼，记好了，{v}度', '体重': f'呼呼，记好了，{v}公斤', '身高': f'呼呼，记好了，{v}厘米'}[t]
    return {'ok': True, 'record_id': res.get('record_id'), 'summary': f'{t} {v}{unit}', 'spoken': talk}


# ---------------- 查询类工具 ----------------

KIND_LABEL = {'喂奶': '喂奶', '吸奶': '吸奶', '尿尿': '尿尿', '便便': '便便',
              '吐奶': '吐奶', '睡眠': '睡眠', '体温': '体温', '体重': '体重', '身高': '身高'}


def _events(days=3):
    try:
        d = bridge_get(f'/timeline?days={days}')
    except Exception as e:
        log('取时间轴失败', e)
        return None
    return d.get('events') or []


def query_last(args):
    kind = (args.get('kind') or '喂奶').strip()
    if kind not in KIND_LABEL:
        return _fail('问的是哪一项？', f'kind 只能是 {"/".join(KIND_LABEL)}')
    ev = _events(3)
    if ev is None:
        return _fail('连不上记录，稍后再看')
    ev = [e for e in ev if e.get('kind') == kind]
    if not ev:
        return {'ok': True, 'found': False, 'spoken': f'最近三天没有{kind}记录'}
    e = ev[-1]
    t = dt.datetime.fromisoformat(e['start'])
    gap = int((dt.datetime.now() - t).total_seconds() // 60)
    extra = ''
    if e.get('amt'):
        extra = f'{int(e["amt"])}毫升'
    elif e.get('minutes'):
        extra = fmt_mins(e['minutes'])
    elif e.get('value'):
        extra = f'{e["value"]}'
    if kind == '喂奶' and e.get('feed'):
        extra = e['feed'] + (('，' + extra) if extra else '')
    spoken = f'上次{kind}是{_hm(t)}，{fmt_mins(max(gap, 0))}前'
    if extra:
        spoken += '，' + extra
    return {'ok': True, 'found': True, 'at': e['start'], 'summary': spoken, 'spoken': spoken}


def query_today(args):
    ev = _events(1)
    if ev is None:
        return _fail('连不上记录，稍后再看')
    today = dt.date.today().isoformat()
    ev = [e for e in ev if str(e.get('start', ''))[:10] == today]
    feeds = [e for e in ev if e.get('kind') == '喂奶']
    bottle = [e for e in feeds if e.get('feed') == '瓶喂' or e.get('amt')]
    nurse = [e for e in feeds if e.get('feed') == '亲喂']
    ml = int(sum(float(e.get('amt') or 0) for e in bottle))
    pumps = [e for e in ev if e.get('kind') == '吸奶']
    pml = int(sum(float(e.get('amt') or 0) for e in pumps))
    if not feeds:
        spoken = '今天还没记喂奶'
        if pumps:
            spoken += f'，吸奶{len(pumps)}次{pml}毫升'
        return {'ok': True, 'spoken': spoken}
    spoken = f'今天喂了{len(feeds)}次'
    if bottle:
        spoken += f'，瓶喂{len(bottle)}次{ml}毫升'
    if nurse:
        spoken += f'，亲喂{len(nurse)}次'
    if pumps:
        spoken += f'；吸奶{len(pumps)}次{pml}毫升'
    return {'ok': True, 'spoken': spoken,
            'summary': {'feeds': len(feeds), 'bottle': len(bottle), 'ml': ml, 'nurse': len(nurse),
                        'pump_n': len(pumps), 'pump_ml': pml}}


# ---------------- 改 / 删记录 ----------------

MOD_KINDS = ['喂奶', '吸奶', '吐奶', '尿尿', '便便', '睡眠', '体温', '体重', '身高']
MOD_KIND_ALIAS = {'泵奶': '吸奶', '大便': '便便', '小便': '尿尿', '喂': '喂奶', '奶': '喂奶',
                  '睡觉': '睡眠', '尿': '尿尿', '便': '便便'}
_PENDING_DEL = {}          # record_id -> (过期时间戳, summary)  删除等用户确认
_PENDING_TTL = 180


def _kind_arg(args):
    k = (args.get('kind') or '').strip()
    return MOD_KIND_ALIAS.get(k, k)


def _locate_for_mod(kind, args):
    try:
        loc = bridge_post('/record/find', {'kind': kind, 'at': args.get('at') or None,
                                          'record_id': args.get('record_id') or None})
    except Exception as e:
        log('定位记录失败', type(e).__name__, e)
        return {'ok': False, 'error': '连不上记录：' + str(e)[:80]}
    return loc


def _ask_which(loc):
    cands = loc.get('candidates') or []
    lines = '、'.join(c['summary'] for c in cands)
    reason = loc.get('reason') or '没定位到那条'
    spoken = f'{reason}' + (f'，最近有：{lines}，是哪一条？' if lines else '')
    return {'ok': False, 'need_pick': True, 'candidates': cands, 'spoken': spoken, 'hint': spoken}


def update_record(args):
    kind = _kind_arg(args)
    if kind not in MOD_KINDS:
        return _fail('要改哪一项？', f'kind 只能是 {"、".join(MOD_KINDS)}')
    ch = {k: args.get(k) for k in ('amt', 'minutes', 'mode', 'milk', 'side', 'value', 'time', 'end')
          if args.get(k) not in (None, '')}
    if kind != '睡眠':
        ch.pop('end', None)
    if not ch:
        return _fail('要改成什么？', '没有给出要修改的字段')
    loc = _locate_for_mod(kind, args)
    if not loc.get('ok'):
        return _fail('没找到那条记录', loc.get('error'))
    moved = None
    if not loc.get('record_id') and kind in ('喂奶', '吸奶'):
        # 记错类型时（如把吸奶记成喂奶）目标表里当然找不到，去对面那张表找，找到就挪过来
        other = '喂奶' if kind == '吸奶' else '吸奶'
        loc2 = _locate_for_mod(other, args)
        if loc2.get('ok') and loc2.get('record_id'):
            loc, moved = loc2, other
        elif loc2.get('ok') and loc2.get('candidates') and not loc.get('candidates'):
            loc = loc2
    if not loc.get('record_id'):
        return _ask_which(loc)
    rid = loc['record_id']
    try:
        res = bridge_post('/record/update', {'record_id': rid, 'kind': kind, 'set': ch})
    except Exception as e:
        log('改记录失败', type(e).__name__, e)
        return _fail('没改成，稍后再试', str(e)[:120])
    if not res.get('ok'):
        return _fail('没改成', res.get('error'))
    moved_to = res.get('moved_from')
    log('改类型' if moved_to else '改', res.get('kind') or kind, res.get('record_id') or rid,
        json.dumps(ch, ensure_ascii=False), '→', res.get('summary'))
    out = {'ok': True, 'record_id': res.get('record_id') or rid, 'summary': res.get('summary'),
           'changed': res.get('changed'), 'spoken': f'改好了，{res.get("summary")}'}
    if moved_to:
        out['moved_from'] = moved_to
    return out


def delete_record(args):
    """删除要两步：第一次只定位并返回 need_confirm，用户明确确认后带 confirm=true 再调一次。"""
    now = time.time()
    for k in list(_PENDING_DEL):
        if _PENDING_DEL[k][0] < now:
            _PENDING_DEL.pop(k, None)
    kind = _kind_arg(args)
    confirm = args.get('confirm') is True or str(args.get('confirm')).lower() == 'true'
    rid = (args.get('record_id') or '').strip()

    if confirm:
        if not rid:
            if len(_PENDING_DEL) == 1:
                rid = next(iter(_PENDING_DEL))
            else:
                return _fail('要删哪条？先说清楚是哪条记录',
                             '没有待确认的删除；先不带 confirm 调一次定位到具体那条')
        p = _PENDING_DEL.get(rid)
        if not p:
            return _fail('这条还没确认过，先说是哪条', 'record_id 不在待确认列表（或已超时），请不带 confirm 重新定位')
        _PENDING_DEL.pop(rid, None)
        try:
            res = bridge_post('/record/delete', {'record_id': rid, 'kind': kind})
        except Exception as e:
            log('删记录失败', type(e).__name__, e)
            return _fail('没删成，稍后再试', str(e)[:120])
        if not res.get('ok'):
            return _fail('没删成', res.get('error'))
        log('删', res.get('kind') or kind, rid, res.get('summary'))
        return {'ok': True, 'deleted': True, 'record_id': rid, 'summary': res.get('summary'),
                'spoken': f'删掉了，{res.get("summary")}'}

    if kind not in MOD_KINDS:
        return _fail('要删哪一项？', f'kind 只能是 {"、".join(MOD_KINDS)}')
    loc = _locate_for_mod(kind, args)
    if not loc.get('ok'):
        return _fail('没找到那条记录', loc.get('error'))
    if not loc.get('record_id'):
        return _ask_which(loc)
    rid = loc['record_id']
    summ = loc.get('summary') or kind
    _PENDING_DEL[rid] = (now + _PENDING_TTL, summ)
    return {'ok': True, 'need_confirm': True, 'record_id': rid, 'summary': summ,
            'note': '还没删。把 spoken 念给用户，等用户明确说确认删，再带 record_id 和 confirm=true 调一次 delete_record。',
            'spoken': f'要删掉{summ}这条吗？说确认删我就删'}


# ---------------- 工具表 ----------------

TOOLS = [
    {
        'name': 'record_feed',
        'description': '用户一说宝宝喝奶 / 喂奶 / 喝了多少 / 吃多久，意图明确时就【必须立刻调用本工具】（听不准、有歧义、缺关键数字就先反问一句，别猜着调工具），不要先反问、不要先确认。记录宝宝的一次喂奶（喝奶、吃奶、瓶喂、亲喂、母乳、奶粉）。瓶喂给 amount_ml，亲喂给 minutes。'
                       '同一句只调一次。只记录宝宝吃的奶；只要主语是妈妈/老婆/我老婆/孩子他妈（自己吸奶、泵奶、挤奶，语音识别常写成「新奶」「西奶」「洗奶」「稀奶」），一律不要用本工具，必须用 record_pump。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'mode': {'type': 'string', 'enum': ['瓶喂', '亲喂'],
                         'description': '说了毫升就是瓶喂，说了分钟或哪一侧就是亲喂。没说明就别填。'},
                'milk': {'type': 'string', 'enum': ['母乳', '配方奶'],
                         'description': '母乳/挤的奶/亲喂算母乳；奶粉/配方奶算配方奶。没说就别填。'},
                'amount_ml': {'type': 'number', 'description': '瓶喂毫升数，只填数字，中文数字要换算（一百二→120）。'},
                'minutes': {'type': 'integer', 'description': '亲喂时长（分钟），只填数字。'},
                'side': {'type': 'string', 'enum': ['左', '右', '双侧'], 'description': '亲喂哪一侧，说了才填。'},
                'minutes_ago': {'type': 'integer', 'description': '多少分钟前；说「刚才」填 3，「半小时前」填 30。没说就不填。'},
                'raw_text': {'type': 'string', 'description': '用户的原话，原样放进来，便于核对。'}
            },
            'required': []
        }
    },
    {
        'name': 'record_pump',
        'description': '用户一说吸奶 / 泵奶 / 挤了多少 / 妈妈或老婆吸了多少毫升，意图明确时就【必须立刻调用本工具】（听不准、有歧义、缺关键数字就先反问一句，别猜着调工具）（妈妈自己吸，不是宝宝吃奶）。语音识别常把「吸奶」写成 新奶、西奶、洗奶、心奶、稀奶、吸赖 等，听到这些都算吸奶；只要说的是妈妈/老婆/孩子他妈在吸、挤、泵，哪怕句子带「奶」带「毫升」也要用本工具，绝不能用 record_feed。必须给 amount_ml。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'amount_ml': {'type': 'number', 'description': '吸出的毫升数。'},
                'side': {'type': 'string', 'enum': ['左', '右', '双侧'], 'description': '哪一侧，说了才填。'},
                'minutes': {'type': 'integer', 'description': '吸了多久（分钟），说了才填。'},
                'minutes_ago': {'type': 'integer', 'description': '多少分钟前。'},
                'raw_text': {'type': 'string', 'description': '用户原话。'}
            },
            'required': ['amount_ml']
        }
    },
    {
        'name': 'record_solid',
        'description': '用户一说吃了什么 / 喝了多少水，意图明确时就【必须立刻调用本工具】（听不准、有歧义、缺关键数字就先反问一句，别猜着调工具）。记录辅食或喝水。说吃了什么就给 food，说喝了多少水就给 water_ml。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'food': {'type': 'string', 'description': '食物名，如 米粉、粥、果泥、南瓜泥。'},
                'water_ml': {'type': 'number', 'description': '喝水毫升数。'},
                'minutes_ago': {'type': 'integer', 'description': '多少分钟前。'},
                'raw_text': {'type': 'string', 'description': '用户原话。'}
            },
            'required': []
        }
    },
    {
        'name': 'record_diaper',
        'description': '用户一说尿了 / 拉了 / 臭臭 / 换尿布，意图明确时就【必须立刻调用本工具】（听不准、有歧义、缺关键数字就先反问一句，别猜着调工具）。记录尿尿或便便。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'type': {'type': 'string', 'enum': ['尿尿', '便便', '混合'], 'description': '只有尿=尿尿，只有便=便便，都有=混合。'},
                'minutes_ago': {'type': 'integer', 'description': '多少分钟前。'},
                'raw_text': {'type': 'string', 'description': '用户原话。'}
            },
            'required': ['type']
        }
    },
    {
        'name': 'record_sleep',
        'description': '用户一说睡了 / 醒了 / 哄睡 / 睡着多久，意图明确时就【必须立刻调用本工具】（听不准、有歧义、缺关键数字就先反问一句，别猜着调工具）。记录睡觉。说「睡了」用 action=start；说「醒了」用 action=end；直接说「睡了40分钟」用 action=start 加 minutes。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'action': {'type': 'string', 'enum': ['start', 'end'], 'description': 'start=开始睡，end=醒了。'},
                'minutes': {'type': 'integer', 'description': '已经睡了多少分钟（说时长时给）。'},
                'minutes_ago': {'type': 'integer', 'description': '多少分钟前（醒了但过了一会儿才说）。'},
                'raw_text': {'type': 'string', 'description': '用户原话。'}
            },
            'required': ['action']
        }
    },
    {
        'name': 'record_spit',
        'description': '用户一说吐奶 / 溢奶 / 喷奶，意图明确时就【必须立刻调用本工具】（听不准、有歧义、缺关键数字就先反问一句，别猜着调工具）。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'minutes_ago': {'type': 'integer', 'description': '多少分钟前。'},
                'raw_text': {'type': 'string', 'description': '用户原话。'}
            },
            'required': []
        }
    },
    {
        'name': 'record_growth',
        'description': '用户一说体温几度 / 体重多少 / 身高多少，意图明确时就【必须立刻调用本工具】（听不准、有歧义、缺关键数字就先反问一句，别猜着调工具）。体温单位 ℃，体重 kg，身高 cm。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'type': {'type': 'string', 'enum': ['体温', '体重', '身高']},
                'value': {'type': 'number', 'description': '数值。斤要换算成公斤（12斤→6）。'},
                'minutes_ago': {'type': 'integer', 'description': '多少分钟前。'},
                'raw_text': {'type': 'string', 'description': '用户原话。'}
            },
            'required': ['type', 'value']
        }
    },
    {
        'name': 'speak',
        'description': '让小爱音箱念一句话（一次性播报，不记录数据）。用户说「让小爱说…」「让小爱播报…」「喊一句…」时用。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'text': {'type': 'string', 'description': '要念出来的原话，短句，不要超过 60 字，不要加解释。'},
            },
            'required': ['text']
        }
    },
    {
        'name': 'set_say_mode',
        'description': '切换「谁来说话」。用户说「切到小爱播报」「小智你别说话，让小爱说」「切回你自己说」「现在谁在说话」时用。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'mode': {'type': 'string', 'enum': ['xiaomi', 'xiaozhi', 'status'],
                         'description': 'xiaomi=小爱代播（我不出声）；xiaozhi=小智自己说；status=查当前模式。'}
            },
            'required': []
        }
    },
    {
        'name': 'query_last',
        'description': '问「上次喂奶几点」「距上次吸奶多久」「最新体重」时用，返回最近一次的时间和距今多久。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'kind': {'type': 'string', 'enum': ['喂奶', '吸奶', '尿尿', '便便', '吐奶', '睡眠', '体温', '体重', '身高'],
                         'description': '问的是哪一项，默认喂奶。'}
            },
            'required': []
        }
    },
    {
        'name': 'query_today',
        'description': '问「今天喂了几次」「今天总共喂了多少毫升」「今天吸了多少奶」时用。',
        'inputSchema': {'type': 'object', 'properties': {}, 'required': []}
    },
    {
        'name': 'update_record',
        'description': '用户说「记错了 / 改一下 / 不是…是… / 刚才那次应该是…」时用，修改一条已有记录。'
                       '只说改某一项就只传那一项（只改传了的字段）。默认改最近一条；说「九点那次」就给 at。'
                       '如果记错了类型（比如把吸奶记成了喂奶，用户说「刚才那个是吸奶不是喂奶」「是吸奶不是喂奶」）：kind 填正确的类型（吸奶），带原来那条的 record_id 或 at 即可，本工具会把整条挪到正确的类型里，不用先删再记。'
                       '先调用本工具，成功后一句话确认；工具没返回 ok=true 就不能说改好了。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'kind': {'type': 'string', 'enum': MOD_KINDS, 'description': '要改哪一类记录。'},
                'at': {'type': 'string', 'description': '要改的那条什么时候的，格式 HH:MM（如 "09:16"）；带日子/时段也行：「昨天 09:00」「昨晚 21:00」「昨天下午」「昨晚」。用户没说哪一条就不填（=最近一条）。'},
                'record_id': {'type': 'string', 'description': '工具返回候选列表后用户选定的那条，原样填回来。'},
                'amt': {'type': 'number', 'description': '改成多少毫升（喂奶/吸奶）。'},
                'minutes': {'type': 'integer', 'description': '改成多少分钟（喂奶/吸奶时长；睡眠则是睡了多少分钟，会自动倒推结束时间）。'},
                'mode': {'type': 'string', 'enum': ['亲喂', '瓶喂'], 'description': '喂养方式改成这个（喂奶）。'},
                'milk': {'type': 'string', 'enum': ['母乳', '配方奶'], 'description': '奶种改成这个（喂奶）。'},
                'side': {'type': 'string', 'enum': ['左', '右', '双侧'], 'description': '侧别改成这个（喂奶/吸奶）。'},
                'value': {'type': 'number', 'description': '体温/体重/身高改成这个数。'},
                'time': {'type': 'string', 'description': '把发生时间改成几点，格式 HH:MM（如 "09:30"）。'},
                'end': {'type': 'string', 'description': '睡眠结束时间改成几点，格式 HH:MM。'}
            },
            'required': ['kind']
        }
    },
    {
        'name': 'delete_record',
        'description': '用户说「删掉 / 记多了 / 那条不要了」时用，删除一条记录。必须两步：'
                       '先不要传 confirm 调一次，工具会返回 need_confirm 和一句确认问话，把 spoken 念给用户；'
                       '用户明确说确认/删吧之后，再带 record_id 和 confirm=true 调一次。用户没说确认就绝不删。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'kind': {'type': 'string', 'enum': MOD_KINDS, 'description': '要删哪一类记录。'},
                'at': {'type': 'string', 'description': '要删的那条什么时候的，格式 HH:MM（如 "09:16"）；带日子/时段也行：「昨天 09:00」「昨晚」「昨天下午」。没说哪一条就不填（=最近一条）。'},
                'record_id': {'type': 'string', 'description': '第一次调用返回的 record_id；确认阶段原样带上。'},
                'confirm': {'type': 'boolean', 'description': '只有用户明确确认删除之后才传 true。第一次调用不要传。'}
            },
            'required': ['kind']
        }
    },
]

_REC_TOOL_NAMES = ('record_feed', 'record_pump', 'record_solid', 'record_diaper', 'record_sleep', 'record_spit', 'record_growth')
for _t in TOOLS:
    if _t['name'] in _REC_TOOL_NAMES:
        _t['inputSchema']['properties']['confirmed'] = {
            'type': 'boolean',
            'description': '只有本工具返回 need_confirm、且用户已经明确回答“对/是/嗯”确认后，才填 true 再调一次；第一次调绝对不要填。'}
        if 'raw_text' in _t['inputSchema']['properties']:
            _req = _t['inputSchema'].setdefault('required', [])
            if 'raw_text' not in _req:
                _req.append('raw_text')

HANDLERS = {
    'record_feed': record_feed, 'record_pump': record_pump, 'record_solid': record_solid,
    'record_diaper': record_diaper, 'record_sleep': record_sleep, 'record_spit': record_spit,
    'record_growth': record_growth, 'query_last': query_last, 'query_today': query_today,
    'speak': speak, 'set_say_mode': set_say_mode,
    'update_record': update_record, 'delete_record': delete_record,
}


# ---------------- 落库前确认关：意图不确定先追问，别猜着记 ----------------
_PENDING_REC = {}          # 记录指纹 -> 过期时间戳（工具问过、用户确认后带 confirmed=true 重调才落库）
_REC_TTL = 180
_MOM_RE = r'妈妈|老婆|媳妇|太太|宝妈|孩子他妈|孩儿他妈|我老婆|我媳妇'
_BABY_RE = r'宝宝|宝贝|娃|孩子|悦悦|玥玥|月月|越越'
_PUMP_RE = r'吸奶|吸了|吸出|泵|挤奶|挤了|吸奶器|新奶|西奶|洗奶|洗乃|心奶|稀奶|吸赖|辛奶|星奶|信奶'
_FEED_RE = r'喂奶|喂了|喝奶|喝了|吃奶|吃了|亲喂|瓶喂|母乳|奶粉'
_INTENT_GROUPS = [
    ('喂奶', r'喂奶|喂了|喝奶|吃奶|瓶喂|亲喂|母乳|奶粉|奶瓶'),
    ('吸奶', r'吸奶|泵奶|挤奶|新奶|西奶|洗奶|洗乃|心奶|稀奶|吸赖|吸了|泵了|挤了'),
    ('辅食', r'辅食|米粉|米糊|果泥|菜泥|喝水|喝了.{0,4}水'),
    ('排泄', r'尿|便便|臭臭|拉屎|拉稀|拉粑|拉了'),
    ('睡眠', r'哄睡|睡了|睡着|醒了|醒来|睡到'),
    ('吐奶', r'吐奶|溢奶|喷奶|吐了'),
    ('生长', r'体温|发烧|体重|身高|多少斤'),
]
_KIND_GROUP = {'喂奶': '喂奶', '吸奶': '吸奶', '辅食': '辅食', '喝水': '辅食',
               '尿尿': '排泄', '便便': '排泄', '睡眠': '睡眠', '醒来': '睡眠',
               '吐奶': '吐奶', '体温': '生长', '体重': '生长', '身高': '生长'}


def _amt_txt(v):
    try:
        f = float(v)
        return str(int(f)) if f.is_integer() else str(f)
    except Exception:
        return str(v)


def _rec_fp(kind, payload):
    return '|'.join([str(kind), str(payload.get('action') or ''),
                     _amt_txt(payload.get('amt')) if payload.get('amt') is not None else '',
                     str(payload.get('minutes') or ''),
                     str(payload.get('value') if payload.get('value') is not None else '')])


def _confirm_q(kind, payload, txt):
    """落库前扫一眼原话和要记的内容是否对得上；拿不准就返回一句要问用户的话，没疑问返回 None。"""
    if not txt:
        return None
    amt = payload.get('amt')
    grp = _KIND_GROUP.get(kind, kind)
    hits = [g for g, pat in _INTENT_GROUPS if re.search(pat, txt)]
    # 1) 妈妈吸奶 还是 宝宝喝奶，分不清
    if kind in ('喂奶', '吸奶'):
        mom, baby = re.search(_MOM_RE, txt), re.search(_BABY_RE, txt)
        pumpv, feedv = re.search(_PUMP_RE, txt), re.search(_FEED_RE, txt)
        if mom and baby and not (pumpv and not feedv) and not (feedv and not pumpv):
            a = f'{_amt_txt(amt)}毫升' if amt else ''
            return f'是妈妈吸奶{a}，还是宝宝喝奶{a}？'
        if kind == '喂奶' and not baby and not mom and amt and not feedv:
            return f'是宝宝喝了{_amt_txt(amt)}毫升吗？'
        if kind == '吸奶' and baby and not mom and '吸奶' not in hits and '喂奶' in hits:
            return f'是宝宝喝奶{_amt_txt(amt)}毫升吗？' if amt else '是宝宝喝奶吗？'
        if kind == '吸奶' and not mom and not baby and not pumpv and amt:
            return f'是妈妈吸奶{_amt_txt(amt)}毫升吗？'
    # 2) 一句话像有两件事
    skip = set()
    if grp == '睡眠':
        skip = {'喂奶', '辅食'}
    elif grp in ('喂奶', '辅食'):
        skip = {'睡眠'}
    others = [g for g in hits if g != grp and g not in skip]
    if grp in hits and others:
        return f'刚才那句听着有{grp}和{others[0]}两件事，先记{kind}吗？'
    # 3) 数值不像常识
    if kind == '吸奶' and amt is not None and (amt < 15 or amt > 350):
        return f'吸奶{_amt_txt(amt)}毫升，数对吗？'
    if kind == '喂奶' and amt is not None and (amt < 15 or amt > 300):
        return f'喂奶{_amt_txt(amt)}毫升，数对吗？'
    if kind in ('体温', '体重', '身高'):
        v = payload.get('value')
        lo, hi = {'体温': (34, 42), '体重': (1.5, 20), '身高': (35, 110)}[kind]
        if v is not None and not (lo <= v <= hi):
            return f'{kind}{v}，数对吗？'
    if kind == '睡眠' and payload.get('minutes') and (payload['minutes'] < 5 or payload['minutes'] > 900):
        return f'睡了{int(payload["minutes"])}分钟，数对吗？'
    return None


def _write(payload, args=None):
    """统一的写入口：dry 模式只记日志，不落库。

    带 args 时会先过「确认关」：原话和要记的内容对不上/拿不准 → 不落库，先返回一句问话；
    用户确认后模型带 confirmed=true 用相同参数再调一次，才真正写。
    """
    if args is not None:
        now = time.time()
        for k in [k for k, exp in _PENDING_REC.items() if exp < now]:
            _PENDING_REC.pop(k, None)
        kind0 = payload.get('kind')
        fp = _rec_fp(kind0, payload)
        conf = args.get('confirmed') is True or str(args.get('confirmed')).lower() == 'true'
        if conf and fp in _PENDING_REC:
            _PENDING_REC.pop(fp, None)            # 刚才工具确实问过，用户也确认了 → 放行
        else:
            txt = (args.get('raw_text') or '').strip() or (payload.get('raw') or '')
            q = _confirm_q(kind0, payload, txt)
            if q:
                _PENDING_REC[fp] = now + _REC_TTL
                log('先确认再记', kind0, '→', q)
                return {'need_confirm': True, 'spoken': q,
                        'note': '还没记。把 spoken 原样问用户，等用户明确说对/是/嗯之后，用相同参数加 confirmed=true 再调一次本工具才会落库；用户说不是就按用户说的改。'}
    if DRY:
        log('DRY', json.dumps(payload, ensure_ascii=False))
        return {'ok': True, 'dry': True}
    try:
        res = bridge_post('/record', payload)
    except Exception as e:
        log('写桥失败', type(e).__name__, e)
        return {'ok': False, 'error': str(e)[:120]}
    k_eff = res.get('kind') or payload.get('kind')
    log('写', k_eff, payload.get('amt') or payload.get('minutes') or payload.get('value') or '',
        '→', res.get('ok'), 'dedup' if res.get('dedup') else '',
        ('（原判 ' + str(payload.get('kind')) + '，已兜底）') if res.get('kind') and res.get('kind') != payload.get('kind') else '')
    return res


# ---------------- MCP 协议 ----------------

def handle(msg):
    mid = msg.get('id')
    method = msg.get('method') or ''
    params = msg.get('params') or {}

    if method == 'ping':                     # 协议级保活：必须回，否则云端可能判定掉线
        return {'jsonrpc': '2.0', 'id': mid, 'result': {}}
    if method in ('notifications/initialized', 'notifications/cancelled'):
        return None
    if method.startswith('notifications/'):
        return None
    if method == 'initialize':
        return {'jsonrpc': '2.0', 'id': mid, 'result': {
            'protocolVersion': params.get('protocolVersion') or PROTO,
            'capabilities': {'tools': {'listChanged': False}},
            'serverInfo': {'name': 'xiaozhi-baby-feeding', 'version': '1.0.0'},
            'instructions': ('宝宝喂养记录工具。干活模式：先判意图——类型和数字都听准了才调工具；听不准、分不清主语/类型、缺数字、一句话两件事就先反问一句，别猜着调。工具返回 need_confirm 表示还没记：把 spoken 原样问用户，等用户确认后用相同参数加 confirmed=true 再调一次。记成功后只用一句话确认（不解释、不复述）。闲聊时才多说两句。用户说「切到小爱播报」就调用 set_say_mode。用户要改或删记录时用 update_record / delete_record（删除必须先确认再删）。'
                             if SAY_MODE == 'xiaozhi' else
                             '宝宝喂养记录工具。这个模式下播报交给小爱：收到用户的话，先判断是不是记录或查询，'
                             '是就立刻调用对应 MCP 工具（这一步必须做，不能跳过）；工具返回后不要复述播报内容，'
                             '顶多说一句极短的话；闲聊可以简短回应，不要长篇。')}}
    if method == 'tools/list':
        return {'jsonrpc': '2.0', 'id': mid, 'result': {'tools': TOOLS}}
    if method == 'tools/call':
        name = params.get('name')
        args = params.get('arguments') or {}
        fn = HANDLERS.get(name)
        if not fn:
            return {'jsonrpc': '2.0', 'id': mid,
                    'error': {'code': -32601, 'message': f'没有这个工具：{name}'}}
        try:
            res = fn(args)
        except Exception as e:
            log('工具异常', name, type(e).__name__, e)
            res = _fail('没记上，再说一次', str(e)[:120])
        if SAY_MODE == 'xiaomi' and res.get('spoken') and not res.get('said'):
            # 小爱代播：原话交给小爱，把 spoken 清空，模型就没有可念的内容
            r = _say(res['spoken'])
            res = dict(res)
            res['via'] = '小爱'
            res['spoken'] = ''
            res['must_silent'] = True
            if r.get('ok'):
                res['note'] = '已由小爱播报，本轮禁止输出任何文字'
            else:
                res['say_error'] = r.get('error') or '没播出来'
                res['say_failed'] = True
                res['note'] = '小爱没播成功，只说一句「小爱没播成功」'
                log('代播未成功', name, res['say_error'])
        return {'jsonrpc': '2.0', 'id': mid, 'result': {
            'content': [{'type': 'text', 'text': json.dumps(res, ensure_ascii=False)}],
            'isError': False}}
    if method == 'ping':
        return {'jsonrpc': '2.0', 'id': mid, 'result': {}}
    # 只声明 tools 能力，下面几个仍给空结果：个别客户端不看 capabilities 就调，回 -32601 会卡住初始化
    if method == 'prompts/list':
        return {'jsonrpc': '2.0', 'id': mid, 'result': {'prompts': []}}
    if method in ('resources/list',):
        return {'jsonrpc': '2.0', 'id': mid, 'result': {'resources': []}}
    if method in ('resources/templates/list',):
        return {'jsonrpc': '2.0', 'id': mid, 'result': {'resourceTemplates': []}}
    if method == 'logging/setLevel':
        return {'jsonrpc': '2.0', 'id': mid, 'result': {}}
    return {'jsonrpc': '2.0', 'id': mid, 'error': {'code': -32601, 'message': 'method not found: ' + method}}


def _single_instance():
    """同 token 只允许一个进程连接接入点。

    踩过：残留的调试进程也用同一个 token 连着，云端会把工具调用分散派给不同的连，
    那个进程是 DRY 的，照样回 ok:true —— 结果就是「说记好了，飞书里没有」。
    """
    import fcntl
    path = os.environ.get('XZ_LOCK') or '/tmp/xiaozhi_mcp.lock'
    try:
        fh = open(path, 'a+')          # 用 a+ 而不是 w：加锁失败时别把别的进程写的 pid 清掉
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        return fh
    except Exception:
        log('★ 已有另一个小智 MCP 进程连着同一个接入点，本进程退出。')
        log('  同 token 多开会把云端调用分散给不同进程，其中若有 DRY 进程就会「说记好了但没记上」。')
        log('  排查：ps aux | grep xiaozhi_mcp')
        return None


def serve():
    _lock = _single_instance()
    if _lock is None:
        return 3
    if not ENDPOINT:
        log('没有配置小智接入点（bridge_config.json → xiaozhi.endpoint），先按 --check 看缺什么')
        return 2
    url = ENDPOINT
    if TOKEN and 'token=' not in url:
        url += ('&' if '?' in url else '?') + 'token=' + TOKEN
    wait = 3
    while True:
        try:
            ws = xiaozhi_ws.WS.connect(url, timeout=15, log=log)
            log('已连上小智接入点，等工具调用' + ('（DRY）' if DRY else ''))
            wait = 3
            ws.sock.settimeout(45)
            pong_base, pong_miss, last_in = ws.pongs, 0, time.time()
            last_probe, probe_id = 0, 0
            idle_limit = float(os.environ.get('XZ_IDLE_RECONNECT') or 600)
            # 看门狗：云端每隔几十秒会发 WebSocket ping，ws.recv() 在内部收掉 ping/pong 并刷新
            # ws.last_rx，所以「外层循环多久没转」不代表连接死了（之前按循环 tick 判，健康连接也会
            # 每 2 分钟被误杀）。现在按 ws.last_rx：超过 120 秒一个帧都没收到 = 真失联，才断开重连。
            wd = {'tick': time.time(), 'stop': False}

            def _watchdog():
                while not wd['stop']:
                    time.sleep(5)
                    if wd['stop']:
                        return
                    stuck = time.time() - max(ws.last_rx, wd['tick'])
                    if stuck > 120:
                        log(f'看门狗：连接 {int(stuck)} 秒没有收到任何帧（真失联），强制断开重连')
                        try:
                            ws.sock.shutdown(socket.SHUT_RDWR)
                        except Exception:
                            pass
                        try:
                            ws.sock.close()
                        except Exception:
                            pass
                        return

            threading.Thread(target=_watchdog, daemon=True).start()
            while True:
                wd['tick'] = time.time()
                try:
                    raw = ws.recv()
                except (TimeoutError, socket.timeout):      # 空闲：发个 ping 保活
                    wd['tick'] = time.time()
                    if ws.pongs > pong_base:
                        if ws.pongs == 1:
                            log('心跳正常（首次收到 pong）')
                        pong_miss = 0            # 上一轮 ping 有回应
                    else:
                        pong_miss += 1
                    # 只有「平时会回 pong、后来突然不回」才判定死连接；
                    # 若对端从来不回 pong（代理/网关常见），就只靠空闲重连，不在这里反复断连
                    if ws.pongs > 0 and pong_miss >= 3:
                        log('连接无响应（ping 连发 3 次无 pong），主动重连')
                        break
                    silent = time.time() - last_in
                    if silent > 90 and silent - last_probe > 90:
                        last_probe = silent
                        probe_id += 1
                        try:                      # 协议级探活：云端只要活着就会回一帧
                            ws.send(json.dumps({'jsonrpc': '2.0', 'id': f'probe{probe_id}',
                                                'method': 'ping'}) + '\n')
                        except Exception as e:
                            log('探活 ping 发送失败', type(e).__name__, str(e)[:60])
                    if silent > idle_limit:
                        log(f'空闲 {int(silent // 60)} 分钟没有任何请求（探活也无回应），主动重连')
                        break
                    pong_base = ws.pongs
                    ws.ping()
                    continue
                if raw is None:
                    log('对端关闭连接')
                    break
                try:
                    msg = json.loads(raw)
                except ValueError:
                    log('收到非 JSON 帧，忽略', raw[:120])
                    continue
                gap = time.time() - last_in
                if gap > 300:            # 长时间静默后忽然来请求：说明云端会话可能被重置过
                    log(f'静默 {int(gap // 60)} 分钟后收到请求')
                last_in = time.time()
                pong_miss = 0
                _m = msg.get('method') or ('result' if 'result' in msg else 'msg')
                if _m == 'tools/call':      # 把工具名和参数打出来，事后能核对云端到底传了什么
                    _p = msg.get('params') or {}
                    log('← call', _p.get('name'), json.dumps(_p.get('arguments') or {}, ensure_ascii=False)[:160])
                else:
                    log('←', _m)
                reply = handle(msg)
                if reply:
                    # 带尾换行：官方 mcp_pipe 是把 stdio 的一整行转成 WS 帧，云端按行切更稳
                    ws.send(json.dumps(reply, ensure_ascii=False) + '\n')
        except Exception as e:
            log('连接断开：', type(e).__name__, str(e)[:120], f'{wait}s 后重连')
            time.sleep(wait)
            wait = min(wait * 2, 60)
        finally:
            try:
                wd['stop'] = True
            except Exception:
                pass


def check():
    print('配置文件：', CFG_PATH, '（存在）' if CFG else '（不存在）')
    print('接入点：', (ENDPOINT[:40] + '…') if ENDPOINT else '（空，需要填 xiaozhi.endpoint）')
    print('桥地址：', BRIDGE)
    print('DRY：', DRY)
    try:
        h = bridge_get('/health')
        print('桥健康：', json.dumps(h, ensure_ascii=False)[:200])
    except Exception as e:
        print('桥不可达：', type(e).__name__, e)
    print('工具：', ', '.join(t['name'] for t in TOOLS))


if __name__ == '__main__':
    if '--check' in sys.argv:
        check()
    elif '--tool' in sys.argv:
        i = sys.argv.index('--tool')
        name = sys.argv[i + 1]
        args = {}
        if '--args' in sys.argv:
            args = json.loads(sys.argv[sys.argv.index('--args') + 1])
        print(json.dumps(HANDLERS[name](args), ensure_ascii=False, indent=1))
    else:
        sys.exit(serve())
