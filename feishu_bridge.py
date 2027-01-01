"""飞书桥：HA 与飞书多维表格之间的实时读写代理。

职责
- 写：/record  → 去重（类型+分钟+关键值）→ 写 Base → 失败重试 2 次 → 仍失败通知 HA 播报
- 读：/ask     → 按问题类型查 Base → 生成回答 → 通知 HA 播报
- 回流：每 120 秒把 Base 里最新的喂奶/体温/体重/身高推回 HA 基准
- token 自己缓存，提前刷新

配置查找顺序：--config 参数 → 环境变量 FEISHU_BRIDGE_CONFIG
            → 本文件同目录的 bridge_config.json → ~/ha-baby-test/bridge_config.json
日志：写 stdout，交给 launchd / systemd / docker 收集
"""
import datetime as dt
import hmac
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import argparse
import os
import pathlib
import re

HERE = pathlib.Path(__file__).resolve().parent
_LEGACY_CFG = pathlib.Path.home() / 'ha-baby-test' / 'bridge_config.json'


def load_config():
    """按 --config → 环境变量 → 同目录 → 老路径 找配置，找不到就报错退出。"""
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument('--config', default=None)
    args, _ = ap.parse_known_args()

    candidates = []
    if args.config:
        candidates.append(pathlib.Path(args.config).expanduser())
    if os.environ.get('FEISHU_BRIDGE_CONFIG'):
        candidates.append(pathlib.Path(os.environ['FEISHU_BRIDGE_CONFIG']).expanduser())
    candidates += [HERE / 'bridge_config.json', _LEGACY_CFG]

    for path in candidates:
        if path.is_file():
            return json.loads(path.read_text(encoding='utf-8')), path
    raise SystemExit('找不到配置文件，已查找：' + '、'.join(str(c) for c in candidates))


CFG, CFG_PATH = load_config()
APP_ID, APP_SECRET = CFG['app_id'], CFG['app_secret']
BASE_TOKEN, TABLE_ID = CFG['base_token'], CFG['table_id']
HA = CFG['ha_base']            # http://localhost:8123
XZ_CFG = CFG.get('xiaozhi') or {}   # 小智那套的播报通路配置（say_mode / say_hours）
PORT = int(CFG.get('port', 8735))
# 写接口密钥：配置了以后，非本机来源调 /record、/ask 必须带 X-Bridge-Key 头。
# 只读的 timeline 页面不受影响，转发出去的链接也写不进数据。
WRITE_KEY = (CFG.get('write_key') or '').strip()
# 小爱喂奶提醒设置（页面可改，存在 bridge_config.json 的 remind 键里）
REMIND_DEF = {'enabled': True, 'minutes': 180, 'start': '08:00', 'end': '20:00', 'cooldown': 60}
REMIND = {**REMIND_DEF, **(CFG.get('remind') or {})}
LOCAL_HOSTS = {'127.0.0.1', '::1', 'localhost'}

# 分表：类型 → 表名；表名 → table_id
TABLE_IDS = CFG.get('tables') or {'喂养': TABLE_ID}
KIND_TABLE = {'喂奶': '喂奶', '吐奶': '吐奶', '辅食': '辅食&喝水', '喝水': '辅食&喝水', '其他': '辅食&喝水',
              '吸奶': '吸奶', '泵奶': '吸奶',
              '尿尿': '排泄', '便便': '排泄',
              '睡眠': '睡眠', '醒来': '睡眠',
              '体温': '生长', '体重': '生长', '身高': '生长'}
# 表名即类型：这些表没有「类型」字段，读出来按表名补
TABLE_KIND = {'喂奶': '喂奶', '吐奶': '吐奶', '吸奶': '吸奶', '泵奶': '吸奶', '睡眠': '睡眠'}
# 每张表实际有哪些可写字段（写之前必须过滤，否则跨表字段会报错）
TABLE_FIELDS = {
    '喂奶': ['记录时间', '喂养方式', '奶种', '奶量(ml)', '时长(分钟)', '侧别', '原话', '来源'],
    '辅食&喝水': ['记录时间', '类型', '食物', '水量(ml)', '原话', '来源'],
    '吐奶': ['记录时间', '原话', '来源'],
    '排泄': ['记录时间', '类型', '原话', '来源'],
    '睡眠': ['记录时间', '结束时间', '原话', '来源'],
    '生长': ['记录时间', '类型', '体温(℃)', '体重(kg)', '身高(cm)', '原话', '来源'],
    '吸奶': ['记录时间', '毫升(ml)', '侧别', '时长(分钟)', '原话', '来源'],
}

TIMELINE_FILE = HERE / 'timeline.html'
_tok = {'v': None, 'at': 0}
_cache = {'rows': [], 'at': 0}
_lock = threading.Lock()


def _req(url, data=None, headers=None, timeout=10, method=None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={'Content-Type': 'application/json', **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def token():
    with _lock:
        if _tok['v'] and time.time() - _tok['at'] < 6000:
            return _tok['v']
        r = _req('https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal',
                 {'app_id': APP_ID, 'app_secret': APP_SECRET})
        if r.get('code') != 0:
            raise RuntimeError(f"取 token 失败: {r}")
        _tok['v'], _tok['at'] = r['tenant_access_token'], time.time()
        return _tok['v']


TOKEN_BAD = (99991663, 99991661, 99991664, 99991668, 20005)


def api(method, path, data=None, timeout=12):
    """飞书返回 4xx 时把错误体也解析出来，便于日志和播报里看到真实原因。

    token 被飞书判无效时，丢掉缓存重取一次再重试（否则会一直用死 token）。
    """
    r = {'code': -1, 'msg': 'no attempt'}
    for attempt in range(2):
        try:
            r = _req(f'https://open.feishu.cn/open-apis{path}', data,
                     {'Authorization': f'Bearer {token()}'}, timeout=timeout, method=method)
        except urllib.error.HTTPError as e:
            try:
                r = json.loads(e.read())
            except Exception:
                r = {'code': -1, 'msg': f'HTTP {e.code}'}
        except Exception as e:
            r = {'code': -1, 'msg': str(e)[:120]}
        if r.get('code') in TOKEN_BAD and attempt == 0:
            _tok['v'] = None
            print('token 失效，重取后重试', r.get('code'), flush=True)
            continue
        return r
    return r


def ha_webhook(hook, payload):
    try:
        body = json.dumps(payload).encode()
        req = urllib.request.Request(f'{HA}/api/webhook/{hook}', data=body,
                                     headers={'Content-Type': 'application/json'})
        urllib.request.urlopen(req, timeout=5).read()   # HA 回 200 空体，不解析
        return True
    except Exception as e:
        print('HA webhook 失败', hook, e, flush=True)
        return False


def announce(payload, hook, data):
    """让小爱播报。来源是「小智」时跳过 —— 小智自己会念，别让两个音箱同时说话。

    只挡「播报」；baby_feishu_record 这类回灌基准仍然照发，提醒计时才不受影响。
    """
    if (payload.get('source') or '') == '小智':
        return
    ha_webhook(hook, data)


_say_last = {'text': '', 'at': 0.0}


def _say_window():
    """播报时段，配置在 xiaozhi.say_hours（默认 08:00-21:00），支持跨零点。"""
    rng = (XZ_CFG.get('say_hours') or '08:00-21:00').strip()
    try:
        a, b = rng.split('-')[:2]
        sh, sm = [int(x) for x in a.strip().split(':')[:2]]
        eh, em = [int(x) for x in b.strip().split(':')[:2]]
    except Exception:
        sh, sm, eh, em = 8, 0, 21, 0
    return f'{sh:02d}:{sm:02d}-{eh:02d}:{em:02d}'


def _in_say_window(now=None):
    now = now or dt.datetime.now()
    rng = _say_window()
    a, b = rng.split('-')
    sh, sm = [int(x) for x in a.split(':')]
    eh, em = [int(x) for x in b.split(':')]
    cur = now.hour * 60 + now.minute
    s, e = sh * 60 + sm, eh * 60 + em
    return (s <= cur <= e) if s <= e else (cur >= s or cur <= e)


def say(text):
    """让小爱音箱念一段话（小智的嘴）。只负责播报，不写任何数据。"""
    text = ' '.join(str(text or '').split())          # 去换行和多空格
    if not text:
        return {'ok': False, 'error': '空文本，没有播报'}
    if len(text) > 60:
        text = text[:60]
    if not _in_say_window():
        return {'ok': False, 'skipped': 'quiet-hours',
                'error': f"静默时段（{_say_window()}），这句没播：{text}"}
    now = time.time()
    if text == _say_last['text'] and now - _say_last['at'] < 30:   # 30 秒内同文不重复喊
        return {'ok': True, 'dedup': True, 'text': text}
    ok = ha_webhook('xiaozhi_say', {'text': text})
    if ok:
        _say_last['text'], _say_last['at'] = text, now
        print(f'小智代播 → 小爱：{text}', flush=True)
    return {'ok': bool(ok), 'text': text, 'shown': ok}


def _clamp(v, lo, hi, default):
    try:
        v = type(default)(v)
    except Exception:
        return default
    return max(lo, min(hi, v))


def _hhmm(v, default):
    try:
        h, m = str(v).split(':')[:2]
        h, m = int(h), int(m)
        if 0 <= h < 24 and 0 <= m < 60:
            return f'{h:02d}:{m:02d}'
    except Exception:
        pass
    return default


def save_remind(body):
    """保存小爱喂奶提醒设置：写 bridge_config.json，并推给 HA 的辅助实体。"""
    cur = REMIND
    enabled = body.get('enabled', cur['enabled'])
    if isinstance(enabled, str):
        enabled = enabled.lower() in ('1', 'true', 'on', 'yes')
    update = {
        'enabled': bool(enabled),
        'minutes': _clamp(body.get('minutes', cur['minutes']), 30, 720, 180),
        'start': _hhmm(body.get('start', cur['start']), '08:00'),
        'end': _hhmm(body.get('end', cur['end']), '20:00'),
        'cooldown': _clamp(body.get('cooldown', cur['cooldown']), 10, 240, 60),
    }
    REMIND.update(update)
    try:
        raw = json.loads(CFG_PATH.read_text(encoding='utf-8'))
        raw['remind'] = REMIND
        tmp = CFG_PATH.with_suffix(CFG_PATH.suffix + '.tmp')
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(CFG_PATH)
    except Exception as e:
        print('保存提醒设置失败', e, flush=True)
    ha_webhook('baby_remind_set', {
        'enabled': update['enabled'], 'minutes': update['minutes'],
        'start': update['start'] + ':00', 'end': update['end'] + ':00',
        'cooldown': update['cooldown'],
    })
    return {'ok': True, 'remind': REMIND}


def to_dt(v):
    if not v:
        return None
    if isinstance(v, (int, float)):
        return dt.datetime.fromtimestamp(v / 1000)
    return dt.datetime.fromisoformat(str(v).replace('/', '-')[:16])


def to_ms(v):
    """把 'YYYY-MM-DD HH:MM' 或 datetime 转成飞书日期字段需要的毫秒整数。"""
    d = to_dt(v)
    return int(d.timestamp() * 1000) if d else None


FIELDS = ['记录时间', '结束时间', '类型', '喂养方式', '奶种', '奶量(ml)', '毫升(ml)', '时长(分钟)', '侧别',
          '水量(ml)', '食物', '体温(℃)', '体重(kg)', '身高(cm)', '原话']


def eff_kind(item):
    """记录的实际类型：有「类型」字段就用它，否则按所在表名补（喂奶/吐奶/吸奶表）。"""
    return item.get('类型') or TABLE_KIND.get(item.get('表'))


def _infer_feed_kind(x):
    """喂养表里手动补录没填「类型」的行：按原话/数值补一个，避免被时间轴漏掉。"""
    raw = x.get('原话') or ''
    if '吐奶' in raw:
        return '吐奶'
    if x.get('奶量(ml)') or x.get('侧别') or x.get('奶种') or x.get('时长(分钟)'):
        return '喂奶'
    return None


def _read_table(name, tid):
    """读一张表（自动翻页，每页 200 条；表超过 200 行也不会漏最新记录）。空表的 items 可能是 null，必须兜住。"""
    items = []
    page_token = None
    seen_tokens = set()
    while True:
        got = None
        for attempt in range(3):
            try:
                q = f'/bitable/v1/apps/{BASE_TOKEN}/tables/{tid}/records?page_size=200'
                if page_token:
                    q += f'&page_token={urllib.parse.quote(page_token)}'
                r = api('GET', q, timeout=25)
                if r.get('code') in (1254607, 1254291, 1254002):
                    print(f'读表未就绪 {name}，重试', flush=True)
                    time.sleep(1.5 + attempt)
                    continue
                if r.get('code') != 0:
                    print(f'读表失败 {name} {r}', flush=True)
                    if items:            # 已经拿到前面几页就先用着
                        break
                    return None
                got = r.get('data') or {}
                break
            except Exception as e:
                print(f'读表异常 {name} 第{attempt + 1}次 {e}', flush=True)
                time.sleep(2 + attempt * 2)
        if got is None:
            if not items:
                return None
            break
        items.extend(got.get('items') or [])
        if not got.get('has_more'):
            break
        page_token = got.get('page_token')
        if not page_token or page_token in seen_tokens:
            break
        seen_tokens.add(page_token)
    out = []
    for it in items:
        f = it.get('fields', {})
        item = {'record_id': it['record_id'], '表': name}
        for k in FIELDS:
            v = f.get(k)
            if isinstance(v, list) and v:
                v = v[0] if isinstance(v[0], str) else (v[0].get('text') or v[0].get('name'))
            if k in ('奶量(ml)', '水量(ml)', '时长(分钟)', '体温(℃)', '体重(kg)', '身高(cm)') and v not in (None, ''):
                try:
                    v = float(v)
                except Exception:
                    v = None
            item[k] = v
        if not item.get('类型') and name in TABLE_KIND:
            item['类型'] = TABLE_KIND[name]
        elif name == '辅食&喝水' and not item.get('类型'):
            item['类型'] = '其他'
        out.append(item)
    return out


_tcache = {}          # 每张表独立缓存：{表名: {'rows': [...], 'at': ts}}
# periodic 每分钟刷一遍；万一某几轮全失败（飞书偶发 1254002），页面来取数时按表催一次，
# 这样手动在飞书里补的记录也能在 1 分钟内自己进来，不用等下一轮或重启。
CACHE_STALE = 60      # 缓存超过这么久，就认为该更新
BOOST_GAP = 45        # 同一张表两次催刷新至少隔这么久，避免多端页面把飞书压爆
BOOST_TABLES = ('喂奶', '吸奶', '睡眠', '排泄')
_boost_at = {}


def boost_refresh(name):
    now = time.time()
    if now - _boost_at.get(name, 0) < BOOST_GAP:
        return
    c = _tcache.get(name)
    if c and now - c.get('at', 0) < CACHE_STALE:
        return
    _boost_at[name] = now
    threading.Thread(target=_refresh_one, args=(name,), daemon=True).start()
# 飞书单请求 3~11 秒浮动，所以不在请求路径上读网络：后台线程并行刷新，读写都只碰缓存。
CACHE_TTL = 300


def _store(name, rs):
    _tcache[name] = {'rows': rs, 'at': time.time()}


def _refresh_one(name):
    """单表刷新失败（网络抖动/权限/token）不覆盖旧缓存，也不拖垮其他表。"""
    try:
        rs = _read_table(name, TABLE_IDS[name])
        if rs is None:
            print('保留旧缓存', name, flush=True)
            return
        _store(name, rs)
    except Exception as e:
        print('刷新失败', name, str(e)[:80], flush=True)


def refresh_all():
    """后台刷新，两路并发 + 错峰，避免四路一起把 TLS 挤到超时。"""
    q = list(TABLE_IDS)

    def worker(i):
        time.sleep(i * 0.4)
        while True:
            with q_lock:
                if not q:
                    return
                name = q.pop()
            _refresh_one(name)

    q_lock = threading.Lock()
    # 并发降到 1 路：飞书对同一个 Base 并发读很敏感（1254002 Fail），一轮刷完约十几秒
    ths = [threading.Thread(target=worker, args=(i,)) for i in range(1)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()


def _table_rows(name, force=False, network=True):
    c = _tcache.get(name)
    if c and not force:
        return c['rows']            # 有缓存就用，过期也先用，等后台刷新
    if not network:
        return []                   # 语音请求路径上绝不读网络
    rs = _read_table(name, TABLE_IDS[name])
    _store(name, rs)
    return rs


def rows(force=False, network=False):
    out = []
    for name in TABLE_IDS:
        out.extend(_table_rows(name, force, network))
    return out


def key(item):
    return (eff_kind(item), to_dt(item.get('记录时间')) and
            to_dt(item['记录时间']).strftime('%Y-%m-%d %H:%M'),
            item.get('奶量(ml)') or 0, item.get('毫升(ml)') or 0, item.get('体温(℃)') or 0,
            item.get('体重(kg)') or 0, item.get('身高(cm)') or 0,
            item.get('时长(分钟)') or 0, item.get('侧别') or '',
            (item.get('原话') or '').strip())


SLEEP_MAX_MIN = 18 * 60        # 单段睡眠上限（分钟），超过多半是忘了说「醒了」
SLEEP_OPEN_HOURS = 14          # 未闭合超过这么久，视为历史遗留，不再配对/提醒
SLEEP_REMIND_HOURS = 6         # 未闭合多久开始提醒补说
SLEEP_REMIND_DAY = (9, 19)     # 只在这些整点之间提醒；20:00–08:59 一律不响
SLEEP_REMIND_HARD = (8, 19)    # 硬上限：配置怎么写都不许跨进夜里
SLEEP_AUTO_MIN = 10           # 入睡不足这么久就记了喂奶，视为奶睡/加喂，不自动结束这一觉
_reminded = set()              # 已提醒过的睡眠记录，避免反复播报


def fmt_mins(m):
    h, m = divmod(int(m), 60)
    if h and m:
        return f'{h}小时{m}分钟'
    if h:
        return f'{h}小时'
    return f'{m}分钟'


def _open_sleep():
    """最近一条还没闭合的睡眠：写了入睡时间，但没有结束时间也没有时长。"""
    now = dt.datetime.now()
    cand = [x for x in _table_rows('睡眠')
            if eff_kind(x) == '睡眠' and to_dt(x.get('记录时间'))
            and not x.get('结束时间') and not x.get('时长(分钟)')
            and (now - to_dt(x['记录时间'])).total_seconds() <= SLEEP_OPEN_HOURS * 3600]
    if not cand:
        return None
    return max(cand, key=lambda x: to_dt(x['记录时间']))


def _put_sleep_end(op, end):
    """给一条未闭合睡眠补上结束时间；时长由飞书公式算，缓存里同步写一份让页面立刻能读到。"""
    start = to_dt(op.get('记录时间'))
    if not start or not end or end <= start:
        return 0
    mins = int(round((end - start).total_seconds() / 60))
    tid = TABLE_IDS['睡眠']
    r = api('PUT', f'/bitable/v1/apps/{BASE_TOKEN}/tables/{tid}/records/{op["record_id"]}',
            {'fields': {'结束时间': to_ms(end)}})
    if r.get('code') != 0:
        return 0
    op['结束时间'] = to_ms(end)      # 同步缓存，问答和页面立刻能读到
    op['时长(分钟)'] = float(mins)
    return mins


def close_sleep(payload):
    """「宝宝醒了」：把最近一条未闭合的睡眠补上结束时间和时长，并播报睡了多久。

    不写单独「醒来」行 —— 睡眠表一行就是一段睡眠。
    """
    end = to_dt(payload.get('time')) or dt.datetime.now()
    op = _open_sleep()
    if not op:
        return {'ok': True, 'closed': False, 'reason': '没有未闭合的睡眠记录'}
    start = to_dt(op['记录时间'])
    mins = int(round((end - start).total_seconds() / 60))
    if mins <= 0:
        return {'ok': False, 'closed': False, 'error': '醒来时间早于入睡时间，没改'}
    if mins > SLEEP_MAX_MIN:
        announce(payload, 'baby_warn', {'text': '宝宝这一段睡得有点久，是不是忘了说醒来？这次先不自动算，你看一下记录。'})
        return {'ok': True, 'closed': False, 'reason': f'跨度 {mins} 分钟，超过上限，未闭合'}
    if not _put_sleep_end(op, end):
        announce(payload, 'baby_warn', {'text': '这次睡眠时长没算上，请再说一遍「宝宝醒了」。'})
        return {'ok': False, 'error': '补结束时间失败'}
    announce(payload, 'baby_answer', {'text': f'宝宝醒了，这次睡了{fmt_mins(mins)}。'})
    print(f'睡眠闭合 {op["record_id"]} {fmt_mins(mins)}', flush=True)
    return {'ok': True, 'closed': True, 'minutes': mins, 'record_id': op['record_id']}


def end_sleep_on_wake(end_dt, kind='喂奶'):
    """正睡着的时候记了喂奶/辅食，说明这一觉已经醒了：把睡眠结束在那一刻。

    入睡不足 SLEEP_AUTO_MIN 分钟就吃，多半是边吃边睡（奶睡），不当成醒了。
    """
    op = _open_sleep()
    if not op:
        return None
    start = to_dt(op.get('记录时间'))
    if not start or end_dt <= start:
        return None
    mins = int(round((end_dt - start).total_seconds() / 60))
    if mins < SLEEP_AUTO_MIN or mins > SLEEP_MAX_MIN:
        return None
    got = _put_sleep_end(op, end_dt)
    if not got:
        print(f'{kind}自动结束睡眠失败', flush=True)
        return None
    print(f'{kind}自动结束睡眠 {op["record_id"]} {fmt_mins(got)}', flush=True)
    return {'record_id': op['record_id'], 'minutes': got}


SIDE_FIXUPS = (('又', '右'), ('佑', '右'), ('测', '侧'), ('策', '侧'),
              ('册', '侧'), ('恻', '侧'), ('佐', '左'))


def infer_side(raw):
    """从原话里认左右侧，容错小爱常犯的同音字：又侧/右测/左册/又策…"""
    s = str(raw or '')
    for a, b in SIDE_FIXUPS:
        s = s.replace(a, b)
    if re.search(r'[双两][侧边乳胸]', s):
        return '双侧'
    if re.search(r'左[侧边乳胸面]', s):
        return '左侧'
    if re.search(r'右[侧边乳胸面]', s):
        return '右侧'
    return ''


MILK_FORMULA = re.compile(r'奶粉|配方奶|配方奶粉|配方')


FOOD_WORDS = ('米糊', '米粉', '果泥', '苹果', '香蕉', '南瓜', '胡萝卜', '粥', '面条', '蛋黄', '土豆',
              '西兰花', '牛油果', '梨', '桃', '蓝莓', '酸奶', '饼干', '馒头', '饺子', '肉泥', '鱼')


def infer_food(raw):
    """从原话里挑第一个提到的食物名，挑不到就留空（细节还在原话里）。"""
    t = str(raw or '')
    for w in FOOD_WORDS:
        if w in t:
            return w
    return ''


def infer_milk(raw):
    """配方奶关键词命中记配方奶，其余默认母乳"""
    return '配方奶' if MILK_FORMULA.search(str(raw or '')) else '母乳'


CN_DIGIT = {'零': 0, '〇': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
            '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}
# 体重用的小数解析：6.5 / 三点三五 / 三点三八（没单位时按公斤）
W_NUM = r'([0-9]+(?:\.[0-9]+)?|[零〇一二两三四五六七八九十]+点[零〇一二两三四五六七八九]+|[零〇一二两三四五六七八九十百]+)'
W_UNIT = re.compile(W_NUM + r'\s*(公斤|千克|kg|KG|斤|克)\s*(半)?')
W_NAKED = re.compile(r'(?:体重|重量|多重|称重|称了|秤了)[是为有约]?\s*' + W_NUM + r'\s*(斤|公斤|千克|kg|KG)?')
W_KG = {'公斤': 1.0, '千克': 1.0, 'kg': 1.0, 'KG': 1.0, '斤': 0.5, '克': 0.001}


def _cn_to_float(tok):
    """'三点三八' → 3.38；'3.5' / '三点五' / '十二' 都吃。"""
    tok = str(tok or '').strip()
    if not tok:
        return 0.0
    if '点' in tok:
        ip, fp = tok.split('点', 1)
        iv = _cn_to_float(ip) if ip else 0.0
        fv, div = 0.0, 1.0
        for ch in fp:
            div *= 10
            fv += ((int(ch) if ch.isdigit() else CN_DIGIT.get(ch, 0)) / div)
        return iv + fv
    if any(c.isdigit() for c in tok):
        try:
            return float(tok)
        except ValueError:
            return 0.0
    # 中文整数（一/十/十二/一百五 这种）
    ns, sec, num, unit, zeroed = 0, 0, -1, 1, False
    for ch in tok:
        if ch in ('零', '〇'):
            zeroed, num = True, -1
        elif ch in CN_DIGIT:
            num = CN_DIGIT[ch]
        elif ch == '十':
            sec += (num if num >= 0 else 1) * 10
            num, unit = -1, 10
        elif ch == '百':
            sec += (num if num >= 0 else 1) * 100
            num, unit = -1, 100
    base = ns + sec
    if num == -1:
        return float(base)
    if zeroed:
        return float(base + num)
    if unit > 10 and sec > 0:
        return float(base + num * (unit // 10))
    return float(base + num)


def parse_weight(raw):
    """从原话里抠体重，返回公斤数；抠不到返回 0。小爱常把「三点三八」听成数字串，这里统一兜住。"""
    t = str(raw or '')
    m = W_UNIT.search(t)
    if m:
        v = _cn_to_float(m.group(1))
        if m.group(3) == '半':
            v += 0.5
        kg = v * W_KG.get(m.group(2), 1.0)
        return round(kg, 3) if 0.5 <= kg <= 30 else 0.0
    m = W_NAKED.search(t)          # 「宝宝体重三点三八」没带单位，按公斤算
    if m:
        kg = _cn_to_float(m.group(1)) * W_KG.get(m.group(2) or '公斤', 1.0)
        return round(kg, 3) if 0.5 <= kg <= 30 else 0.0
    return 0.0


def create(payload):
    kind = payload.get('kind')
    if kind == '泵奶':
        kind = '吸奶'          # 旧说法/旧自动化仍会传「泵奶」，统一按「吸奶」落库
    # 小爱把「吸奶」常听成「洗脸 / 洗奶 / 稀奶」：带毫升数、又不是宝宝，就按吸奶兜回来
    raw0 = payload.get('raw') or ''
    if kind in ('其他', '喂奶') and re.search(r'(?:洗脸|洗奶|洗乃|稀奶|洗来|西来|吸赖|新奶|西奶|心奶|辛奶|星奶|信奶)', raw0) \
            and '毫升' in raw0 and not re.search(r'宝宝|宝贝|娃|孩子|悦悦|玥玥|月月', raw0):
        m0 = re.search(r'(\d{2,3})\s*毫升', raw0)
        if m0:
            print(f"吸奶兜底：{raw0} → 吸奶 {payload.get('amt') or m0.group(1)}ml", flush=True)
            payload = {**payload, 'kind': '吸奶', 'amt': payload.get('amt') or float(m0.group(1))}
            kind = '吸奶'
    # 小智/小爱把「妈妈吸奶」误选成 record_feed（喂奶）时兜回来：
    # 原话主语是妈妈/老婆、带多少毫升、又没有任何「宝宝/喂/喝/吃」的字眼 → 一定是吸奶
    if kind == '喂奶' and payload.get('amt') and re.search(r'妈妈|老婆|媳妇|太太|宝妈|孩儿?他妈', raw0) \
            and not re.search(r'宝宝|宝贝|娃|孩子|悦悦|玥玥|月月|喂|喝|吃', raw0):
        print(f"吸奶兜底(妈妈主语)：{raw0} → 吸奶 {payload.get('amt')}ml", flush=True)
        payload = {**payload, 'kind': '吸奶'}
        kind = '吸奶'
    if kind == '醒来':
        return close_sleep(payload)
    when = payload.get('time')
    tname = KIND_TABLE.get(kind, '辅食&喝水')
    tid = TABLE_IDS.get(tname)
    if not tid:
        return {'ok': False, 'error': f'没有「{tname}」这张表'}
    end_dt = to_dt(when) or dt.datetime.now()
    when_dt = end_dt
    if kind == '睡眠' and payload.get('minutes'):
        when_dt = end_dt - dt.timedelta(minutes=int(payload['minutes']))   # 直接报了时长，回溯成完整一段
    when_norm = when_dt.strftime('%Y-%m-%d %H:%M')
    source = (payload.get('source') or '小爱').strip() or '小爱'
    f = {'记录时间': to_ms(when_dt), '类型': kind, '原话': payload.get('raw', ''), '来源': source}
    if kind == '睡眠' and payload.get('minutes'):
        f['结束时间'] = to_ms(end_dt)
    if payload.get('amt'):
        amt_field = '水量(ml)' if kind == '喝水' else ('毫升(ml)' if kind == '吸奶' else '奶量(ml)')
        f[amt_field] = float(payload['amt'])
    if payload.get('value') is not None:
        if kind == '体温':
            f['体温(℃)'] = float(payload['value'])
        elif kind == '体重':
            f['体重(kg)'] = float(payload['value'])
        elif kind == '身高':
            f['身高(cm)'] = float(payload['value'])
    if kind == '体重':
        # 以原话为准再抠一遍：自动化那边把「三点三八」抠成 0 / 5 的坑在这里兜住
        wt = parse_weight(payload.get('raw'))
        if wt > 0 and wt != f.get('体重(kg)'):
            print(f"体重按原话重算 {f.get('体重(kg)')} → {wt}「{payload.get('raw')}」", flush=True)
            f['体重(kg)'] = wt
    if payload.get('minutes') and tname != '睡眠':   # 睡眠时长是飞书公式列，不写
        f['时长(分钟)'] = int(payload['minutes'])
    side = payload.get('side') or infer_side(payload.get('raw'))
    if not side and kind == '吸奶':
        side = '双侧'          # 吸奶没说侧别时默认双侧
    if not side and kind == '喂奶' and int(payload.get('minutes') or 0) > 0:
        side = '双侧'          # 喂奶报了时长但没说哪侧，默认双侧
    if side:
        f['侧别'] = side
    if kind == '喂奶':
        f['奶种'] = payload.get('milk') or infer_milk(payload.get('raw'))   # 默认母乳
        # 亲喂 / 瓶喂：有毫升数就是瓶喂，只有时长或侧别就是亲喂
        if f.get('奶量(ml)'):
            f['喂养方式'] = '瓶喂'
        elif f.get('时长(分钟)') or f.get('侧别'):
            f['喂养方式'] = '亲喂'
        # 脏数据：既没奶量也没时长/侧别（小爱只听到「宝宝喝奶」之类），不值得留一条空记录
        if not (f.get('奶量(ml)') or f.get('时长(分钟)') or f.get('侧别')):
            print(f"跳过喂奶脏数据 {when_norm}「{f.get('原话') or ''}」", flush=True)
            return {'ok': True, 'skipped': True, 'reason': '喂奶既没有奶量也没有时长/侧别'}
    if kind in ('辅食', '其他'):
        food = infer_food(payload.get('raw'))
        if food:
            f['食物'] = food

    allowed = set(TABLE_FIELDS.get(tname, []))
    f = {k: v for k, v in f.items() if k in allowed and v not in (None, '', [])}

    # 去重：类型 + 分钟 + 关键数值
    new_key = (kind, when_norm, f.get('奶量(ml)') or 0, f.get('毫升(ml)') or 0, f.get('体温(℃)') or 0,
               f.get('体重(kg)') or 0, f.get('身高(cm)') or 0, f.get('时长(分钟)') or 0,
               f.get('侧别') or '', (f.get('原话') or '').strip())
    for it in _table_rows(tname):
        if key(it) == new_key:
            return {'ok': True, 'dedup': True, 'record_id': it['record_id']}

    # 同一条语音被「状态 + 事件」两个触发各跑一次时，时刻会差几十秒，
    # 上面按到分钟的精确比较会漏判，这里按「原话 + 数值」在 5 分钟内再兜一层
    raw_txt = (f.get('原话') or '').strip()
    if raw_txt:
        amt_self = f.get('奶量(ml)') or f.get('毫升(ml)') or f.get('水量(ml)') or 0
        for it in _table_rows(tname):
            if (it.get('原话') or '').strip() != raw_txt:
                continue
            if eff_kind(it) != kind:
                continue
            prev = to_dt(it.get('记录时间'))
            if not prev or abs((when_dt - prev).total_seconds()) > 300:
                continue
            amt_prev = it.get('奶量(ml)') or it.get('毫升(ml)') or it.get('水量(ml)') or 0
            if float(amt_prev or 0) != float(amt_self or 0):
                continue
            if int(it.get('时长(分钟)') or 0) != int(f.get('时长(分钟)') or 0):
                continue
            print(f'判重命中 {kind} {when_norm} 原话「{raw_txt}」', flush=True)
            return {'ok': True, 'dedup': True, 'window': True, 'record_id': it['record_id']}

    print(f'记录 {kind} {when_norm} 数值={f.get("奶量(ml)") or f.get("毫升(ml)") or 0} 侧={f.get("侧别") or "-"} 原话「{raw_txt}」', flush=True)
    last_err = None
    for attempt in range(3):          # 首次 + 重试 2 次
        try:
            r = api('POST', f'/bitable/v1/apps/{BASE_TOKEN}/tables/{tid}/records',
                    {'fields': f})
            if r.get('code') == 0:
                # 写成功后直接把这条塞进本地缓存，不再为刷新回读网络
                rec = (r.get('data') or {}).get('record') or {}
                item = {'record_id': rec.get('record_id'), '表': tname}
                for k in FIELDS:
                    item[k] = f.get(k)
                _tcache.setdefault(tname, {'rows': [], 'at': time.time()})['rows'].append(item)
                ha_webhook('baby_feishu_record', {'type': kind, 'time': when_dt.strftime('%Y-%m-%d %H:%M')})
                announce(payload, 'baby_ok', {'type': kind, 'time': when_norm})   # 只有真写成功了才出声确认
                res = {'ok': True, 'record_id': rec.get('record_id'), 'kind': kind,
                       'table': tname, 'attempt': attempt}
                if kind in ('喂奶', '辅食'):
                    # 睡着的时候吃奶/吃辅食 = 已经醒了，顺手把这一觉结束在那一刻
                    closed = end_sleep_on_wake(when_dt, kind)
                    if closed:
                        res['sleep_closed'] = closed
                return res
            last_err = r
        except Exception as e:
            last_err = str(e)
        time.sleep(0.6 * (attempt + 1))
    announce(payload, 'baby_warn', {'text': f'这次没记上：{kind} {when_dt:%Y-%m-%d %H:%M}。请再说一遍。'})
    return {'ok': False, 'error': str(last_err)[:200]}


# ---------------- 改 / 删记录（给小智的 update_record / delete_record 用） ----------------
# 放在桥里而不是小智进程里：缓存只有一份，改完立刻在时间轴上可见，不用等下一轮刷新。
MOD_KINDS = ('喂奶', '吸奶', '吐奶', '尿尿', '便便', '睡眠', '体温', '体重', '身高')
MOD_ALIAS = {'泵奶': '吸奶', '大便': '便便', '小便': '尿尿', '便': '便便', '尿': '尿尿',
             '睡觉': '睡眠', '入睡': '睡眠', '奶': '喂奶', '喂': '喂奶', '亲喂': '喂奶', '瓶喂': '喂奶',
             '吃奶': '喂奶', '喝奶': '喂奶', '吸奶量': '吸奶', '呕吐': '吐奶'}


def _numv(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _mod_kind(k):
    k = (k or '').strip()
    return MOD_ALIAS.get(k, k)


_PERIOD_CLOCK = {'凌晨': (0, 6), '早上': (5, 9), '早晨': (5, 9), '清晨': (5, 9),
                 '上午': (6, 12), '中午': (11, 14), '下午': (12, 18), '傍晚': (17, 19),
                 '晚上': (18, 24), '晚间': (18, 24), '夜里': (18, 24), '夜晚': (18, 24),
                 '半夜': (22, 30), '深夜': (22, 30),
                 '早': (5, 9), '午': (11, 14), '晚': (18, 24), '夜': (18, 24)}
_PERIOD_KEYS = sorted(_PERIOD_CLOCK, key=len, reverse=True)
_PM_WORDS = ('下午', '傍晚', '晚上', '晚间', '夜里', '夜晚', '晚', '夜')


def _split_day(s):
    """剥掉开头/中间的日子词，返回 (相对今天的天数 或 None, 剩余文本)。"""
    for w, off in (('大前天', -3), ('前天', -2), ('昨天', -1)):
        if w in s:
            return off, s.replace(w, '', 1).strip()
    if s.startswith('昨'):
        return -1, s[1:].strip()
    for w, off in (('今天', 0), ('今日', 0)):
        if w in s:
            return off, s.replace(w, '', 1).strip()
    if s.startswith('今'):
        return 0, s[1:].strip()
    return None, s


def _period_in(rest):
    """剩余文本里含哪个时段词（取最长匹配，避免「下午」被「午」抢掉）。"""
    for k in _PERIOD_KEYS:
        if k in rest:
            return k
    return None


def _parse_at(v, now=None):
    """把口语时间落成一个具体时刻：'09:16' / '9点05' / '09:16:30' / '2027-01-01 09:16' /
    '今天 9:16' / '昨天 21:00' / '下午3:05' / '昨晚9点'。
    只给 HH:MM 时取最近的那个时刻（比现在晚 10 分钟以上就算昨天）。看不懂返回 None。"""
    if not v:
        return None
    now = now or dt.datetime.now()
    s = str(v).strip().replace('点', ':').replace('时', ':').replace('：', ':')
    s = re.sub(r'[分秒]$', '', s)
    day_off, s = _split_day(s)
    period = None
    for k in _PERIOD_KEYS:               # 带时段前缀的时刻：下午3:05 / 昨晚9:00
        if s.startswith(k):
            period, s = k, s[len(k):].strip()
            break
    m = re.match(r'^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})[ T](\d{1,2}):?(\d{2})?$', s)
    if m:
        try:
            return dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                               int(m.group(4)), int(m.group(5) or 0))
        except ValueError:
            return None
    m = re.match(r'^(\d{1,2}):(\d{2})?$', s)
    if m:
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        if h > 23 or mi > 59:
            return None
        if period in _PM_WORDS and h < 12:
            h += 12
        elif period == '中午' and h < 11:
            h += 12
        elif period in ('凌晨', '半夜', '深夜') and h == 12:
            h = 0
        base = (now + dt.timedelta(days=day_off or 0)).date()
        t = dt.datetime.combine(base, dt.time(h, mi))
        if day_off is None and period is None and t > now + dt.timedelta(minutes=10):
            t -= dt.timedelta(days=1)        # 说「23:50」而现在才 00:10 → 是昨晚
        return t
    try:
        return to_dt(str(v))
    except Exception:
        return None


def _parse_window(v, now=None):
    """模糊时段落成区间：'昨天下午' / '昨晚' / '今天上午' / '昨天' / '半夜'。
    返回 (start, end, 中文标签)，区间左闭右开；识别不了返回 None。"""
    if not v:
        return None
    now = now or dt.datetime.now()
    s = str(v).strip().replace('：', ':')
    day_off, rest = _split_day(s)
    period = _period_in(rest) if rest else None
    if day_off is None and period is None:
        return None
    day_off = day_off or 0
    base = (now + dt.timedelta(days=day_off)).replace(hour=0, minute=0, second=0, microsecond=0)
    if period is None:                    # 只说了「昨天」→ 整天
        start, end = base, base + dt.timedelta(days=1)
        label = ''
    else:
        h1, h2 = _PERIOD_CLOCK[period]
        start, end = base + dt.timedelta(hours=h1), base + dt.timedelta(hours=h2)
        label = period
        # 凌晨说「半夜/深夜」多半指刚过去的那晚，不是今晚
        if period in ('半夜', '深夜') and now.hour < 12 and day_off == 0:
            start -= dt.timedelta(days=1)
            end -= dt.timedelta(days=1)
    dayname = {0: '今天', -1: '昨天', -2: '前天', -3: '大前天'}.get(day_off, f'{abs(day_off)}天前')
    label = {'早': '早上', '午': '中午', '晚': '晚上', '夜': '晚上'}.get(label, label)
    return start, end, dayname + label


def rec_summary(kind, x):
    """一句话描述一条记录，给播报和确认用：'14:11 亲喂30分钟'。"""
    t = to_dt(x.get('记录时间'))
    if not t:
        return (kind or '记录') + '（时间不明）'
    pre = t.strftime('%H:%M') if t.date() == dt.date.today() else t.strftime('%m-%d %H:%M')
    if kind == '喂奶':
        mode = x.get('喂养方式') or ''
        amt = x.get('奶量(ml)')
        mins = x.get('时长(分钟)')
        if amt:
            body = f'{mode or "瓶喂"}{int(round(float(amt)))}毫升'
            milk = x.get('奶种')
            if milk and milk != '母乳':
                body += str(milk)
        elif mins:
            body = f'{mode or "亲喂"}{int(mins)}分钟'
        else:
            body = mode or '喂奶'
        return f'{pre} {body}'
    if kind == '吸奶':
        bits = []
        if x.get('毫升(ml)'):
            bits.append(f'{int(round(float(x["毫升(ml)"])))}毫升')
        if x.get('时长(分钟)'):
            bits.append(f'{int(x["时长(分钟)"])}分钟')
        if x.get('侧别'):
            bits.append(str(x['侧别']))
        return f'{pre} 吸奶' + (' ' + '，'.join(bits) if bits else '')
    if kind == '睡眠':
        end = to_dt(x.get('结束时间'))
        if end:
            mins = x.get('时长(分钟)')
            m = int(mins) if mins is not None else int(round((end - t).total_seconds() / 60))
            return f'{pre} 睡到{end.strftime("%H:%M")}，{fmt_mins(m)}'
        return f'{pre} 入睡，还没结束'
    if kind in ('体温', '体重', '身高'):
        unit = {'体温': '度', '体重': '公斤', '身高': '厘米'}[kind]
        v = x.get('体温(℃)') if kind == '体温' else (x.get('体重(kg)') if kind == '体重' else x.get('身高(cm)'))
        val = '' if v in (None, '') else f' {float(v):g}{unit}'
        return f'{pre} {kind}{val}'
    return f'{pre} {kind}'


def _find_by_id(rid):
    for tname in TABLE_IDS:
        for x in _table_rows(tname):
            if x.get('record_id') == rid:
                return x
    return None


def _ensure_fresh(tnames, max_age=90):
    """定位前把太久没刷新的表当场刷一下（最多 ~5 秒），这样在飞书里刚手动改的也能立刻定位到。
    返回是否真的刷了。"""
    now = time.time()
    stale = [n for n in dict.fromkeys(tnames) if n in TABLE_IDS
             and (not _tcache.get(n) or now - _tcache[n].get('at', 0) > max_age)]
    for n in stale:
        _refresh_one(n)
    return bool(stale)


def _pick_by_moment(kind, pool, target, cand):
    """按具体时刻就近匹配：≤25 分钟且不歧义才选中；同一时刻 6 分钟内有多条算歧义。"""
    pool = sorted(pool, key=lambda p: abs((p[0] - target).total_seconds()))
    t0, x0 = pool[0]
    diff = abs((t0 - target).total_seconds()) / 60.0
    # 只有和最近那条时间几乎一样（6 分钟内）的才算歧义，否则选最近的那条：
    # 例如 14:11 和 14:20 两条，说「14:20」应该直接命中 14:20 那条
    tied = [cand(t, x) for t, x in pool
            if abs((t - t0).total_seconds()) <= 360 and abs((t - target).total_seconds()) / 60.0 <= 25]
    if diff <= 25 and len(tied) == 1:
        return {'ok': True, 'record_id': x0.get('record_id'), 'kind': kind, 'table': x0['表'],
                'at': t0.isoformat(timespec='minutes'), 'summary': rec_summary(kind, x0),
                'raw': x0.get('原话') or '', 'how': f'按时间就近匹配（差{int(round(diff))}分钟）'}
    if diff <= 25 and len(tied) > 1:
        return {'ok': True, 'found': len(tied), 'ambiguous': True, 'kind': kind,
                'reason': f'{target.strftime("%H:%M")} 附近有好几条{kind}', 'candidates': tied[:4]}
    return {'ok': True, 'found': 0, 'kind': kind,
            'reason': f'{target.strftime("%H:%M")} 附近没有{kind}记录',
            'candidates': [cand(t, x) for t, x in pool[:3]]}


def _pick_located(kind, pool, at, days, now):
    """从候选行里挑出用户说的那条；挑不出来就返回候选列表。"""
    def cand(t, x):
        return {'record_id': x.get('record_id'), 'at': t.isoformat(timespec='minutes'),
                'summary': rec_summary(kind, x), 'raw': (x.get('原话') or '')[:60]}

    if not pool:
        return {'ok': True, 'found': 0, 'kind': kind, 'reason': f'还没有{kind}记录'}
    if at:
        target = _parse_at(at, now)
        if target:
            return _pick_by_moment(kind, pool, target, cand)
        win = _parse_window(at, now)
        if win:
            start, end, label = win
            inside = sorted([(t, x) for t, x in pool if start <= t < end], key=lambda p: p[0])
            if len(inside) == 1:
                t0, x0 = inside[0]
                return {'ok': True, 'record_id': x0.get('record_id'), 'kind': kind, 'table': x0['表'],
                        'at': t0.isoformat(timespec='minutes'), 'summary': rec_summary(kind, x0),
                        'raw': x0.get('原话') or '', 'how': f'按{label}时段匹配'}
            if len(inside) > 1:
                return {'ok': True, 'found': len(inside), 'ambiguous': True, 'kind': kind,
                        'reason': f'{label}有{len(inside)}条{kind}',
                        'candidates': [cand(t, x) for t, x in inside[-4:]]}
            near = sorted(pool, key=lambda p: min(abs((p[0] - start).total_seconds()),
                                                  abs((p[0] - end).total_seconds())))
            return {'ok': True, 'found': 0, 'kind': kind,
                    'reason': f'{label}没有{kind}记录',
                    'candidates': [cand(t, x) for t, x in near[:3]]}
        # 时间完全没听懂：不一口回死，把该类最近 3 条摆出来让用户挑
        return {'ok': True, 'found': 0, 'kind': kind, 'reason': f'没听懂时间「{at}」',
                'candidates': [cand(t, x) for t, x in sorted(pool, key=lambda p: p[0], reverse=True)[:3]]}
    # 没给时间：最近一条（只认最近 days 天）
    recent = [(t, x) for t, x in pool if t >= now - dt.timedelta(days=days)]
    if not recent:
        return {'ok': True, 'found': 0, 'kind': kind, 'reason': f'最近{days}天没有{kind}记录'}
    t0, x0 = max(recent, key=lambda p: p[0])
    return {'ok': True, 'record_id': x0.get('record_id'), 'kind': kind, 'table': x0['表'],
            'at': t0.isoformat(timespec='minutes'), 'summary': rec_summary(kind, x0),
            'raw': x0.get('原话') or '', 'how': '最近一条'}


def locate_record(kind, at=None, record_id=None, days=3):
    """找到用户说的那条记录。

    - 给了 record_id：直接按 id 找；
    - 给了 at（'09:16' 之类）：在该类记录里就近匹配（≤25 分钟），多条都近就返回候选让人挑；
    - 都没给：取最近 days 天内这一类最新的一条。
    """
    if record_id:
        x = _find_by_id(record_id)
        if not x:
            return {'ok': False, 'error': '没找到这条记录，可能已经改过或删了'}
        k = eff_kind(x)
        return {'ok': True, 'record_id': record_id, 'kind': k, 'table': x['表'],
                'at': (to_dt(x.get('记录时间')) or dt.datetime.now()).isoformat(timespec='minutes'),
                'summary': rec_summary(k, x), 'raw': x.get('原话') or ''}
    kind = _mod_kind(kind)
    if kind not in MOD_KINDS:
        return {'ok': False, 'error': f'改删只支持这几种：{"、".join(MOD_KINDS)}'}
    tbl = KIND_TABLE.get(kind, '')
    did = _ensure_fresh([tbl])
    now = dt.datetime.now()

    def build():
        out = []
        for tname in TABLE_IDS:
            for x in _table_rows(tname):
                if eff_kind(x) != kind:
                    continue
                t = to_dt(x.get('记录时间'))
                if t:
                    out.append((t, x))
        return out

    res = _pick_located(kind, build(), at, days, now)
    if not res.get('record_id') and not did and tbl in TABLE_IDS:
        # 缓存是本轮之前刷的、又没定位到 → 强制读一次网络再找（手动刚在飞书里改过的情况）
        _refresh_one(tbl)
        res = _pick_located(kind, build(), at, days, now)
    return res


def _move_record(x, want, ch):
    """记错类型（喂奶↔吸奶）时整条挪表：在正确的表里新建一条，再删掉旧的。"""
    old_kind = eff_kind(x)
    old_rid = x['record_id']
    raw = x.get('原话') or ''
    t = to_dt(x.get('记录时间')) or dt.datetime.now()
    if ch.get('time'):
        nt = _parse_at(ch['time'], dt.datetime.now())
        if not nt:
            return {'ok': False, 'error': f'时间没听懂：{ch["time"]}'}
        t = nt
    amt = _numv(ch.get('amt')) if ch.get('amt') is not None else None
    if amt is None:
        amt = _numv(x.get('奶量(ml)') if old_kind == '喂奶' else x.get('毫升(ml)'))
    minutes = ch.get('minutes') if ch.get('minutes') is not None else x.get('时长(分钟)')
    side = ch.get('side') or x.get('侧别')
    p = {'kind': want, 'time': t.strftime('%Y-%m-%d %H:%M'), 'source': '小智', 'raw': raw}
    if amt:
        p['amt'] = float(amt)
    if minutes:
        p['minutes'] = int(_numv(minutes) or 0)
    if side:
        p['side'] = side
    if want == '吸奶':
        if not amt or not (5 <= amt <= 500):
            return {'ok': False, 'error': '改成吸奶得有毫升数（5~500），没改'}
        p['amt'] = float(amt)
    else:
        p['milk'] = ch.get('milk') or '母乳'
        if not (amt or minutes or side):
            return {'ok': False, 'error': '改成喂奶需要奶量/时长/侧别至少一个，没改'}
    r = create(p)
    if not r.get('ok'):
        return {'ok': False, 'error': r.get('error') or '新建没成功，没改'}
    new_rid = r.get('record_id')
    d = delete_record({'record_id': old_rid})
    if not d.get('ok'):
        delete_record({'record_id': new_rid})          # 删旧的失败 → 回滚新的，别留两条
        return {'ok': False, 'error': d.get('error') or '新旧替换没完成，已还原'}
    nx = _find_by_id(new_rid)
    summ = rec_summary(want, nx) if nx else f'{want} {t:%H:%M}'
    print(f'改类型 {old_kind}→{want} {old_rid}→{new_rid} {summ}', flush=True)
    return {'ok': True, 'record_id': new_rid, 'kind': want, 'moved_from': old_kind,
            'changed': ['类型'], 'summary': summ}


def update_record(body):
    """改一条记录。body: {record_id, set: {amt/minutes/mode/milk/side/value/time/end}}，只改传了的字段。"""
    rid = (body.get('record_id') or '').strip()
    ch = body.get('set') or body.get('changes') or {}
    if isinstance(ch, str):
        try:
            ch = json.loads(ch)
        except Exception:
            ch = {}
    if not rid:
        return {'ok': False, 'error': '缺少 record_id'}
    x = _find_by_id(rid)
    if not x:
        kt = KIND_TABLE.get(_mod_kind(body.get('kind')))
        _ensure_fresh([kt] if kt else list(TABLE_IDS))
        x = _find_by_id(rid)
    if not x:
        return {'ok': False, 'error': '没找到这条记录，可能已经删了'}
    tname, tid, kind = x['表'], TABLE_IDS[x['表']], eff_kind(x)
    want = _mod_kind(body.get('kind'))
    if want and want != kind:
        if {kind, want} == {'喂奶', '吸奶'}:
            return _move_record(x, want, ch)
        return {'ok': False, 'error': f'这条是{kind}记录，不是{want}，没改（只支持喂奶↔吸奶改类型）'}
    allowed = set(TABLE_FIELDS.get(tname, []))
    now = dt.datetime.now()
    cur = dict(x)
    newf = {}

    def _time_like(v):
        d = _parse_at(v, now)
        if d:
            return d
        try:
            return to_dt(v)
        except Exception:
            return None

    if ch.get('time'):
        nd = _time_like(ch['time'])
        if not nd:
            return {'ok': False, 'error': f'时间没听懂：{ch["time"]}'}
        newf['记录时间'] = to_ms(nd)
        cur['记录时间'] = to_ms(nd)
    if kind == '睡眠':
        start = to_dt(cur.get('记录时间'))
        end = to_dt(cur.get('结束时间'))
        if ch.get('end'):
            ne = _time_like(ch['end'])
            if not ne:
                return {'ok': False, 'error': f'时间没听懂：{ch["end"]}'}
            newf['结束时间'] = to_ms(ne)
            cur['结束时间'] = to_ms(ne)
            end = ne
        if ch.get('minutes') is not None:
            m = _numv(ch['minutes'])
            if not m or m <= 0 or m > SLEEP_MAX_MIN:
                return {'ok': False, 'error': '时长不对，没改'}
            if not start:
                return {'ok': False, 'error': '这条没有入睡时间，没法按时长改'}
            end = start + dt.timedelta(minutes=int(m))
            newf['结束时间'] = to_ms(end)
            cur['结束时间'] = to_ms(end)
        if '结束时间' in newf:
            if not start or end <= start:
                return {'ok': False, 'error': '结束时间得晚于入睡时间，没改'}
            cur['时长(分钟)'] = float(int(round((end - start).total_seconds() / 60)))   # 飞书公式列会自己重算，缓存先跟上
    else:
        if ch.get('minutes') is not None and kind in ('喂奶', '吸奶'):
            m = _numv(ch['minutes'])
            if m is None or m < 0 or m > 600:
                return {'ok': False, 'error': '时长不对，没改'}
            newf['时长(分钟)'] = int(m)
            cur['时长(分钟)'] = int(m)
        if ch.get('amt') is not None and kind in ('喂奶', '吸奶'):
            a = _numv(ch['amt'])
            if a is None or a < 0 or a > 2000:
                return {'ok': False, 'error': '数不对，没改'}
            fld = '奶量(ml)' if kind == '喂奶' else '毫升(ml)'
            newf[fld] = float(a)
            cur[fld] = float(a)
    if ch.get('mode') and kind == '喂奶':
        m = str(ch['mode']).strip()
        if m in ('亲喂', '瓶喂'):
            newf['喂养方式'] = m
            cur['喂养方式'] = m
            if m == '亲喂' and ch.get('amt') is None and cur.get('奶量(ml)'):
                # 从瓶喂改成亲喂：原来的毫升数不再成立，清掉（飞书 PUT null 即清空字段）
                newf['奶量(ml)'] = None
                cur['奶量(ml)'] = None
    if ch.get('milk') and kind == '喂奶':
        m = str(ch['milk']).strip()
        m = {'母乳': '母乳', '配方奶': '配方奶', '奶粉': '配方奶', '配方': '配方奶'}.get(m, m if m in ('母乳', '配方奶') else None)
        if m:
            newf['奶种'] = m
            cur['奶种'] = m
    if ch.get('side') and kind in ('喂奶', '吸奶'):
        s = str(ch['side']).strip()
        s = {'左': '左侧', '左侧': '左侧', '右': '右侧', '右侧': '右侧', '双侧': '双侧', '两边': '双侧', '都': '双侧'}.get(s)
        if s:
            newf['侧别'] = s
            cur['侧别'] = s
    if ch.get('value') is not None and kind in ('体温', '体重', '身高'):
        v = _numv(ch['value'])
        fld = {'体温': '体温(℃)', '体重': '体重(kg)', '身高': '身高(cm)'}[kind]
        lo, hi = {'体温': (30, 45), '体重': (0.3, 40), '身高': (20, 150)}[kind]
        if v is None or not (lo <= v <= hi):
            return {'ok': False, 'error': '数不对，没改'}
        newf[fld] = float(v)
        cur[fld] = float(v)
    # 喂奶：没明说喂养方式、但数值变了 → 按「有毫升=瓶喂，有时长/侧别=亲喂」重新定
    if kind == '喂奶' and '喂养方式' not in newf and ('奶量(ml)' in newf or '时长(分钟)' in newf):
        m = '瓶喂' if cur.get('奶量(ml)') else ('亲喂' if (cur.get('时长(分钟)') or cur.get('侧别')) else None)
        if m:
            newf['喂养方式'] = m
            cur['喂养方式'] = m
    newf = {k: v for k, v in newf.items() if k in allowed}
    if not newf:
        return {'ok': False, 'error': '没说要改什么'}
    r = api('PUT', f'/bitable/v1/apps/{BASE_TOKEN}/tables/{tid}/records/{rid}', {'fields': newf})
    if r.get('code') != 0:
        return {'ok': False, 'error': f'飞书没改成功：{str(r)[:120]}'}
    for k, v in newf.items():
        cur[k] = v
    x.clear()
    x.update(cur)
    print(f'改记录 {kind} {rid} {newf}', flush=True)
    return {'ok': True, 'record_id': rid, 'kind': kind, 'changed': sorted(newf),
            'summary': rec_summary(kind, x)}


def delete_record(body):
    """删一条记录（飞书里真删，回收站还能捞回来）。"""
    rid = (body.get('record_id') or '').strip()
    if not rid:
        return {'ok': False, 'error': '缺少 record_id'}
    x = _find_by_id(rid)
    if not x:
        kt = KIND_TABLE.get(_mod_kind(body.get('kind')))
        _ensure_fresh([kt] if kt else list(TABLE_IDS))
        x = _find_by_id(rid)
    if not x:
        return {'ok': False, 'error': '没找到这条记录，可能已经删了'}
    tname, tid, kind = x['表'], TABLE_IDS[x['表']], eff_kind(x)
    summ = rec_summary(kind, x)
    r = {'code': -1, 'msg': 'no attempt'}
    for attempt in range(3):
        r = api('DELETE', f'/bitable/v1/apps/{BASE_TOKEN}/tables/{tid}/records/{rid}')
        if r.get('code') == 0:
            break
        time.sleep(0.5 * (attempt + 1))
    if r.get('code') != 0:
        # 飞书偶尔响应丢了但其实已经删掉（RemoteDisconnected）：回读确认一次，别误报没删成
        rs = _read_table(tname, tid)
        if rs is not None and not any(i.get('record_id') == rid for i in rs):
            _store(tname, rs)
            r = {'code': 0, 'msg': 'deleted (verified by re-read)'}
        else:
            return {'ok': False, 'error': f'飞书没删成功：{str(r)[:120]}'}
    rows_ = (_tcache.get(tname) or {}).get('rows') or []
    rows_[:] = [i for i in rows_ if i.get('record_id') != rid]
    print(f'删记录 {kind} {rid} {summ}', flush=True)
    return {'ok': True, 'record_id': rid, 'kind': kind, 'summary': summ}


def build_timeline(days=30):
    """给时间轴页面取数：睡眠按段（含结束时间）、其余按时刻点。只读缓存，不压飞书。"""
    now = dt.datetime.now()
    try:
        days = max(1, min(90, int(days)))
    except Exception:
        days = 30
    start_date = (now - dt.timedelta(days=days - 1)).date()
    # 缓存太久没更新（多半是飞书那几轮 Fail 了）：这几张关键表当场读一次，
    # 否则本次响应还是旧数据，手动补录的记录又要多等一个刷新周期。
    stale = [n for n in BOOST_TABLES
             if not _tcache.get(n) or time.time() - _tcache[n].get('at', 0) > 90]
    if stale:
        ths = [threading.Thread(target=_refresh_one, args=(n,)) for n in stale]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
    for name in BOOST_TABLES:
        boost_refresh(name)          # 剩下的交给后台线程，不阻塞这次响应
    ev = []
    for table in TABLE_IDS:
        for x in _table_rows(table):
            t = to_dt(x.get('记录时间'))
            kind = eff_kind(x)          # 喂奶/吐奶/吸奶表没有「类型」字段，按表名补齐
            if not t or not kind:
                continue
            end = to_dt(x.get('结束时间')) if x.get('结束时间') else None
            if kind == '睡眠':
                if t.date() < start_date and not (end and end.date() >= start_date):
                    continue
                ev.append({'kind': '睡眠', 'start': t.isoformat(timespec='minutes'),
                           'end': end.isoformat(timespec='minutes') if end else None,
                           'minutes': int(x['时长(分钟)']) if x.get('时长(分钟)') is not None else None,
                           'raw': (x.get('原话') or '')[:120],
                           'open': end is None})
                continue
            if t.date() < start_date or t > now + dt.timedelta(minutes=2):
                continue
            item = {'kind': kind, 'start': t.isoformat(timespec='minutes')}
            amt = x.get('奶量(ml)') or x.get('毫升(ml)')
            if amt:
                item['amt'] = float(amt)
            if x.get('侧别'):
                item['side'] = x['侧别']
            if kind in ('体重', '身高', '体温'):
                gv = x.get('体重(kg)') or x.get('身高(cm)') or x.get('体温(℃)')
                if gv is not None:
                    item['value'] = float(gv)
            if x.get('时长(分钟)') is not None:
                item['minutes'] = int(x['时长(分钟)'])
            if x.get('原话'):
                item['raw'] = x['原话'][:120]
            if kind == '喂奶':
                if x.get('喂养方式'):
                    item['feed'] = x['喂养方式']
                m = x.get('奶种') or '母乳'
                if isinstance(m, list):
                    m = m[0] if m else '母乳'
                item['milk'] = m
            ev.append(item)
    ev.sort(key=lambda e: e['start'])
    return {'ok': True, 'days': days, 'from': start_date.isoformat(),
            'to': now.date().isoformat(), 'now': now.isoformat(timespec='seconds'),
            'events': ev}


def answer(text):
    rs = rows()
    text = text or ''
    if not _tcache:
        return '飞书数据还在同步，稍等一下再问一次。'
    now = dt.datetime.now()
    feeds = [x for x in rs if eff_kind(x) == '喂奶' and to_dt(x.get('记录时间'))]
    feeds.sort(key=lambda x: to_dt(x['记录时间']))
    today = [x for x in feeds if to_dt(x['记录时间']).date() == now.date()]
    yest = [x for x in feeds if to_dt(x['记录时间']).date() == now.date() - dt.timedelta(days=1)]

    def fmt(x):
        t = to_dt(x['记录时间'])
        parts = [f"{t.hour}点{t.minute:02d}分"] if t.minute else [f"{t.hour}点"]
        if x.get('奶量(ml)'):
            parts.append(f"{int(x['奶量(ml)'])}毫升")
        if x.get('时长(分钟)'):
            parts.append(f"{int(x['时长(分钟)'])}分钟")
        if x.get('侧别'):
            parts.append(x['侧别'] if str(x['侧别']).endswith('侧') else f"{x['侧别']}侧")
        return '，'.join(parts)

    subj = '喂奶'
    baby_words = ('宝宝', '悦悦', '宝贝', '闺女', '女儿', '孩子', '娃')
    if (('泵' in text) or ('吸奶' in text) or ('吸了' in text) or ('挤奶' in text) or ('挤了' in text)
            or ('打奶' in text) or ('吸的' in text)) and not any(w in text for w in baby_words):
        subj = '吸奶'
    elif '辅食' in text or '米糊' in text or '果泥' in text or '粥' in text:
        subj = '辅食'
    elif '喝水' in text or '喂水' in text:
        subj = '喝水'
    elif '尿' in text:
        subj = '尿尿'
    elif '便' in text or '臭臭' in text or '拉' in text:
        subj = '便便'
    elif '吐' in text:
        subj = '吐奶'
    elif '睡' in text:
        subj = '睡眠'
    elif '体温' in text or '发烧' in text:
        subj = '体温'
    elif '体重' in text or '多重' in text or '公斤' in text or '斤' in text:
        subj = '体重'
    elif '身高' in text or '多高' in text or '厘米' in text:
        subj = '身高'

    if subj == '喂奶' and ('多久' in text or '间隔' in text):
        if not feeds:
            return '还没有喂奶记录。'
        gap = now - to_dt(feeds[-1]['记录时间'])
        return f"距上次喂奶已经{gap.seconds // 3600}小时{gap.seconds % 3600 // 60}分钟。"

    if subj == '吸奶':
        pumps = [x for x in rs if (x.get('表') in ('吸奶', '泵奶') or x.get('毫升(ml)')) and to_dt(x.get('记录时间'))]
        pumps.sort(key=lambda x: to_dt(x['记录时间']))

        def fmtp(x):
            t = to_dt(x['记录时间'])
            parts = [f"{t.hour}点{t.minute:02d}分"]
            if x.get('毫升(ml)'):
                parts.append(f"{int(x['毫升(ml)'])}毫升")
            if x.get('侧别'):
                parts.append(x['侧别'] if str(x['侧别']).endswith('侧') else f"{x['侧别']}侧")
            if x.get('时长(分钟)'):
                parts.append(f"{int(x['时长(分钟)'])}分钟")
            return '，'.join(parts)

        if not pumps:
            return '还没有吸奶记录。'
        if '昨天' in text:
            items = [x for x in pumps if to_dt(x['记录时间']).date() == now.date() - dt.timedelta(days=1)]
            if not items:
                return '昨天没有吸奶记录。'
            ml = sum(int(x.get('毫升(ml)') or 0) for x in items)
            return f"昨天吸奶{len(items)}次" + (f"，共{ml}毫升。" if ml else '。')
        if ('今天' in text) or ('总共' in text) or ('一共' in text) or ('合计' in text):
            items = [x for x in pumps if to_dt(x['记录时间']).date() == now.date()]
            if not items:
                return '今天还没有吸奶记录。'
            ml = sum(int(x.get('毫升(ml)') or 0) for x in items)
            t = to_dt(items[-1]['记录时间'])
            tail = f"{t.hour}点{t.minute:02d}分"
            if items[-1].get('侧别'):
                tail += items[-1]['侧别'] if str(items[-1]['侧别']).endswith('侧') else f"{items[-1]['侧别']}侧"
            return (f"今天吸奶{len(items)}次" + (f"，共{ml}毫升" if ml else '')
                    + f"。最近一次是{tail}。")
        last = pumps[-1]
        gap = now - to_dt(last['记录时间'])
        mins = gap.seconds // 60
        when = '就是刚刚' if mins < 10 else (
            f"距今{mins // 60}小时{mins % 60}分钟" if mins >= 60 else f"距今{mins}分钟")
        return f"上次吸奶是{to_dt(last['记录时间']):%m月%d日}{fmtp(last)}，{when}。"

    if subj == '体温':
        rows_ = [x for x in rs if x.get('类型') == '体温' and x.get('体温(℃)')]
        if not rows_:
            return '还没有体温记录。'
        rows_.sort(key=lambda x: to_dt(x['记录时间']))
        x = rows_[-1]
        return f"上次体温是{x['体温(℃)']}度，{to_dt(x['记录时间']):%m月%d日%H点%M分}。"

    if subj == '体重':
        rows_ = [x for x in rs if x.get('类型') == '体重' and x.get('体重(kg)')]
        if not rows_:
            return '还没有体重记录。'
        rows_.sort(key=lambda x: to_dt(x['记录时间']))
        return f"最新体重是{rows_[-1]['体重(kg)']}公斤。"

    if subj == '身高':
        rows_ = [x for x in rs if x.get('类型') == '身高' and x.get('身高(cm)')]
        if not rows_:
            return '还没有身高记录。'
        rows_.sort(key=lambda x: to_dt(x['记录时间']))
        return f"最新身高是{rows_[-1]['身高(cm)']}厘米。"

    if subj in ('尿尿', '便便', '吐奶', '睡眠', '辅食', '喝水'):
        day = now.date() - dt.timedelta(days=1) if '昨天' in text else now.date()
        word = {'尿尿': '尿', '便便': '便便', '吐奶': '吐奶', '睡眠': '睡',
                '辅食': '吃辅食', '喝水': '喝水'}[subj]
        items = [x for x in rs if eff_kind(x) == subj and to_dt(x.get('记录时间'))
                 and to_dt(x['记录时间']).date() == day]
        pre = '昨天' if '昨天' in text else '今天'
        if subj == '睡眠':
            mins = sum(int(x.get('时长(分钟)') or 0) for x in items if eff_kind(x) == '睡眠')
            op = _open_sleep()
            tail = ''
            if op and to_dt(op['记录时间']).date() == day:
                tail = f"，{to_dt(op['记录时间']):%H点%M分}开始睡到现在还没说醒"
            if not items:
                return f'{pre}还没有睡眠记录。'
            if not mins:
                return f'{pre}有{len(items)}次睡眠记录' + (tail or '，还没算出时长。')
            return f"{pre}睡了{fmt_mins(mins)}，共{len(items)}次{tail}。"
        if not items:
            return f'{pre}还没有{word}的记录。'
        if subj == '喝水':
            ml = sum(int(x.get('水量(ml)') or 0) for x in items)
            return f'{pre}喝水{len(items)}次' + (f'，共{ml}毫升。' if ml else '。')
        return f'{pre}{word}了{len(items)}次。'

    if '今天' in text:
        if not today:
            return '今天还没有喂奶记录。'
        total = sum(int(x.get('奶量(ml)') or 0) for x in today)
        return f"今天喂了{len(today)}次" + (f"，共{total}毫升" if total else '') + f"。最近一次是{fmt(today[-1])}。"

    if '昨天' in text:
        if not yest:
            return '昨天没有喂奶记录。'
        total = sum(int(x.get('奶量(ml)') or 0) for x in yest)
        return f"昨天喂了{len(yest)}次" + (f"，共{total}毫升" if total else '') + '。'

    if not feeds:
        return '还没有喂奶记录。'
    gap = now - to_dt(feeds[-1]['记录时间'])
    return f"上次喂奶是{fmt(feeds[-1])}，距今{gap.seconds // 3600}小时{gap.seconds % 3600 // 60}分钟。"


def _sleep_remind_window():
    """提醒时段，可用配置 sleep_remind_hours 覆盖（如 "10-18"），但夜里一律不响。"""
    try:
        a, b = (int(x) for x in str(CFG.get('sleep_remind_hours', '9-19')).split('-'))
    except Exception:
        a, b = SLEEP_REMIND_DAY
    lo, hi = SLEEP_REMIND_HARD
    return min(max(a, lo), hi), min(max(b, lo), hi)


def sleep_reminder():
    """未闭合超过 6 小时、且在不扰人的时段，才播一句问一下，让家长补说「醒了」。"""
    op = _open_sleep()
    if not op or op['record_id'] in _reminded:
        return
    start = to_dt(op['记录时间'])
    age = (dt.datetime.now() - start).total_seconds() / 3600
    lo, hi = _sleep_remind_window()
    if SLEEP_REMIND_HOURS <= age <= 12 and lo <= dt.datetime.now().hour <= hi:
        _reminded.add(op['record_id'])
        ha_webhook('baby_warn', {'text': f'宝宝从{start:%H点%M分}睡到现在还没说醒，'
                                        '要是醒了跟我说一声，我把时长补上。'})


def periodic():
    """后台并行刷新四张表缓存，再把最新数据推回 HA 基准（提醒和播报都跟飞书）。"""
    while True:
        try:
            refresh_all()
            rs = rows()
            feeds = [x for x in rs if eff_kind(x) == '喂奶' and to_dt(x.get('记录时间'))]
            if feeds:
                last = max(feeds, key=lambda x: to_dt(x['记录时间']))
                ha_webhook('baby_feishu_record',
                           {'type': '喂奶',
                            'time': to_dt(last['记录时间']).strftime('%Y-%m-%d %H:%M'),
                            'amt': last.get('奶量(ml)') or 0})
            for kind, fld in (('体温', '体温(℃)'), ('体重', '体重(kg)'), ('身高', '身高(cm)')):
                vals = [x for x in rs if x.get('类型') == kind and x.get(fld)]
                if vals:
                    x = max(vals, key=lambda y: to_dt(y['记录时间']))
                    ha_webhook('baby_feishu_record',
                               {'type': kind, 'time': to_dt(x['记录时间']).strftime('%Y-%m-%d %H:%M'),
                                'value': x[fld]})
        except Exception as e:
            print('回流失败', e, flush=True)
        try:
            sleep_reminder()
        except Exception as e:
            print('睡眠提醒失败', e, flush=True)
        time.sleep(60)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _client_ip(self):
        ip = (self.client_address or ('',))[0]
        return ip[7:] if ip.startswith('::ffff:') else ip

    def _write_allowed(self):
        """写接口鉴权：配置了 write_key 时，非本机来源必须带正确密钥。"""
        if not WRITE_KEY:
            return True
        if self._client_ip() in LOCAL_HOSTS:
            return True
        got = self.headers.get('X-Bridge-Key') or ''
        return hmac.compare_digest(got.encode(), WRITE_KEY.encode())

    def _send(self, obj, code=200):

        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        path = self.path.split('?')[0]
        if path in ('/', '/timeline.html', '/index.html'):
            try:
                body = _html()
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:
                self._send({'ok': False, 'error': str(e)[:120]}, 500)
            return
        if path.startswith('/timeline'):
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query) if '?' in self.path else {}
            n = (q.get('days') or ['30'])[0]
            if (q.get('fresh') or ['0'])[0] == '1':
                # 用户手点刷新：热点表直接读网络，2 路并发，约 5 秒
                ths = [threading.Thread(target=_refresh_one, args=(n,))
                       for n in BOOST_TABLES]
                for t in ths:
                    t.start()
                for t in ths:
                    t.join()
            self._send(build_timeline(n))
            return
        if path.startswith('/settings/reminder'):
            self._send({'ok': True, 'remind': REMIND, 'defaults': REMIND_DEF})
            return
        if path.startswith('/health'):
            try:
                rs = rows()
                counts = {n: 0 for n in TABLE_IDS}
                for x in rs:
                    counts[x.get('表')] = counts.get(x.get('表'), 0) + 1
                op = _open_sleep()
                self._send({'ok': True, 'rows': len(rs), 'tables': counts,
                            'cache_age': {n: round(time.time() - c['at'])
                                          for n, c in _tcache.items()},
                            'sleep_open': ({'record_id': op['record_id'],
                                            'start': to_dt(op['记录时间']).strftime('%Y-%m-%d %H:%M')}
                                           if op else None)})
            except Exception as e:
                self._send({'ok': False, 'error': str(e)}, 500)
        else:
            self._send({'ok': False}, 404)

    def do_POST(self):
        # 提醒设置来自局域网里的手机页面，单独放行；只改提醒参数，不碰数据表
        if self.path.split('?')[0] == '/settings/reminder':
            n = int(self.headers.get('Content-Length', 0))
            try:
                body = json.loads(self.rfile.read(n) or b'{}')
            except Exception:
                self._send({'ok': False, 'error': 'bad json'}, 400)
                return
            try:
                self._send(save_remind(body))
            except Exception as e:
                self._send({'ok': False, 'error': str(e)[:200]}, 500)
            return
        if not self._write_allowed():
            print(f'拒绝写入：来源 {self._client_ip()} {self.path}', flush=True)
            self._send({'ok': False, 'error': 'write forbidden'}, 403)
            return
        n = int(self.headers.get('Content-Length', 0))
        try:
            body = json.loads(self.rfile.read(n) or b'{}')
        except Exception:
            self._send({'ok': False, 'error': 'bad json'}, 400)
            return
        try:
            p = self.path.split('?')[0]
            if p == '/record/find':
                self._send(locate_record(body.get('kind'), body.get('at'), body.get('record_id')))
            elif p == '/record/update':
                self._send(update_record(body))
            elif p == '/record/delete':
                self._send(delete_record(body))
            elif self.path.startswith('/record'):
                self._send(create(body))
            elif self.path.startswith('/say'):
                self._send(say(body.get('text') or ''))
            elif self.path.startswith('/ask'):
                q = body.get('text', '')
                ans = answer(q)
                print(f'问：{q} → {ans}', flush=True)
                ha_webhook('baby_answer', {'text': ans})
                self._send({'ok': True, 'answer': ans})
            else:
                self._send({'ok': False}, 404)
        except Exception as e:
            self._send({'ok': False, 'error': str(e)[:200]}, 500)


_html_cache = {'v': None}


def _html():
    if _html_cache['v'] is None:
        _html_cache['v'] = TIMELINE_FILE.read_bytes()
    return _html_cache['v']


def warm():
    """启动时并行预热四张表的缓存，避免第一句查询/记录撞冷启动。"""
    try:
        refresh_all()
        print('缓存预热完成，共', len(rows()), '条', flush=True)
    except Exception as e:
        print('缓存预热失败', e, flush=True)


if __name__ == '__main__':
    threading.Thread(target=warm, daemon=True).start()
    threading.Thread(target=periodic, daemon=True).start()
    print(f'飞书桥已启动 :{PORT}', flush=True)
    ThreadingHTTPServer(('0.0.0.0', PORT), H).serve_forever()
