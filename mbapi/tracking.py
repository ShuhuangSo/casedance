"""
UBI(eTower) 物流跟踪查询

sessionId 获取方式参考 get_etower_session.py：
auth.walltechsystem.cn 表单登录后沿重定向链提取 sessionId。
凭证从 settings.ETOWER_USER / settings.ETOWER_PASSWORD（.env）读取。
"""
import base64
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urljoin

import requests
from django.conf import settings

AUTH = 'https://auth.walltechsystem.cn'
TRACK_URL = 'https://tracking.etowertech.com/api/aggregator/v1/track/trackParcel'
SERVER_NAME = 'cn.etowertech.com'
PS = ('eyJyZXR1cm5VcmwiOiJodHRwczpcL1wvY24uZXRvd2VydGVjaC5jb21cL0luZGV4'
      'U2VydmxldCIsInNlcnZpY2VDb2RlIjoiUGFyY2VsIiwiYnJhbmQiOiJzbWFydHBhcmNlbC5n'
      'b3RvdWJpLmNvbSIsImxhbmd1YWdlIjoiZW5fVVMifQ==')

BASE_FORM = {
    'language': 'en_US',
    'serviceCode': 'Parcel',
    'returnUrl': 'https://cn.etowertech.com/IndexServlet',
    'checkLoginRule': '',
    'ps': PS,
    'webSite': 'https://cn.etowertech.com/',
    'brand': 'smartparcel.gotoubi.com',
    'wechatUserKey': '',
    'openid': '',
    'loginError': '',
}

SID_RE = re.compile(r'[?&]sessionId=([^&#]+)', re.I)

# 目前支持查询的UBI公司渠道（其余渠道暂不查询，返回空跟踪信息）
UBI_SHIPPING_METHODS = {
    'CN-AU F4H PRO',
    'CN-AU F4HB PRO',
    'CN-AU Super Economy Service PRO BAT',
    'CN-AU Super Economy Service PRO GEN',
    'CN-WW Direct Injection PRO-Built-in Battery',
    'CN-WW Direct Injection PRO-General',
}

# 每批查询的跟踪号数量
TRACK_BATCH_SIZE = 50

# 进程内缓存的sessionId
_session_cache = {'sessionid': None}


class TrackingError(Exception):
    """跟踪查询相关错误（登录失败/接口异常等）"""
    pass


def session_id_in(url):
    match = SID_RE.search(url or '')
    return unquote(match.group(1)) if match else None


def fetch_session_id():
    """登录eTower并从重定向链提取sessionId"""
    user = getattr(settings, 'ETOWER_USER', '') or ''
    password = getattr(settings, 'ETOWER_PASSWORD', '') or ''
    if not user or not password:
        raise TrackingError('未配置ETOWER_USER/ETOWER_PASSWORD')

    client = requests.Session()
    client.headers.update({
        'User-Agent': ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                       'AppleWebKit/537.36 (KHTML, like Gecko) '
                       'Chrome/125.0 Safari/537.36'),
        'Accept-Language': 'en-US,en;q=0.9',
        'Origin': AUTH,
        'Referer': f'{AUTH}/ubi/login.jsp?ps={PS}',
    })

    try:
        client.get(f'{AUTH}/ubi/login.jsp?ps={PS}', timeout=20)

        form = dict(BASE_FORM)
        form['username'] = user
        form['password'] = password

        response = client.post(f'{AUTH}/ubi/login.jsp',
                               data=form,
                               timeout=20,
                               allow_redirects=False)
    except requests.RequestException as e:
        raise TrackingError(f'eTower登录请求失败: {str(e)}')

    if response.status_code not in (301, 302, 303, 307, 308):
        raise TrackingError('eTower登录失败（未返回重定向），请检查账号密码')

    current = response.headers.get('Location')
    seen = set()
    for hop in range(12):
        if not current or current in seen:
            break
        seen.add(current)
        current = urljoin(AUTH, current)
        found = session_id_in(current)
        if found:
            return found
        try:
            nxt = client.get(current, timeout=20, allow_redirects=False)
        except requests.RequestException as e:
            raise TrackingError(f'eTower登录跳转失败: {str(e)}')
        current = nxt.headers.get('Location')

    raise TrackingError('eTower登录后未获取到sessionId')


def get_session_id(refresh=False):
    """获取sessionId（进程内缓存，refresh=True强制重新登录）"""
    if refresh or not _session_cache['sessionid']:
        _session_cache['sessionid'] = fetch_session_id()
    return _session_cache['sessionid']


def _post_track(payload, refresh_session=False):
    sessionid = get_session_id(refresh=refresh_session)
    try:
        resp = requests.post(
            TRACK_URL,
            headers={
                'sessionid': sessionid,
                'Content-Type': 'application/json'
            },
            json=payload,
            timeout=30)
    except requests.RequestException as e:
        raise TrackingError(f'UBI跟踪接口请求失败: {str(e)}')
    try:
        return resp.json()
    except ValueError:
        raise TrackingError(f'UBI跟踪接口返回非JSON(状态码{resp.status_code})')


def ubi_track(tracking_nos):
    """
    批量查询UBI跟踪号
    返回 trackParcelEvents 列表: [{trackingNo, events: [...]}, ...]
    """
    payload = {
        'trackingNo': ','.join(tracking_nos),
        'serverName': SERVER_NAME
    }
    data = _post_track(payload)

    # session过期 → 重新登录再查一次
    if data.get('success') is False and data.get('code') == '0014':
        data = _post_track(payload, refresh_session=True)

    if not data.get('success'):
        raise TrackingError(
            f"UBI跟踪查询失败: {data.get('message') or data.get('code') or '未知错误'}"
        )
    return data.get('data') or {}


# ====================== SSD（澳邮）物流跟踪 ======================

SSD_TRACK_URL = 'http://120.79.143.246:3000/api/re-toms/v1'

# 目前支持查询的SSD公司渠道（其余渠道暂不查询，返回空跟踪信息）
SSD_SHIPPING_METHODS = {
    '澳邮专线',
    '澳洲特惠小包',
    '澳洲特货小包',
    '澳邮-特货专线',
}


def ssd_track(tracking_nos):
    """
    批量查询SSD跟踪号（无需认证，逗号分隔）
    返回 {跟踪号: {'track_status': str, 'newest_track_date': str,
                  'newest_track_content': str, 'events': [...]} }
    事件映射为UBI同形eventTime/activity/location/eventCode，供format_events复用。
    code!=200/非JSON抛TrackingError；单号查不到数据不报错（返回缺省）。
    """
    payload = {
        'method': 'getTrackInfoOutside',
        'param': {'codes': ','.join(tracking_nos)},
    }
    try:
        resp = requests.post(SSD_TRACK_URL, json=payload, timeout=30)
    except requests.RequestException as e:
        raise TrackingError(f'SSD跟踪接口请求失败: {str(e)}')
    try:
        data = resp.json()
    except ValueError:
        raise TrackingError(f'SSD跟踪接口返回非JSON(状态码{resp.status_code})')
    if data.get('code') != 200:
        raise TrackingError(
            f"SSD跟踪查询失败: {data.get('message') or data.get('code') or '未知错误'}"
        )
    detail = (data.get('data') or {}).get('detail') or {}
    items = detail.get('') or []
    if not items:
        # 无「全部」桶时合并各状态桶（防御）
        for bucket in detail.values():
            items.extend(bucket or [])
    out = {}
    for it in items:
        code = (it.get('code') or '').strip()
        if not code:
            continue
        d = it.get('data') or {}
        events = []
        for t in (d.get('track_detail_list') or []):
            events.append({
                'eventTime': t.get('track_date') or '',
                'activity': (t.get('track_content') or '').strip(),
                'location': (t.get('track_location') or '').strip(),
                'eventCode': t.get('track_code') or '',
            })
        out[code] = {
            'track_status': d.get('track_status') or '',
            'newest_track_date': d.get('newest_track_date') or '',
            'newest_track_content': (d.get('newest_track_content') or '').strip(),
            'events': events,
        }
    return out


# ====================== 中通国际（ZTO）物流跟踪 ======================
# 登录与查询流程参考官方《中通轨迹查询API开发说明》：
# RSA加密"用户 密码"→authorize换code→回调Set-Cookie→tracknoListJson→trackList。
# 账号密码只走环境变量（settings.ZTO_USER/ZTO_PASSWORD），不写入代码/日志。

# 前端iam-web.zto.com静态资源中硬编码的RSA-1024公钥（PKCS#1 v1.5）
ZTO_RSA_PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQCs+Tmm6D3dtQGbUi3ttjX7wfzn
DEHRC3e0lyee13791vd+c/fzhMLajbZTvHGsxpfXlXn0MLLPk86ImK670ZY9vces
/ijeswbWqYe5BbLi8/RDcVgBt2MviO0qbeAED+agb9A0NGFA7fg3KKT3GGpc0PtO
bmTdrv3t8yWUM99P2wIDAQAB
-----END PUBLIC KEY-----"""

ZTO_APP_ID = 'ztudIbxQ7UUH6--KmPCq8CYw'
ZTO_STATE = '7Z9GnKtu0J'
ZTO_IAM_AUTH_URL = 'https://iam-int.zto.com/api/oauth2/authorize'
ZTO_CALLBACK_URL = ('https://ioes-client.ztoglobal.com/exp-client/admin/'
                    'iamLogin/callback')
ZTO_LOGIN_PAGE_URL = (
    'https://iam-web.zto.com/oauth2?app_id=' + ZTO_APP_ID
    + '&redirect_url=' + requests.utils.quote(ZTO_CALLBACK_URL, safe='')
    + '&response_type=code&scope=&state=' + ZTO_STATE
)
ZTO_TRACK_BASE = ('https://ioes-client.ztoglobal.com/exp-client/admin/'
                  'client/orderSelect/customerService/')
ZTO_SESSION_COOKIE_NAME = 'exp_client_cookie_session_id'
ZTO_TZ = timezone(timedelta(hours=8))
ZTO_AJAX_HEADERS = {
    'X-Requested-With': 'XMLHttpRequest',
    'Accept': 'application/json, text/javascript, */*; q=0.01',
    'Referer': ZTO_TRACK_BASE + 'tracknoList',
}

# 目前支持查询的中通国际公司渠道（其余渠道暂不查询，返回空跟踪信息）
ZTO_SHIPPING_METHODS = {
    '澳邮信封件ZMAU-L',
}

# 单批查询的跟踪号数量（接口限制单次最多20个）
ZTO_BATCH_SIZE = 20

# 进程内缓存的会话Cookie（敏感凭据，不打印不落日志）
_zto_cookie_cache = {'cookie': None}


def _zto_read_tlv(data, offset):
    """极简ASN.1 DER TLV读取，用于从PEM解析RSA模数n与指数e。"""
    tag = data[offset]
    offset += 1
    length = data[offset]
    offset += 1
    if length & 0x80:
        nbytes = length & 0x7F
        length = int.from_bytes(data[offset:offset + nbytes], 'big')
        offset += nbytes
    return tag, data[offset:offset + length], offset + length


def _zto_rsa_public_key_n_e(pem):
    der = base64.b64decode(''.join(
        line.strip() for line in pem.strip().splitlines()
        if '-----' not in line))
    _, spki, _ = _zto_read_tlv(der, 0)
    _, _, offset = _zto_read_tlv(spki, 0)          # AlgorithmIdentifier
    _, bitstring, _ = _zto_read_tlv(spki, offset)  # subjectPublicKey BIT STRING
    _, seq, _ = _zto_read_tlv(bitstring[1:], 0)    # RSAPublicKey SEQUENCE
    _, n_bytes, offset = _zto_read_tlv(seq, 0)
    _, e_bytes, _ = _zto_read_tlv(seq, offset)
    return int.from_bytes(n_bytes, 'big'), int.from_bytes(e_bytes, 'big')


def zto_encrypt_authorization(user, password):
    """标准库实现RSA PKCS#1 v1.5加密，等价于前端JSEncrypt.encrypt('user pass')。"""
    n, e = _zto_rsa_public_key_n_e(ZTO_RSA_PUBLIC_KEY)
    k = (n.bit_length() + 7) // 8
    message = '{} {}'.format(user, password).encode('utf-8')
    if len(message) > k - 11:
        raise ValueError('明文过长，无法进行PKCS#1 v1.5加密')
    padding_bytes = os.urandom(k - len(message) - 3).replace(b'\x00', b'\x01')
    block = b'\x00\x02' + padding_bytes + b'\x00' + message
    cipher_int = pow(int.from_bytes(block, 'big'), e, n)
    return base64.b64encode(cipher_int.to_bytes(k, 'big')).decode('ascii')


def zto_login_get_cookie():
    """OAuth2密码授权登录，返回业务系统会话Cookie值（不打印不落日志）。"""
    user = getattr(settings, 'ZTO_USER', '') or ''
    password = getattr(settings, 'ZTO_PASSWORD', '') or ''
    if not user or not password:
        raise TrackingError('未配置ZTO_USER/ZTO_PASSWORD')
    payload = {
        'response_type': 'code',
        'view': 'web',
        'authorization_type': 'passwd',
        'redirect_url': ZTO_CALLBACK_URL,
        'app_id': ZTO_APP_ID,
        'verify_id': '',
        'authorization': zto_encrypt_authorization(user, password),
        'state': ZTO_STATE,
    }
    try:
        resp = requests.post(
            ZTO_IAM_AUTH_URL + '?app_id=' + ZTO_APP_ID,
            json=payload,
            headers={'Origin': 'https://iam-web.zto.com',
                     'Referer': ZTO_LOGIN_PAGE_URL},
            timeout=20)
    except requests.RequestException as e:
        raise TrackingError('中通登录请求失败: {}'.format(str(e)))
    try:
        body = resp.json()
    except ValueError:
        raise TrackingError('中通登录接口返回非JSON(状态码{})'.format(resp.status_code))
    error_code = body.get('error_code') or ''
    if 'risk' in error_code:
        # 顶象滑块风控，纯API无法绕过，需人工在浏览器完成验证
        raise TrackingError('中通登录触发风控验证码，需人工在浏览器完成验证后重试')
    redirect_url = (body.get('data') or {}).get('redirect_url') or ''
    if error_code or not redirect_url:
        raise TrackingError('中通登录授权失败: {}'.format(
            body.get('error_message') or error_code or '未知错误'))
    try:
        callback = requests.get(redirect_url, allow_redirects=False, timeout=20)
    except requests.RequestException as e:
        raise TrackingError('中通登录回调请求失败: {}'.format(str(e)))
    cookie = callback.cookies.get(ZTO_SESSION_COOKIE_NAME)
    if not cookie:
        raise TrackingError('中通登录回调未返回会话Cookie，可能触发风控或需二次验证')
    return cookie


def zto_get_cookie(refresh=False):
    """获取会话Cookie（进程内缓存，refresh=True强制重新登录）"""
    if refresh or not _zto_cookie_cache['cookie']:
        _zto_cookie_cache['cookie'] = zto_login_get_cookie()
    return _zto_cookie_cache['cookie']


def zto_post_form(endpoint, data, _retry=True):
    """按前端jQuery ajax的form-urlencoded方式请求，会话过期自动重登一次。"""
    cookie = zto_get_cookie()
    try:
        resp = requests.post(
            ZTO_TRACK_BASE + endpoint,
            data=data,
            headers=ZTO_AJAX_HEADERS,
            cookies={ZTO_SESSION_COOKIE_NAME: cookie},
            allow_redirects=False,
            timeout=20)
    except requests.RequestException as e:
        raise TrackingError('中通跟踪接口请求失败: {}'.format(str(e)))
    if (resp.status_code in (301, 302, 303, 307, 308)
            and '/admin/login' in (resp.headers.get('Location') or '')):
        if _retry:
            # 会话过期：清缓存重新登录后重试一次
            _zto_cookie_cache['cookie'] = None
            return zto_post_form(endpoint, data, _retry=False)
        raise TrackingError('中通会话已过期且重新登录失败')
    try:
        body = resp.json()
    except ValueError:
        raise TrackingError('中通跟踪接口返回非JSON(状态码{})'.format(resp.status_code))
    error_code = body.get('error_code') or ''
    if 'risk' in error_code:
        raise TrackingError('中通查询触发风控验证码，需人工处理后重试')
    if body.get('msg') != 'success':
        raise TrackingError('中通{}查询失败: {}'.format(
            endpoint,
            body.get('msg') or body.get('tips') or error_code or '未知错误'))
    return body.get('list') or []


def _zto_format_time(ms):
    """Unix毫秒时间戳→GMT+8 'YYYY-mm-dd HH:MM:SS'"""
    if not ms:
        return ''
    try:
        return datetime.fromtimestamp(
            int(ms) / 1000, ZTO_TZ).strftime('%Y-%m-%d %H:%M:%S')
    except (ValueError, TypeError, OSError, OverflowError):
        return ''


def zto_track(tracking_nos):
    """
    批量查询中通国际跟踪号（单次最多20个，超出内部分批）
    串联 tracknoListJson→trackList（getCurrentStatus返回最早节点不可靠，不用）。
    返回 {跟踪号: {'order_status': str, 'events': [...]} }
    事件映射为UBI同形eventTime/activity/location/eventCode：
    eventTime=operateTime(GMT+8)，activity优先route回退event，location=siteName，
    eventCode=str(eventType)。查不到的单号不出现在结果（不报错）。
    """
    nos = [str(n).strip() for n in tracking_nos if str(n).strip()]
    out = {}
    for i in range(0, len(nos), ZTO_BATCH_SIZE):
        chunk = nos[i:i + ZTO_BATCH_SIZE]
        orders = zto_post_form(
            'tracknoListJson', {'selType': 'trackingNo', 'nos': ','.join(chunk)})
        if not orders:
            continue
        payload = [('orderIds[]', o.get('id')) for o in orders
                   if o.get('id') is not None]
        tracks = zto_post_form('trackList', payload)
        by_order = {}
        for t in tracks:
            by_order.setdefault(t.get('orderId'), []).append(t)
        for items in by_order.values():
            items.sort(key=lambda x: x.get('operateTime') or 0, reverse=True)
        for o in orders:
            tracking_no = (o.get('trackingNo') or '').strip()
            if not tracking_no:
                continue
            events = []
            for t in by_order.get(o.get('id'), []):
                events.append({
                    'eventTime': _zto_format_time(t.get('operateTime')),
                    'activity': (t.get('route') or t.get('event') or '').strip(),
                    'location': (t.get('siteName') or '').strip(),
                    'eventCode': str(t.get('eventType')
                                     if t.get('eventType') is not None else ''),
                })
            out[tracking_no] = {
                'order_status': str(o.get('status') or ''),
                'events': events,
            }
    return out


# ====================== 返回格式化 ======================


STATUS_CN = {
    'delivered': '已签收',
    'out_for_delivery': '派送中',
    'in_transit': '运输中',
    'picked_up': '已揽收',
    'info_received': '已预报',
    'exception': '异常',
    '': '',
}


def status_of(activity, event_code, source_activity=''):
    texts = ((activity or '') + ' ' + (source_activity or '')).upper()
    code = (event_code or '').upper()
    if code in ('DLD', 'POD', 'CC') or 'DELIVERED' in texts or 'SIGNED' in texts:
        return 'delivered'
    if 'OFD' in code or 'FOR DELIVERY' in texts:
        return 'out_for_delivery'
    if ('EXCEPTION' in texts or 'FAILED' in texts or 'RETURN' in texts
            or 'UNSUCCESSFUL' in texts or code in ('CF', 'UE')):
        return 'exception'
    if 'SHIPPING INFORMATION' in texts or 'MANIFEST' in texts:
        return 'info_received'
    if code == 'RCV' or 'RECEIVED SHIPMENT' in texts:
        return 'picked_up'
    return 'in_transit'


def event_line(e):
    """单条事件描述：【location】activity，保持原数据不翻译"""
    activity = (e.get('activity') or '').strip() or (e.get('sourceActivity') or '').strip()
    location = (e.get('location') or '').strip()
    return f'【{location}】{activity}' if location else activity


def empty_result(order_id, tracking_no):
    """空跟踪信息（渠道不支持/查不到跟踪数据时返回）"""
    return {
        'orderId': order_id,
        'trackingNumber': tracking_no,
        'status': '',
        'status_code': '',
        'last_update': '',
        'last_event': '',
        'signed': False,
    }


def format_result(order_id, tracking_no, events):
    """把UBI事件列表格式化为前端需要的重点信息"""
    if not events:
        return empty_result(order_id, tracking_no)

    # 取最新一条事件（防御性按eventTime倒序）
    events = sorted(events,
                    key=lambda e: e.get('eventTime') or '',
                    reverse=True)
    latest = events[0]
    status_code = status_of(latest.get('activity'), latest.get('eventCode'),
                            latest.get('sourceActivity'))
    last_event = event_line(latest)

    return {
        'orderId': order_id,
        'trackingNumber': tracking_no,
        'status': STATUS_CN.get(status_code, ''),
        'status_code': status_code,
        'last_update': latest.get('eventTime') or '',
        'last_event': last_event,
        'signed': status_code == 'delivered',
    }


def format_events(events):
    """全部跟踪过程（按时间倒序，最新在前）"""
    events = sorted(events or [],
                    key=lambda e: e.get('eventTime') or '',
                    reverse=True)
    out = []
    for e in events:
        status_code = status_of(e.get('activity'), e.get('eventCode'),
                                e.get('sourceActivity'))
        out.append({
            'time': e.get('eventTime') or '',
            'event': event_line(e),
            'status_code': status_code,
        })
    return out


# SSD track_status → 前端status_code（与UBI同一套词汇）
# AF已上网 ND运输途中 CC已妥投 CF妥投失败 UE已退件；
# CF/UE归入exception，具体事由由last_event轨迹文案承载
SSD_STATUS_MAP = {
    'AF': 'picked_up',
    'ND': 'in_transit',
    'CC': 'delivered',
    'CF': 'exception',
    'UE': 'exception',
}


def format_ssd_result(order_id, tracking_no, info):
    """把SSD跟踪信息格式化为前端需要的重点信息（状态以track_status为准）"""
    if not info:
        return empty_result(order_id, tracking_no)
    events = sorted(info.get('events') or [],
                    key=lambda e: e.get('eventTime') or '',
                    reverse=True)
    status_code = SSD_STATUS_MAP.get((info.get('track_status') or '').upper())
    if not status_code and events:
        # track_status缺失时按最新事件文案兜底
        status_code = status_of(events[0].get('activity'),
                                events[0].get('eventCode'))
    if not status_code:
        return empty_result(order_id, tracking_no)
    if events:
        last_update = (events[0].get('eventTime')
                       or info.get('newest_track_date') or '')
        last_event = event_line(events[0])
    else:
        # 轨迹列表为空时取接口的最新轨迹字段
        last_update = info.get('newest_track_date') or ''
        last_event = info.get('newest_track_content') or ''
    return {
        'orderId': order_id,
        'trackingNumber': tracking_no,
        'status': STATUS_CN.get(status_code, ''),
        'status_code': status_code,
        'last_update': last_update,
        'last_event': last_event,
        'signed': status_code == 'delivered',
    }


# 中通eventType → 前端status_code（trackList最新节点兜底映射，文档5.3）
# 90预报→已预报 11入库→已揽收；32出库/10到货/99/60/00/空/其余→运输中。
# 订单status为00/01时直接判已签收。
ZTO_EVENT_TYPE_STATUS = {
    '90': 'info_received',
    '11': 'picked_up',
}


def zto_status_code(order_status, events):
    """中通状态推导：订单status优先，其次最新轨迹文案，最后eventType兜底"""
    if str(order_status or '') in ('00', '01'):
        return 'delivered'
    if not events:
        return ''
    latest = events[0]
    if '签收' in (latest.get('activity') or ''):
        return 'delivered'
    code = status_of(latest.get('activity'), latest.get('eventCode'))
    if code != 'in_transit':
        return code
    return ZTO_EVENT_TYPE_STATUS.get(
        str(latest.get('eventCode') or ''), 'in_transit')


def format_zto_result(order_id, tracking_no, info):
    """把中通跟踪信息格式化为前端需要的重点信息（状态见zto_status_code）"""
    if not info:
        return empty_result(order_id, tracking_no)
    events = sorted(info.get('events') or [],
                    key=lambda e: e.get('eventTime') or '',
                    reverse=True)
    status_code = zto_status_code(info.get('order_status'), events)
    if not status_code:
        return empty_result(order_id, tracking_no)
    return {
        'orderId': order_id,
        'trackingNumber': tracking_no,
        'status': STATUS_CN.get(status_code, ''),
        'status_code': status_code,
        'last_update': (events[0].get('eventTime') if events else '') or '',
        'last_event': event_line(events[0]) if events else '',
        'signed': status_code == 'delivered',
    }
