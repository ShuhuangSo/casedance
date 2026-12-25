"""
马帮ERP接口（从mbapi项目FastAPI移植到DRF，接口路径/请求/响应保持不变）

所有端点免认证（与原项目一致），但 /mb/sql-query/ 限制为仅允许查询
orders / items 两张订单表，防止全库数据泄露。
"""
from datetime import datetime, date
from decimal import Decimal
from pathlib import Path
import json
import re

import openpyxl
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView


class BadRequest(APIException):
    """400错误，错误体保持FastAPI风格 {"detail": "..."}"""
    status_code = status.HTTP_400_BAD_REQUEST
    default_detail = 'Bad request'
    default_code = 'bad_request'

from casedance.celery import app as celery_app
from mercado.models import ShippingAreaCode, ShippingPrice
from mbapi.models import MbNotifyBatch, MbNotifyConfig, MbNotifyLog, Orders, OrderItems
from mbapi.tasks import (get_orders_task, get_day_orders_report_task,
                         get_week_orders_report_task, execute_query_dict,
                         send_feishu_low_profit_notify,
                         sync_low_profit_orders,
                         send_unfollowed_orders_reminder)
from mbapi.tracking import (SSD_SHIPPING_METHODS, TRACK_BATCH_SIZE,
                            UBI_SHIPPING_METHODS, ZTO_SHIPPING_METHODS,
                            TrackingError, empty_result,
                            format_events, format_result, format_ssd_result,
                            format_zto_result, ssd_track, ubi_track,
                            zto_track)
from mbapi.utils import load_config, update_cookie

# sql-query 仅允许查询的表
_ALLOWED_SQL_TABLES = ('orders', 'items')


# ====================== 公共辅助 ======================

def parse_dt(value, field):
    """解析查询参数时间（支持到日/到分/到秒），失败抛400"""
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    raise BadRequest(f'{field}时间格式错误，应为YYYY-MM-DD HH:MM:SS')


def calc_post_price(area, weight, carrier_code):
    """
    计算订单运费
    参数:
        area: 区域
        weight: 重量(克)
        carrier_code: 物流渠道代码
    返回: 运费计算结果
    """
    # 查询符合条件的物流价格（area=None 时匹配 area IS NULL）
    price = ShippingPrice.objects.filter(area=area,
                                         carrier_code=carrier_code,
                                         min_weight__lte=weight,
                                         max_weight__gte=weight).first()

    if not price:
        return 0

    # 计算运费: calc_price * weight / 1000 + basic_price
    total_price = (price.calc_price * weight / 1000) + price.basic_price
    return round(total_price, 2)


# 获取邮编分区（mercado模型，键名与原项目AreaCode保持一致）
def get_area_list(country_code, post_code):
    rows = ShippingAreaCode.objects.filter(
        country=country_code,
        postcode=post_code).values('carrier_name', 'area', 'is_avaiable',
                                   'carrier_code')
    return [{
        'name': r['carrier_name'],
        'area': r['area'],
        'is_service': r['is_avaiable'],
        'ship_code': r['carrier_code']
    } for r in rows]


def sanitize_sql(raw_sql):
    """去掉注释和字符串字面量，防止用注释/字符串绕过校验"""
    s = re.sub(r'/\*.*?\*/', ' ', raw_sql, flags=re.S)
    s = re.sub(r'--[^\n\r]*', ' ', s)
    s = re.sub(r'#[^\n\r]*', ' ', s)
    s = re.sub(r"'([^']|'')*'", "''", s)
    return s


def check_sql_allowed(raw_sql):
    """白名单校验：仅允许查询 orders/items 表的SELECT语句"""
    # MySQL版本注释 /*! ... */ 内容会被真实执行，注释剥离前先拒绝
    if '/*!' in raw_sql.lower():
        return False
    s = sanitize_sql(raw_sql)
    if ';' in s:
        return False
    low = s.lower()
    for bad in ('outfile', 'dumpfile'):
        if bad in low:
            return False
    if re.search(r'\b(?:sleep|benchmark|load_file)\s*\(', low):
        return False
    # 提取所有 FROM/JOIN 后的表名（含逗号连接的多表）
    for m in re.finditer(r'\b(?:from|join)\s+([`\w.$]+(?:\s*,\s*[`\w.$]+)*)',
                         s,
                         flags=re.I):
        for ident in m.group(1).split(','):
            name = ident.strip().strip('`').lower().split('.')[-1]
            if name not in _ALLOWED_SQL_TABLES:
                return False
    return True


# ====================== /mb/ 端点 ======================

def serialize_order_item(it):
    """订单商品全量字段"""
    return {
        'id': it.id,
        'sku': it.sku,
        'item_name': it.item_name,
        'item_qty': it.item_qty,
        'image_url': it.image_url,
        'platform_property': it.platform_property,
        'item_id': it.item_id,
        'item_url': it.item_url,
        'item_cost': it.item_cost,
    }


def serialize_order(o):
    """订单全量字段（含商品明细），时间统一YYYY-MM-DD HH:MM:SS"""
    def fmt_dt(dt):
        return dt.strftime('%Y-%m-%d %H:%M:%S') if dt else None

    return {
        'id': o.id,
        'order_number': o.order_number,
        'is_refund': o.is_refund,
        'is_change_confirm': o.is_change_confirm,
        'order_id': o.order_id,
        'platform_number': o.platform_number,
        'platform_status': o.platform_status,
        'order_note': o.order_note,
        'paid_time': fmt_dt(o.paid_time),
        'order_sent_time': fmt_dt(o.order_sent_time),
        'create_time': fmt_dt(o.create_time),
        'carrier_company': o.carrier_company,
        'carrier_name': o.carrier_name,
        'selected_carrier': o.selected_carrier,
        'tracking_number': o.tracking_number,
        'country_code': o.country_code,
        'store_name': o.store_name,
        'platform': o.platform,
        'order_weight': o.order_weight,
        'sku_total_qty': o.sku_total_qty,
        'order_status': o.order_status,
        'is_resent': o.is_resent,
        'resent_reason': o.resent_reason,
        'resent_sn': o.resent_sn,
        'buyer_id': o.buyer_id,
        'buyer_name': o.buyer_name,
        'phone': o.phone,
        'country': o.country,
        'state': o.state,
        'city': o.city,
        'post_code': o.post_code,
        'address': o.address,
        'email': o.email,
        'postage_in_f': o.postage_in_f,
        'postage_in_rmb': o.postage_in_rmb,
        'postage_out_rmb': o.postage_out_rmb,
        'platform_fee_f': o.platform_fee_f,
        'order_price_f': o.order_price_f,
        'order_price_rmb': o.order_price_rmb,
        'product_cost': o.product_cost,
        'currency': o.currency,
        'platform_fee_rmb': o.platform_fee_rmb,
        'profit_rmb': o.profit_rmb,
        'profit_f': o.profit_f,
        'margin': o.margin,
        'ad_fee_f': o.ad_fee_f,
        'ad_fee_rmb': o.ad_fee_rmb,
        'ex_rate': o.ex_rate,
        'transaction_id': o.transaction_id,
        'platform_note': o.platform_note,
        'is_notified': o.is_notified,
        'notified_time': fmt_dt(o.notified_time),
        'order_items': [serialize_order_item(it) for it in o.order_items.all()],
    }


class AllOrdersView(APIView):
    """订单列表：分页全量返回，支持时间范围/精确过滤/模糊搜索/布尔与利润区间过滤"""
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        try:
            page = int(request.query_params.get('page', 1))
            page_size = int(request.query_params.get('page_size', 50))
        except (TypeError, ValueError):
            raise BadRequest('page/page_size必须为整数')
        page = max(page, 1)
        page_size = min(max(page_size, 1), 500)

        qs = Orders.objects.prefetch_related('order_items')
        # 付款时间范围（只给日期时结束日覆盖整天）
        start_time = request.query_params.get('start_time')
        if start_time:
            qs = qs.filter(paid_time__gte=parse_dt(start_time, 'start_time'))
        end_time = request.query_params.get('end_time')
        if end_time:
            end_dt = parse_dt(end_time, 'end_time')
            if len(end_time.strip()) <= 10:  # 只给日期时覆盖整天
                end_dt = end_dt.replace(hour=23, minute=59, second=59)
            qs = qs.filter(paid_time__lte=end_dt)
        # 精确过滤
        for param in ('store_name', 'platform', 'order_status'):
            value = request.query_params.get(param)
            if value:
                qs = qs.filter(**{param: value})
        # 模糊搜索
        order_number = request.query_params.get('order_number')
        if order_number:
            qs = qs.filter(order_number__icontains=order_number)
        tracking_number = request.query_params.get('tracking_number')
        if tracking_number:
            qs = qs.filter(tracking_number__icontains=tracking_number)
        keyword = request.query_params.get('keyword')
        if keyword:
            qs = qs.filter(Q(order_number__icontains=keyword)
                           | Q(platform_number__icontains=keyword)
                           | Q(tracking_number__icontains=keyword)
                           | Q(buyer_name__icontains=keyword)
                           | Q(order_id__icontains=keyword))
        # 商品编号搜索：命中订单商品明细中任一商品即返回该订单
        # （子查询过滤，多商品命中不产生重复订单）
        item_id = request.query_params.get('item_id')
        if item_id:
            order_ids = OrderItems.objects.filter(
                item_id__icontains=item_id).values_list('order', flat=True)
            qs = qs.filter(id__in=order_ids)
        # 布尔过滤（1/0）
        for param in ('is_refund', 'is_resent', 'is_notified'):
            raw = request.query_params.get(param)
            if raw is None or raw == '':
                continue
            if raw in ('1', 'true', 'True'):
                qs = qs.filter(**{param: True})
            elif raw in ('0', 'false', 'False'):
                qs = qs.filter(**{param: False})
            else:
                raise BadRequest(param + '仅支持1/0')
        # 利润区间（profit_rmb为NULL的订单被排除）
        profit_min = request.query_params.get('profit_min')
        if profit_min:
            try:
                qs = qs.filter(profit_rmb__gte=float(profit_min))
            except ValueError:
                raise BadRequest('profit_min必须为数字')
        profit_max = request.query_params.get('profit_max')
        if profit_max:
            try:
                qs = qs.filter(profit_rmb__lte=float(profit_max))
            except ValueError:
                raise BadRequest('profit_max必须为数字')

        qs = qs.order_by('-paid_time', '-id')
        total = qs.count()
        start = (page - 1) * page_size
        return Response({
            'total': total,
            'page': page,
            'page_size': page_size,
            'results': [serialize_order(o) for o in qs[start:start + page_size]],
        })


class SqlQueryView(APIView):
    """执行安全SQL查询（仅支持SELECT，仅允许查询orders/items表）"""
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        sql_query = request.data
        if not isinstance(sql_query, dict):
            raise BadRequest('SQL语句不能为空')
        if not sql_query.get('sql'):
            raise BadRequest('SQL语句不能为空')

        # 修复后的表名转换逻辑（保持表名小写）
        safe_sql = sql_query['sql'].replace('mb_orders', 'orders').replace(
            'ORDERS', 'orders').replace('Orders', 'orders')
        raw_sql = safe_sql.strip()

        if not raw_sql.upper().startswith('SELECT'):
            raise PermissionDenied('仅支持SELECT查询')

        # 表白名单校验（防止查询orders/items以外的表）
        if not check_sql_allowed(raw_sql):
            raise PermissionDenied('仅允许查询 orders 和 items 表')

        try:
            result = execute_query_dict(raw_sql)

            # 转换Decimal/datetime类型（对齐FastAPI jsonable_encoder输出）
            for row in result:
                for key, value in row.items():
                    if isinstance(value, Decimal):
                        row[key] = float(value)
                    elif isinstance(value, datetime):
                        row[key] = value.isoformat()
                    elif isinstance(value, date):
                        row[key] = value.isoformat()

            return Response({'status': 'success', 'data': result})

        except Exception as e:
            raise BadRequest(f'执行查询失败: {str(e)}')


class TaskResultView(APIView):
    """单个Celery任务结果查询"""
    authentication_classes = []
    permission_classes = []

    def get(self, request, task_id):
        result = celery_app.AsyncResult(task_id)
        if result.ready():
            return Response({'task_status': 'completed', 'result': result.result})
        else:
            return Response({'task_status': 'pending'})


class SyncOrdersView(APIView):
    """同步mb订单数据"""
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        """
        获取mb订单数据
        参数:
            start_time: 开始时间 (格式: YYYY-MM-DD HH:MM:SS)
            end_time: 结束时间 (格式: YYYY-MM-DD HH:MM:SS)
        """
        time_range = request.data if isinstance(request.data, dict) else {}
        start_time = time_range.get('start_time')
        end_time = time_range.get('end_time')

        if not start_time or not end_time:
            raise BadRequest('必须提供start_time和end_time参数')

        task = get_orders_task.delay(start_time, end_time)
        return Response({'status': 'started', 'task_id': task.id})


class CeleryTasksView(APIView):
    """获取所有Celery任务状态"""
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        """
        获取所有Celery任务状态
        参数:
            limit_completed: 限制返回的已完成任务数量，默认10条
        """
        try:
            limit_completed = int(request.GET.get('limit_completed', 10))
        except (TypeError, ValueError):
            raise BadRequest('limit_completed必须为整数')

        inspector = celery_app.control.inspect()

        # 获取活跃任务
        active = inspector.active() or {}

        # 获取所有配置的定时任务计划
        scheduled = {
            'configured_schedules':
            {
                k: {
                    'task': v['task'],
                    'schedule': str(v['schedule'])
                }
                for k, v in celery_app.conf.beat_schedule.items()
            },
            'pending_schedules': inspector.scheduled() or {}
        }
        # 获取保留任务
        reserved = inspector.reserved() or {}

        # 获取已完成任务(需要配置结果后端)
        completed_tasks = []
        if celery_app.backend:
            try:
                # 限制获取的任务ID数量，避免Redis操作过于耗时
                task_ids = celery_app.backend.client.keys(
                    'celery-task-meta-*')[-limit_completed:]
                for task_id in task_ids:
                    task_id = task_id.decode().replace('celery-task-meta-', '')
                    try:
                        # 简化获取任务元数据的操作
                        task_meta = celery_app.backend.get_task_meta(task_id)
                        if task_meta.get('status') in [
                                'SUCCESS', 'FAILURE', 'REVOKED'
                        ]:
                            # 只返回必要信息，避免处理过大的result
                            date_done = task_meta.get('date_done')
                            if date_done:
                                # 简化时间处理
                                try:
                                    if isinstance(date_done, str):
                                        date_done = datetime.fromisoformat(
                                            date_done)
                                    formatted_time = date_done.strftime(
                                        "%Y-%m-%d %H:%M:%S")
                                except:
                                    formatted_time = str(date_done)
                            else:
                                formatted_time = None

                            # 限制result大小
                            result = task_meta.get('result')
                            if result and isinstance(result, (dict, list)):
                                # 对于复杂结果，只返回类型信息
                                result = f"{type(result).__name__} (data omitted for performance)"

                            completed_tasks.append({
                                'id': task_id,
                                'status': task_meta.get('status'),
                                'result': result,
                                'date_done': formatted_time
                            })
                    except Exception as task_e:
                        # 单个任务出错不影响整体
                        continue

                # 简单排序，避免复杂操作
                completed_tasks.sort(key=lambda x: x['date_done'] or '',
                                     reverse=True)

            except Exception as e:
                print(f"获取任务信息出错: {str(e)}")  # 添加错误日志

        return Response({
            'active': active,
            'scheduled': scheduled,
            'reserved': reserved,
            'completed': completed_tasks,
            'info': f"已限制返回{limit_completed}条最近的完成任务以优化性能"
        })


class DayOrdersReportView(APIView):
    """发送每日订单报告"""
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        """
        手动获取昨天订单报告，并发送到飞书
        """
        task = get_day_orders_report_task.delay()
        return Response({'status': 'started', 'task_id': task.id})


class WeekOrdersReportView(APIView):
    """发送每周订单报告"""
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        """
        手动获取上一周订单报告，并发送到飞书
        """
        task = get_week_orders_report_task.delay()
        return Response({'status': 'started', 'task_id': task.id})


class MbTokenView(APIView):
    """获取已保存的mb token"""
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        """
        获取mb_token.json文件中的cookie和update_time
        """
        config = load_config()
        return Response({
            'cookie': config['cookie'],
            'update_time': config['update_time']
        })


class UpdateCookieView(APIView):
    """更新mbtoken"""
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        """
        更新mb_token.json文件中的cookie值
        参数:
            c_value: 新的cookie值
        """
        body = request.data if isinstance(request.data, dict) else {}
        c_value = body.get('c_value')
        if c_value is None:
            raise BadRequest('必须提供c_value参数')

        update_cookie(c_value)

        return Response({'status': 'success', 'message': 'cookie更新成功'})


class GetOrderInfoView(APIView):
    """获取mb订单额外信息(客服信息)"""
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        """
        获取mb订单额外信息
        参数:
            order_nums: 订单编号列表
        """
        body = request.data if isinstance(request.data, dict) else {}
        if 'order_nums' not in body:
            raise BadRequest('必须提供order_nums参数')
        order_nums = body.get('order_nums')

        order_list = []
        if order_nums:
            for order_num in order_nums:
                order = Orders.objects.filter(order_number=order_num).first()
                if not order:
                    continue
                order_items = list(
                    OrderItems.objects.filter(order=order).values(
                        'item_cost', 'sku', 'platform_property'))
                # 获取邮编分区
                area_list = get_area_list(order.country_code, order.post_code)
                # 添加信封渠道
                if order.country_code == 'AU':
                    area_list.append({
                        'name': '信封',
                        'area': None,
                        'is_service': True,
                        'ship_code': 'ZMAU-L'
                    })
                post_list = []
                for i in area_list:
                    postage = calc_post_price(i['area'],
                                              int(order.order_weight),
                                              i['ship_code'])
                    post_list.append({
                        'name': i['name'],
                        'area': i['area'],
                        'is_service': i['is_service'],
                        'postage': postage
                    })

                # 按postage从小到大排序
                post_list.sort(key=lambda x: x['postage'])
                order_list.append({
                    'order_number': order.order_number,
                    'postage_out_rmb': order.postage_out_rmb,
                    'profit_rmb': round(float(order.profit_rmb), 2),
                    'order_items': order_items,
                    'post_list': post_list
                })

        return Response({'order_list': order_list})


class GetOrderListView(APIView):
    """获取mb订单列表额外信息(订单列表页)"""
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        """
        获取mb订单列表额外信息(订单列表页)
        参数:
            orders: 订单列表，格式示例:
            [{
                orderNumber: "081298327265",
                country: "澳大利亚",
                postCode: "2848",
                weight: "80"
            }]
        """
        orders = request.data
        if not isinstance(orders, list):
            raise BadRequest('必须提供订单列表参数')

        order_list = []
        if orders:
            for od in orders:
                order_num = od.get('orderNumber', '')
                country = od.get('country', '')
                country_code = 'AU' if country == '澳大利亚' else 'GB' if country == '英国' else ''
                post_code = od.get('postCode', '')
                try:
                    weight = int(od.get('weight', 0))
                except (ValueError, TypeError):
                    weight = 0

                # 获取邮编分区
                area_list = get_area_list(country_code, post_code)
                # 添加信封渠道
                if country_code == 'AU':
                    area_list.append({
                        'name': '信封',
                        'area': None,
                        'is_service': True,
                        'ship_code': 'ZMAU-L'
                    })
                post_list = []
                # 英国添加联邮通(普货)渠道
                if country_code == 'GB':
                    post_list.append({
                        'name':
                        '联邮通(普货)',
                        'area':
                        None,
                        'is_service':
                        True,
                        'postage':
                        calc_post_price(None, weight, '4PX_WBP')
                    })
                for i in area_list:
                    postage = calc_post_price(i['area'], weight, i['ship_code'])
                    post_list.append({
                        'name': i['name'],
                        'area': i['area'],
                        'is_service': i['is_service'],
                        'postage': postage if weight else 0
                    })

                # 按postage从小到大排序
                post_list.sort(key=lambda x: x['postage'])
                order_list.append({'order_number': order_num, 'post_list': post_list})

        return Response({'order_list': order_list})


def query_tracking(trackings):
    """
    校验并批量查询跟踪信息（UBI走eTower，SSD走澳邮接口，中通国际走ZTO接口）
    返回(基础结果列表, 原始事件列表)，与trackings等长
    """
    results = [None] * len(trackings)
    events_all = [None] * len(trackings)
    ubi_items = []  # (序号, 订单号, 跟踪号)
    ssd_items = []
    zto_items = []
    for idx, item in enumerate(trackings):
        item = item if isinstance(item, dict) else {}
        order_id = item.get('orderId') or ''
        tracking_no = (item.get('trackingNumber') or '').strip()
        shipping_method = (item.get('shippingMethod') or '').strip()
        if not tracking_no:
            results[idx] = empty_result(order_id, tracking_no)
            events_all[idx] = []
        elif shipping_method in UBI_SHIPPING_METHODS:
            ubi_items.append((idx, order_id, tracking_no))
        elif shipping_method in SSD_SHIPPING_METHODS:
            ssd_items.append((idx, order_id, tracking_no))
        elif shipping_method in ZTO_SHIPPING_METHODS:
            zto_items.append((idx, order_id, tracking_no))
        else:
            # 不支持的渠道暂不查询，返回空跟踪信息
            results[idx] = empty_result(order_id, tracking_no)
            events_all[idx] = []

    if ubi_items:
        try:
            # 分批批量查询并合并事件
            events_map = {}
            tracking_nos = [t for _, _, t in ubi_items]
            for i in range(0, len(tracking_nos), TRACK_BATCH_SIZE):
                data = ubi_track(tracking_nos[i:i + TRACK_BATCH_SIZE])
                for ev in data.get('trackParcelEvents') or []:
                    events_map[ev.get('trackingNo')] = ev.get('events') or []
            for idx, order_id, tracking_no in ubi_items:
                evs = events_map.get(tracking_no) or []
                results[idx] = format_result(order_id, tracking_no, evs)
                events_all[idx] = evs
        except TrackingError as e:
            raise APIException(str(e))

    if ssd_items:
        try:
            info_map = {}
            tracking_nos = [t for _, _, t in ssd_items]
            for i in range(0, len(tracking_nos), TRACK_BATCH_SIZE):
                info_map.update(ssd_track(tracking_nos[i:i + TRACK_BATCH_SIZE]))
            for idx, order_id, tracking_no in ssd_items:
                info = info_map.get(tracking_no)
                results[idx] = format_ssd_result(order_id, tracking_no, info)
                events_all[idx] = (info or {}).get('events') or []
        except TrackingError as e:
            raise APIException(str(e))

    if zto_items:
        try:
            # zto_track内部按单批20个分批查询
            info_map = zto_track([t for _, _, t in zto_items])
            for idx, order_id, tracking_no in zto_items:
                info = info_map.get(tracking_no)
                results[idx] = format_zto_result(order_id, tracking_no, info)
                events_all[idx] = (info or {}).get('events') or []
        except TrackingError as e:
            raise APIException(str(e))

    return results, events_all


class GetTrackingInfoView(APIView):
    """获取订单物流跟踪信息"""
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        """
        物流跟踪查询（目前支持UBI/SSD/中通国际公司渠道，其余渠道返回空跟踪信息）
        参数:
            trackings: 跟踪列表，格式示例:
            [{"orderId": "MB202611010001",
              "trackingNumber": "YT1234567890",
              "shippingMethod": "云途-美国"}]
        """
        body = request.data if isinstance(request.data, dict) else {}
        trackings = body.get('trackings')
        if not isinstance(trackings, list):
            raise BadRequest('必须提供trackings列表参数')

        results, _ = query_tracking(trackings)
        return Response({'results': results})


class GetTrackingDetailView(APIView):
    """获取订单物流全部跟踪过程"""
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        """
        全部跟踪过程查询（入参同get_tracking_info）
        在原字段基础上多返回events轨迹列表，每条含time/event/status_code，
        按时间倒序最新在前；不支持的渠道或无轨迹时events为空列表
        """
        body = request.data if isinstance(request.data, dict) else {}
        trackings = body.get('trackings')
        if not isinstance(trackings, list):
            raise BadRequest('必须提供trackings列表参数')

        results, events_all = query_tracking(trackings)
        for result, evs in zip(results, events_all):
            result['events'] = format_events(evs)
        return Response({'results': results})


class NotifySettingsView(APIView):
    """低利润通知设置查询/更新（单例：抓取天数、低利润阈值）"""
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        config = MbNotifyConfig.get_solo()
        return Response({
            'fetch_days': config.fetch_days,
            'profit_threshold': config.profit_threshold,
            'updated_at': config.updated_at,
        })

    def post(self, request):
        body = request.data if isinstance(request.data, dict) else {}
        config = MbNotifyConfig.get_solo()
        updated = False
        if 'fetch_days' in body:
            try:
                days = int(body['fetch_days'])
            except (TypeError, ValueError):
                raise BadRequest('fetch_days必须为1-365的整数')
            if not 1 <= days <= 365:
                raise BadRequest('fetch_days必须为1-365的整数')
            config.fetch_days = days
            updated = True
        if 'profit_threshold' in body:
            try:
                threshold = float(body['profit_threshold'])
            except (TypeError, ValueError):
                raise BadRequest('profit_threshold必须为不小于0的数值')
            if threshold < 0:
                raise BadRequest('profit_threshold必须为不小于0的数值')
            config.profit_threshold = threshold
            updated = True
        if not updated:
            raise BadRequest('必须提供fetch_days或profit_threshold参数')
        config.save()
        return Response({
            'fetch_days': config.fetch_days,
            'profit_threshold': config.profit_threshold,
            'updated_at': config.updated_at,
        })


class NotifyLogsView(APIView):
    """低利润通知日志查询：无batch_id查批次列表，带batch_id查批次明细"""
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        try:
            page = int(request.query_params.get('page', 1))
            page_size = int(request.query_params.get('page_size', 20))
        except (TypeError, ValueError):
            raise BadRequest('page/page_size必须为整数')
        page = max(page, 1)
        page_size = min(max(page_size, 1), 100)

        batch_id = request.query_params.get('batch_id')
        if batch_id:
            # 明细模式：查批次内逐单通知快照
            batch = MbNotifyBatch.objects.filter(batch_id=batch_id).first()
            if not batch:
                raise BadRequest('批次不存在')
            logs = MbNotifyLog.objects.filter(batch=batch)
            loss_type = request.query_params.get('loss_type')
            if loss_type:
                if loss_type not in ('亏本', '低利润'):
                    raise BadRequest("loss_type仅支持'亏本'或'低利润'")
                logs = logs.filter(loss_type=loss_type)
            logs = logs.order_by('paid_time', 'id')
            total = logs.count()
            start = (page - 1) * page_size
            results = [{
                'order_number': log.order_number,
                'store_name': log.store_name,
                'feishu_user_id': log.feishu_user_id,
                'paid_time': log.paid_time,
                'order_amount_f': log.order_amount_f,
                'currency': log.currency,
                'item_ids': log.item_ids,
                'profit_rmb': log.profit_rmb,
                'loss_type': log.loss_type,
                'notified_time': log.notified_time,
            } for log in logs[start:start + page_size]]
            return Response({
                'total': total,
                'page': page,
                'page_size': page_size,
                'batch_id': batch_id,
                'results': results,
            })

        # 批次列表模式
        batches = MbNotifyBatch.objects.all()
        start_time = request.query_params.get('start_time')
        end_time = request.query_params.get('end_time')
        if start_time:
            batches = batches.filter(
                created_at__gte=parse_dt(start_time, 'start_time'))
        if end_time:
            end_dt = parse_dt(end_time, 'end_time')
            if len(end_time.strip()) <= 10:  # 只给日期时覆盖整天
                end_dt = end_dt.replace(hour=23, minute=59, second=59)
            batches = batches.filter(created_at__lte=end_dt)
        notify_status = request.query_params.get('notify_status')
        if notify_status:
            batches = batches.filter(notify_status=notify_status)
        batches = batches.order_by('-created_at')
        total = batches.count()
        start = (page - 1) * page_size
        results = [{
            'batch_id': b.batch_id,
            'created_at': b.created_at,
            'start_time': b.start_time,
            'end_time': b.end_time,
            'fetch_days': b.fetch_days,
            'profit_threshold': b.profit_threshold,
            'fetch_status': b.fetch_status,
            'fetch_message': b.fetch_message,
            'total_fetched': b.total_fetched,
            'notified_count': b.notified_count,
            'loss_count': b.loss_count,
            'low_profit_count': b.low_profit_count,
            'notify_status': b.notify_status,
            'notify_message': b.notify_message,
        } for b in batches[start:start + page_size]]
        return Response({
            'total': total,
            'page': page,
            'page_size': page_size,
            'results': results,
        })


class SyncLowProfitOrdersView(APIView):
    """手动触发低利润检查通知（测试用），结果经 /mb/result/<task_id> 查询"""
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        body = request.data if isinstance(request.data, dict) else {}
        start_time = body.get('start_time')
        end_time = body.get('end_time')
        if bool(start_time) != bool(end_time):
            raise BadRequest('start_time和end_time必须同时提供')
        task = sync_low_profit_orders.delay(start_time, end_time)
        return Response({'status': 'started', 'task_id': task.id})


class NotifyResendView(APIView):
    """重发飞书通知（批次发送失败后补发），同步执行并返回发送结果。

    已发送成功（sent）的批次不允许重发，避免多维表格出现重复行。
    """
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        body = request.data if isinstance(request.data, dict) else {}
        batch_id = (body.get('batch_id') or '').strip()
        if not batch_id:
            raise BadRequest('batch_id必填')
        batch = MbNotifyBatch.objects.filter(batch_id=batch_id).first()
        if not batch:
            raise BadRequest('批次不存在')
        if batch.notify_status == 'sent':
            raise BadRequest('该批次已发送成功，无需重发')
        if not batch.logs.exists():
            raise BadRequest('该批次无通知明细，无法发送')
        send_feishu_low_profit_notify(batch)
        batch.refresh_from_db()
        return Response({
            'batch_id': batch_id,
            'notify_status': batch.notify_status,
            'notify_message': batch.notify_message,
        })


class UnfollowedReminderView(APIView):
    """手动触发未跟进订单群提醒（测试用），结果经 /mb/result/<task_id> 查询"""
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        task = send_unfollowed_orders_reminder.delay()
        return Response({'status': 'started', 'task_id': task.id})


# ====================== /logistic/ 端点 ======================

class ImportAreaCodeView(APIView):
    """导入物流分区代码"""
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        excel_path = Path(settings.MEDIA_ROOT) / 'load' / 'area_code.xlsx'

        if not excel_path.exists():
            raise NotFound('Excel文件不存在')

        try:
            # 使用openpyxl读取Excel文件
            workbook = openpyxl.load_workbook(excel_path)
            sheet = workbook.active

            # 获取标题行
            headers = [cell.value for cell in sheet[1]]
            required_columns = [
                'country_code', 'name', 'ship_code', 'post_code', 'area',
                'service'
            ]

            # 检查必要列是否存在
            missing_columns = [
                col for col in required_columns if col not in headers
            ]
            if missing_columns:
                raise Exception(
                    f"Excel缺少必要列: {', '.join(missing_columns)}")

            # 准备批量创建的数据（映射到mercado模型，area=None存真NULL）
            to_create = []
            for row in sheet.iter_rows(min_row=2, values_only=True):
                to_create.append(
                    ShippingAreaCode(
                        country=row[headers.index('country_code')],
                        carrier_name=row[headers.index('name')],
                        carrier_code=row[headers.index('ship_code')],
                        postcode=row[headers.index('post_code')],
                        area=row[headers.index('area')],
                        is_avaiable=False
                        if str(row[headers.index('service')]).lower()
                        == "out of network" else True,
                        update_time=datetime.now()))

            # 先删除所有数据再批量创建
            with transaction.atomic():
                ShippingAreaCode.objects.all().delete()
                if to_create:
                    ShippingAreaCode.objects.bulk_create(to_create,
                                                         batch_size=1000)

            return Response({
                "status": "success",
                "created": len(to_create),
                "deleted": "all"  # 表示已删除所有旧数据
            })

        except Exception as e:
            raise BadRequest(f"导入失败: {str(e)}")


class ImportPostPriceView(APIView):
    """导入物流价格数据"""
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        excel_path = Path(settings.MEDIA_ROOT) / 'load' / 'post_price.xlsx'

        if not excel_path.exists():
            raise NotFound('Excel文件不存在')

        try:
            # 使用openpyxl读取Excel文件
            workbook = openpyxl.load_workbook(excel_path)
            sheet = workbook.active

            # 获取标题行
            headers = [cell.value for cell in sheet[1]]
            required_columns = [
                'country_code', 'carrier_name', 'carrier_code', 'min_weight',
                'max_weight', 'area', 'basic_price', 'calc_price',
                'volume_ratio', 'is_elec'
            ]

            # 检查必要列是否存在
            missing_columns = [
                col for col in required_columns if col not in headers
            ]
            if missing_columns:
                raise Exception(
                    f"Excel缺少必要列: {', '.join(missing_columns)}")

            # 准备批量创建的数据（映射到mercado模型，area=None存真NULL）
            to_create = []
            for row in sheet.iter_rows(min_row=2, values_only=True):
                to_create.append(
                    ShippingPrice(
                        country=row[headers.index('country_code')],
                        carrier_name=row[headers.index('carrier_name')],
                        carrier_code=row[headers.index('carrier_code')],
                        min_weight=row[headers.index('min_weight')],
                        max_weight=row[headers.index('max_weight')],
                        area=row[headers.index('area')],
                        basic_price=row[headers.index('basic_price')],
                        calc_price=row[headers.index('calc_price')],
                        volume_ratio=row[headers.index('volume_ratio')],
                        is_elec=bool(row[headers.index('is_elec')])))

            # 先删除所有数据再批量创建
            with transaction.atomic():
                ShippingPrice.objects.all().delete()
                if to_create:
                    ShippingPrice.objects.bulk_create(to_create,
                                                      batch_size=1000)

            return Response({
                "status": "success",
                "created": len(to_create),
                "deleted": "all"  # 表示已删除所有旧数据
            })

        except Exception as e:
            raise BadRequest(f"导入失败: {str(e)}")
