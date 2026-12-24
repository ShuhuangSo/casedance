"""
UBI(eTower) 物流跟踪查询

sessionId 获取方式参考 get_etower_session.py：
auth.walltechsystem.cn 表单登录后沿重定向链提取 sessionId。
凭证从 settings.ETOWER_USER / settings.ETOWER_PASSWORD（.env）读取。
"""
import re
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
