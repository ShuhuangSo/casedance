from datetime import datetime, timedelta
from decimal import Decimal
import json
import math
import os
import uuid

import requests
from bs4 import BeautifulSoup
from celery import shared_task
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, Q

from bonus.models import Accounts, Manager
from mbapi.models import MbNotifyBatch, MbNotifyConfig, MbNotifyLog, OrderItems, Orders
from mbapi.utils import load_config

# BeautifulSoup解析器：优先lxml（更快更省内存），环境缺lxml时回退内置解析器
try:
    import lxml  # noqa: F401
    _BS_PARSER = 'lxml'
except ImportError:
    _BS_PARSER = 'html.parser'


# 通用时间解析函数，处理各种时间格式和时区信息
def robust_time_parse(time_str, default=None):
    """
    健壮的时间解析函数，能处理多种时间格式和时区信息
    支持格式：
    - YYYY-MM-DD HH:MM:SS
    - YYYY-MM-DD HH:MM
    - YYYY-MM-DD
    - 带有时区信息的格式如：YYYY-MM-DD HH:MM:SS(UTC+8)
    """
    if not time_str or time_str == '--':
        return default

    # 移除时区信息
    if '(UTC+8)' in time_str:
        time_str = time_str.replace(' (UTC+8)', '').replace('(UTC+8)', '')

    # 尝试不同的时间格式
    formats_to_try = ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"]

    for fmt in formats_to_try:
        try:
            return datetime.strptime(time_str, fmt)
        except ValueError:
            continue

    # 如果都失败但格式看起来像 "HH:MM" 类型，尝试添加秒数
    if len(time_str.split(':')) == 2:
        try:
            return datetime.strptime(time_str + ':00', "%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass

    # 最终尝试 - 对于只有日期和小时:分钟的格式
    if ' ' in time_str and len(time_str.split(' ')[1].split(':')) == 2:
        try:
            return datetime.strptime(time_str + ':00', "%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass

    # 如果所有尝试都失败，返回默认值
    if default is not None:
        return default
    raise ValueError(f"无法解析时间字符串: {time_str}")


# 执行SQL查询返回字典列表（对应原Tortoise execute_query_dict）
def execute_query_dict(sql):
    with connection.cursor() as cursor:
        cursor.execute(sql)
        cols = [col[0] for col in cursor.description]
        return [dict(zip(cols, row)) for row in cursor.fetchall()]


# 转换Decimal类型为float
def convert_decimals(obj):
    if isinstance(obj, Decimal):
        return float(obj)
    elif isinstance(obj, dict):
        return {k: convert_decimals(v) for k, v in obj.items()}
    elif isinstance(obj, (list, tuple)):
        return [convert_decimals(item) for item in obj]
    return obj


# 自定义时间获取mb订单任务
@shared_task
def get_orders_task(start_time, end_time):
    return get_mb_orders(start_time, end_time)


# 获取mb最近一周订单任务
@shared_task
def get_oneweek_orders():
    end_date = (datetime.now()).strftime("%Y-%m-%d")
    start_date = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
    # 转换日期格式
    start_time = datetime.strptime(start_date + " 00:00:00",
                                   "%Y-%m-%d %H:%M:%S")
    end_time = datetime.strptime(end_date + " 23:59:59", "%Y-%m-%d %H:%M:%S")
    return get_mb_orders(start_time, end_time)


def get_mb_orders(start_time, end_time, extra_form=None):
    """
    获取mb订单数据
    """
    try:
        # 获取第一页数据确定总页数
        first_page = send_order_requests(start_time, end_time, 1, extra_form=extra_form)
        soup = BeautifulSoup(first_page.content, _BS_PARSER)
        error_p = soup.find('p')

        if first_page.status_code != 200:
            return {"status": "error", "message": "获取订单失败"}
        # 马帮错误页文案会变（如“登录信息已过期;[ERP_xxx]登录信息已超时”），改子串匹配
        if error_p and ('您的登录信息已超时' in (error_p.text or '')
                        or '您的登录信息已过期' in (error_p.text or '')):
            return {"status": "error", "message": "cookies过期"}

        orders_data = first_page.json()
        del soup, error_p, first_page  # 及时释放首页原始内容和解析树

        # 适配新接口格式：检查 success 字段
        if 'success' in orders_data and not orders_data['success']:
            return {
                "status": "error",
                "message": orders_data.get('message') or "接口返回失败"
            }

        # 首页订单先取出（不囤积全量），后续逐页抓取处理，避免内存暴涨导致OOM
        first_orders = orders_data.pop('orderDataList', [])

        # 新接口可能不返回 pageCount，通过实际返回数据量判断是否还有下一页
        page_count = orders_data.get('pageCount')
        if page_count:
            total_page = math.ceil(page_count / 500)
        else:
            total_page = 1 if len(
                first_orders) < 500 else 2  # 如果第一页满500条，尝试获取下一页

        def iter_orders():
            """逐页抓取并产出订单，一页产出完立即释放，不囤积全部订单"""
            nonlocal first_orders
            pending, first_orders = first_orders, None
            for page in range(1, total_page + 1):
                if page > 1:
                    response = send_order_requests(start_time, end_time, page, extra_form=extra_form)
                    pending = (response.json().pop('orderDataList', [])
                               if response.status_code == 200 else [])
                for order in pending:
                    yield order
                pending = []  # 本页订单产出完立即释放

        create_num = 0  # 新增订单数量
        update_num = 0  # 更新订单数量
        total_num = 0  # 抓取订单总数量
        id_list = []  # 订单ID列表（供后续批量拉取商品明细）
        db_ids = []  # 处理过的Orders.id列表（供低利润检查）
        # 逐页处理订单数据
        for order in iter_orders():
            id_list.append(order['id'])
            total_num += 1
            # 物流信息：渠道值在 p.logisticsChannelText 的 title/文本里，
            # 形如 '澳邮信封件ZMAU-L【中通国际】'（完整保存含【】部分）；
            # 注意不能取第一个 <p>——那是"平台送达时间"提示段
            carrier_name = ''
            carrier_company = ''
            cansend1logisticsHtml = order['cansend1logisticsHtml']
            soup = BeautifulSoup(cansend1logisticsHtml, _BS_PARSER)
            p_tag = soup.find('p', class_='logisticsChannelText')
            if p_tag:
                text = (p_tag.get('title') or p_tag.get_text()).strip()
                if text and text != '物流渠道未选择':
                    carrier_name = text

            od = Orders.objects.filter(order_number=order['platformOrderId']
                                       ).first()
            mark_update = False  # 标记是否已更新订单
            if od:
                db_ids.append(od.id)  # 收集本批处理的订单（供低利润检查）
                # 刷新利润/运费成本字段：已结算运费后抓取的利润、发货一段时间后
                # 更新的实际运费成本都比建库时更准确；空值/解析失败保留原值，
                # 值有变化才保存（不影响更新计数）
                new_vals = {}
                for src, dst in (('profit', 'profit_rmb'),
                                 ('profit_original', 'profit_f'),
                                 ('shippingCost', 'postage_out_rmb')):
                    if order.get(src):
                        try:
                            new_vals[dst] = float(
                                order[src].replace('RMB', '').replace(',', ''))
                        except ValueError:
                            pass
                # 退款标记随每次抓取刷新：马帮isRefund为字符串'1'/'2'（'1'=已退款/作废，
                # 兼容int 1），原 == 1 比较字符串永远为False导致抓不到
                if 'isRefund' in order:
                    new_vals['is_refund'] = str(
                        order['isRefund']).strip() == '1'
                # 利润/支出运费更新后利润率同步重算：利润RMB/订单总价RMB*100
                # （本地按RMB口径计算，不采用马帮profit_rate，避免其不随运费回填更新）
                if ('profit_rmb' in new_vals
                        or 'postage_out_rmb' in new_vals) and od.order_price_rmb:
                    profit_now = new_vals.get('profit_rmb', od.profit_rmb)
                    if profit_now is not None:
                        new_vals['margin'] = round(
                            100.0 * profit_now / od.order_price_rmb, 2)
                if any(getattr(od, k) != v for k, v in new_vals.items()):
                    for k, v in new_vals.items():
                        setattr(od, k, v)
                    od.save()
                # 订单更新了发货状态 --> 更新所有可能变化的字段
                if od.order_status != order['showOrderStatusText'] and order[
                        'showOrderStatusText'] == '已发货':
                    od.order_status = order['showOrderStatusText']
                    # 使用全局健壮时间解析函数处理发货时间
                    if order['expressTime'] != '--':
                        if 'expressTimezone' in order and order[
                                'expressTimezone'] and order[
                                    'expressTimezone'] != '--':
                            od.order_sent_time = robust_time_parse(
                                order['expressTimezone'])
                        else:
                            od.order_sent_time = robust_time_parse(
                                order['expressTime'])
                    else:
                        od.order_sent_time = None
                    od.carrier_company = carrier_company  # 物流公司名称
                    od.carrier_name = carrier_name  # 承运商名称
                    od.tracking_number = order['trackNumber']  # 物流跟踪号
                    od.buyer_name = order['buyerName']  # 买家姓名
                    od.country = order['countryCodeEn']  # 国家(英文)
                    od.state = order['province']  # 省/州
                    od.city = order['city']  # 城市
                    od.post_code = order['postCode']  # 邮编
                    od.address = order['street1'] + order[
                        'street2']  # 地址(街道1+街道2)
                    od.email = order['email']  # 买家邮箱
                    od.order_note = order['orderRemarkText']  # 订单备注
                    od.is_change_confirm = True  # 变更是否确认
                    od.save()
                    mark_update = True
                # 仅订单状态变化（退款标记已在上方随每次抓取刷新）
                if od.order_status != order['showOrderStatusText']:
                    od.order_status = order['showOrderStatusText']
                    od.save()
                    mark_update = True
                # 仅物流信息变化
                if od.carrier_name != carrier_name or od.tracking_number != order[
                        'trackNumber']:
                    od.carrier_name = carrier_name  # 承运商名称
                    od.carrier_company = carrier_company  # 物流公司名称
                    od.tracking_number = order['trackNumber']  # 物流跟踪号
                    od.save()
                    mark_update = True
                if mark_update:
                    update_num += 1  # 更新订单数量
                continue
            # 这里可以添加订单处理逻辑
            orders = Orders()
            # 订单基础信息
            orders.order_id = order['id']  # 订单ID（系统内部）
            # 是否退款：马帮isRefund为字符串'1'/'2'（'1'=已退款/作废），兼容int 1
            orders.is_refund = str(order.get('isRefund', '')).strip() == '1'
            orders.order_number = order['platformOrderId']  # 平台订单号
            orders.platform_number = order['salesRecordNumber']  # 销售记录号
            orders.platform_status = order['platform_order_status']  # 平台订单状态
            if '_' in order['platformOrderId']:
                orders.is_resent = True  # 是否重发订单

            # 订单备注信息
            orders.order_note = order['orderRemarkText']  # 订单备注

            # 处理付款时间
            if 'paidTimeTimezone' in order and order[
                    'paidTimeTimezone'] and order['paidTimeTimezone'] != '--':
                orders.paid_time = robust_time_parse(order['paidTimeTimezone'])
            else:
                orders.paid_time = robust_time_parse(order['paidTime'])

            # 处理发货时间
            if order['expressTime'] != '--':
                if 'expressTimezone' in order and order[
                        'expressTimezone'] and order['expressTimezone'] != '--':
                    orders.order_sent_time = robust_time_parse(
                        order['expressTimezone'])
                else:
                    orders.order_sent_time = robust_time_parse(
                        order['expressTime'])
            else:
                orders.order_sent_time = None

            # 处理创建时间
            if 'createDateTimezone' in order and order[
                    'createDateTimezone'] and order[
                        'createDateTimezone'] != '--':
                orders.create_time = robust_time_parse(
                    order['createDateTimezone'])
            else:
                orders.create_time = robust_time_parse(order['createDate'])

            # 注：原代码此处给 orders.order_deliver_time 赋值，但模型无该字段（死代码），迁移时移除

            orders.carrier_company = carrier_company  # 物流公司名称
            orders.carrier_name = carrier_name  # 承运商名称
            orders.selected_carrier = order['shippingService']  # 选择的物流服务
            orders.tracking_number = order['trackNumber']  # 物流跟踪号

            # 店铺和平台信息
            orders.country_code = order['countryCode']  # 国家代码
            orders.store_name = order['shopIdText']  # 店铺名称
            orders.platform = order['platformIdText']  # 平台名称

            # 订单状态和重量
            orders.order_weight = order['orderWeight']  # 订单重量
            orders.order_status = order['showOrderStatusText']  # 订单状态显示文本

            # 买家信息
            orders.buyer_id = order['buyerUserId']  # 买家ID
            orders.buyer_name = order['buyerName']  # 买家姓名
            orders.country = order['countryCodeEn']  # 国家(英文)
            orders.state = order['province']  # 省/州
            orders.city = order['city']  # 城市
            orders.post_code = order['postCode']  # 邮编
            orders.address = order['street1'] + order['street2']  # 地址(街道1+街道2)
            orders.email = order['email']  # 买家邮箱

            # 价格信息
            # 在orders.save()之前添加以下转换逻辑
            orders.postage_in_f = float(order['shippingFee_original'].replace(
                ',', '')) if order['shippingFee_original'] else 0.0  # 原始运费(外币)
            orders.postage_in_rmb = float(order['shippingFee'].replace(
                ',', '')) if order['shippingFee'] else 0.0  # 运费(人民币)
            orders.postage_out_rmb = float(order['shippingCost'].replace(
                'RMB', '').replace(
                    ',',
                    '')) if order['shippingCost'] else 0.0  # 实际运费成本(去除RMB字符)
            orders.order_price_f = float(
                order['accountOrderFee_original'].replace(',', '')
            ) if order['accountOrderFee_original'] else 0.0  # 订单总价(外币)
            orders.order_price_rmb = float(order['accountOrderFee'].replace(
                ',', '')) if order['accountOrderFee'] else 0.0  # 订单总价(人民币)
            orders.currency = order['currencyId']  # 货币类型
            orders.profit_rmb = float(order['profit'].replace(
                ',', '')) if order['profit'] else 0.0  # 利润(人民币)
            orders.profit_f = float(order['profit_original'].replace(
                ',', '')) if order['profit_original'] else 0.0  # 利润(外币)

            # 利润率：利润RMB/订单总价RMB*100（本地按RMB口径计算，与刷新逻辑一致）；
            # 无利润或无总价时回退马帮profit_rate
            if order['profit'] and orders.order_price_rmb:
                orders.margin = round(
                    100.0 * orders.profit_rmb / orders.order_price_rmb, 2)
            else:
                orders.margin = order['profit_rate']  # 利润率

            # 平台备注
            orders.platform_note = order['buyerMessageText'][:500] if order[
                'buyerMessageText'] else None  # 买家留言/平台备注(截取前500字符)
            orders.save()
            db_ids.append(orders.id)  # 收集本批处理的订单（供低利润检查）
            create_num += 1  # 新增订单数量+1

        # 分批拉取订单商品数据，每批拉完立即解析入库并释放HTML，不囤积（防OOM）
        batch_size = 1000  # 每批处理的订单数量
        for i in range(0, len(id_list), batch_size):
            batch_ids = id_list[i:i + batch_size]
            order_ids = ','.join(batch_ids)
            if not order_ids:
                continue
            response = send_item_requests(order_ids)
            if response.status_code != 200:
                continue
            order_items = response.json()
            all_items = order_items.get('order_list_html_header', {})
            # 逐单解析商品数据并入库
            for order_id, items in all_items.items():
                od = Orders.objects.filter(order_id=order_id).first()
                if od:
                    if od.is_change_confirm:
                        # 订单更新了发货状态 --> 删除所有商品数据，不管有没有变化，都重新
                        OrderItems.objects.filter(order=od).delete()
                        od.sku_total_qty = 0
                        od.is_change_confirm = False
                        od.save()
                    if od.sku_total_qty:
                        # 订单商品项已经更新过了，跳过
                        continue
                    # 解析商品数据
                    soup = BeautifulSoup(items, _BS_PARSER)
                    tr_tags = soup.find_all('tr')
                    for tr in tr_tags:
                        # 获取 SKU 编号
                        sku_tag = tr.find('a',
                                          attrs={"data-copy-id":
                                                 "copySkuNumber"})
                        sku = sku_tag.text
                        # 获取图片
                        img_tag = tr.find('img')
                        img_src = img_tag.get('src')
                        # 获取数量
                        qty_tag = tr.find('span', class_='stock-product-nums')
                        qty = qty_tag.text
                        # 获取item id 和 url
                        item_id_tag = sku_tag.find_next('a')
                        item_id = item_id_tag.text if item_id_tag else ''
                        item_url = item_id_tag['href'] if item_id_tag else ''
                        # 获取商品名称
                        item_name_tag = tr.find(
                            'span', attrs={"data-field": "productName"})
                        item_name = item_name_tag['title']
                        # 获取商品规格
                        specifics_tag = tr.find('p',
                                                attrs={"data-field": "specifics"})
                        specifics = specifics_tag['data-original-title'].replace(
                            "<br/>", ",")
                        # 获取商品成本价格
                        price = None
                        price_td = tr.find('td', attrs={"data-field": "sellPrice"})
                        if price_td:
                            price_p = price_td.find('p')
                            if price_p:
                                price = price_p.text.strip()

                        OrderItems.objects.create(order=od,
                                                  item_id=item_id,
                                                  item_url=item_url,
                                                  platform_property=specifics,
                                                  sku=sku,
                                                  item_name=item_name,
                                                  item_qty=int(qty),
                                                  image_url=img_src,
                                                  item_cost=float(price))
                    # 更新订单商品总数量
                    od.sku_total_qty = len(tr_tags)
                    od.save()
            del all_items, order_items  # 本批处理完立即释放HTML

        return {
            "status":
            "success",
            "message":
            f"获取到 {total_num} 个订单数据，新增 {create_num} 个，更新 {update_num} 个",
            "order_ids": db_ids,  # 本批处理的Orders.id列表（供低利润检查）
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


# 发送请求获取订单数据
def send_order_requests(start_time, end_time, page, extra_form=None):
    config = load_config()
    headers = {
        "cookie": config["cookie"],
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"
    }
    form_data = {
        "queryTime": "paidTime",
        "startTime1": start_time,
        "endTime1": end_time,
        "page": page,
        "rowsPerPage": "500",
        "a": "orderalllist",
        "TextZx": "",
        "TextZd": "",
        "post_tableBase": "1"
    }
    if extra_form:
        form_data.update(extra_form)  # 追加业务筛选项（如fixCategory[]已结算运费筛选）
    # 定义API URL
    api_url = "https://vip.mabangerp.com/index.php?mod=order.oTc"
    # 发送POST请求
    response = requests.post(api_url, headers=headers, data=form_data)
    return response


# 发送请求获取订单商品数据
def send_item_requests(order_ids):
    config = load_config()
    headers = {
        "cookie": config["cookie"],
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"
    }
    form_data = {"orderItemIq": order_ids, "tableBase": 2, "isAllList": 1}
    # 定义API URL
    api_url = "https://vip.mabangerp.com/index.php?mod=order.showOrderItems"
    # 发送POST请求
    response = requests.post(api_url, headers=headers, data=form_data)
    return response


@shared_task
def get_day_orders_report_task():
    """
    Celery任务版本 - 每日订单统计报告
    """
    try:
        end_date = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        start_date = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
        weekday = (datetime.now() - timedelta(days=1)).strftime(
            "%A")  # 获取周几（英文）
        weekday_cn = {
            'Monday': '星期一',
            'Tuesday': '星期二',
            'Wednesday': '星期三',
            'Thursday': '星期四',
            'Friday': '星期五',
            'Saturday': '星期六',
            'Sunday': '星期日'
        }.get(weekday, '未知')  # 转换为中文
        full_date = f"{end_date} {weekday_cn}"  # 组合日期和周几

        # 转换日期格式
        start_datetime = datetime.strptime(start_date + " 00:00:00",
                                           "%Y-%m-%d %H:%M:%S")
        end_datetime = datetime.strptime(end_date + " 23:59:59",
                                         "%Y-%m-%d %H:%M:%S")

        # 获取订单总量前8的店铺
        top_stores = list(
            Orders.objects.filter(
                paid_time__range=(start_datetime, end_datetime)).values(
                    'store_name').annotate(count=Count('order_id')).order_by(
                        '-count').values_list('store_name', flat=True)[:8])

        if not top_stores:
            return {"status": "error", "message": "订单数据为空"}

        # 使用原始SQL查询
        store_names = "','".join(top_stores)
        query = f"""
        SELECT
            DATE(paid_time) AS date,
            store_name,
            COUNT(id) AS count
        FROM orders
        WHERE
            paid_time BETWEEN '{start_datetime}' AND '{end_datetime}'
            AND store_name IN ('{store_names}')
        GROUP BY date, store_name
        ORDER BY date
        """

        results = execute_query_dict(query)

        # 格式化结果
        formatted_data = {}
        for row in results:
            date_str = row['date'].strftime("%Y-%m-%d")
            if date_str not in formatted_data:
                formatted_data[date_str] = {}
            formatted_data[date_str][row['store_name']] = row['count']

        # 按店铺名整理数据，将多天销量用箭头连接起来
        store_stats_list = []
        for store in top_stores:
            daily_counts = []
            prev_count = None
            for date in sorted(formatted_data.keys()):
                current_count = formatted_data[date].get(store, 0)
                daily_counts.append(str(current_count))
                if prev_count is not None and current_count < prev_count:
                    daily_counts[-1] += " ⬇️"  # 销量下降时添加标记
                prev_count = current_count

            store_stats_list.append({
                "store_name": store,
                "od_qty": " → ".join(daily_counts)
            })

        # 获取end_date当天的总订单数量和总订单金额
        total_query = f"""
        SELECT
            COUNT(order_id) AS total_count,
            SUM(order_price_rmb) AS total_amount
        FROM orders
        WHERE
            DATE(paid_time) = '{end_date}'
        """
        total_result = execute_query_dict(total_query)
        total_stats = {
            "total_count":
            total_result[0]['total_count'] if total_result else 0,
            "total_amount":
            f"{float(total_result[0]['total_amount']):,.2f} 元" if
            total_result and total_result[0]['total_amount'] else "0.00 元"
        }

        # 获取end_date当天销量前10的商品
        top_products_query = f"""
        SELECT
            oi.sku,
            oi.item_name,
            oi.image_url,
            SUM(oi.item_qty) AS total_qty
        FROM orders o
        JOIN items oi ON o.id = oi.order_id
        WHERE
            DATE(o.paid_time) = '{end_date}'
        GROUP BY oi.sku, oi.item_name, oi.image_url
        ORDER BY total_qty DESC
        LIMIT 5
        """
        top_products = execute_query_dict(top_products_query)

        # 格式化商品数据
        formatted_products = []
        for product in top_products:
            formatted_products.append({
                "sku":
                product["sku"],
                "item_name":
                product["item_name"],
                "image_url":
                product["image_url"],
                "total_qty":
                int(product["total_qty"])
            })

        # 获取end_date当天按商品ID统计的订单数据(仅按item_id分组)
        item_stats_query = f"""
        SELECT
            oi.item_id,
            oi.item_url,
            MAX(oi.item_name) AS item_name,  # 取任意一个item_name
            o.store_name,
            COUNT(DISTINCT o.id) AS order_count
        FROM orders o
        JOIN items oi ON o.id = oi.order_id
        WHERE
            DATE(o.paid_time) = '{end_date}'
        GROUP BY oi.item_id  # 仅按item_id分组
        ORDER BY order_count DESC
        LIMIT 5
        """
        item_stats = execute_query_dict(item_stats_query)

        # 格式化商品ID数据
        formatted_items = []
        for item in item_stats:
            item_name = item["item_name"]  # 保留item_name但可能不准确
            # 保留前10个汉字，超过部分用...替代
            short_name = (item_name[:10] +
                          '...') if len(item_name) > 10 else item_name
            formatted_items.append({
                "item_id": item["item_id"],
                "item_url": item["item_url"],
                "item_name": short_name,
                "store_name": item["store_name"],
                "order_count": item["order_count"]
            })

        # 获取end_date当天金额前5的订单
        top_orders_query = f"""
        SELECT
            order_number,
            store_name,
            order_price_f,
            currency
        FROM orders
        WHERE
            DATE(paid_time) = '{end_date}'
        ORDER BY order_price_rmb DESC
        LIMIT 5
        """
        top_orders = execute_query_dict(top_orders_query)

        # 格式化订单数据
        formatted_top_orders = []
        for order in top_orders:
            formatted_top_orders.append({
                "order_number":
                order["order_number"],
                "store_name":
                order["store_name"],
                "order_price_f":
                float(order["order_price_f"]),
                "currency":
                order["currency"]
            })

        # 获取end_date当天按物流商统计的订单数据
        carrier_stats_query = f"""
        SELECT
            carrier_name,
            COUNT(order_id) AS order_count
        FROM orders
        WHERE
            DATE(paid_time) = '{end_date}'
            AND carrier_name IS NOT NULL
        GROUP BY carrier_name
        ORDER BY order_count DESC
        """
        carrier_stats = execute_query_dict(carrier_stats_query)

        # 格式化物流商数据
        formatted_carriers = []
        for carrier in carrier_stats:
            formatted_carriers.append({
                "carrier_name":
                carrier["carrier_name"],
                "order_count":
                carrier["order_count"]
            })

        # 获取end_date当天按国家代码统计的订单数据
        country_stats_query = f"""
        SELECT
            country_code,
            COUNT(order_id) AS order_count,
            SUM(order_price_rmb) AS total_amount
        FROM orders
        WHERE
            DATE(paid_time) = '{end_date}'
            AND country_code IS NOT NULL
        GROUP BY country_code
        ORDER BY order_count DESC
        """
        country_stats = execute_query_dict(country_stats_query)

        # 格式化国家数据
        formatted_countries = []
        for country in country_stats:
            formatted_countries.append({
                "type": country["country_code"],
                "value": country["order_count"]
            })

        res = requests.post(
            headers={
                "Authorization": f"Bearer {settings.MB_REPORT_TOKEN}"
            },
            url=settings.MB_DAY_REPORT_URL,
            json={
                "inputs": {
                    "report_type":
                    "DAY",
                    "store_order_stats":
                    json.dumps(convert_decimals(
                        store_stats_list)),  # 按店铺名整理的每日订单数据
                    "total_count":
                    total_stats["total_count"],  # 当天总订单数量
                    "total_amount":
                    total_stats["total_amount"],  # 当天总订单金额
                    "full_date":
                    full_date,  # 当天日期
                    "formatted_carriers":
                    json.dumps(convert_decimals(
                        formatted_carriers)),  # 当天按物流商统计的订单数据
                    "formatted_products":
                    json.dumps(
                        convert_decimals(formatted_products)),  # 当天销量前5的商品
                    "formatted_items":
                    json.dumps(convert_decimals(
                        formatted_items)),  # 当天按商品item_id统计的订单数据
                    "formatted_top_orders":
                    json.dumps(convert_decimals(
                        formatted_top_orders)),  # 当天金额前5的订单
                    "country_stats":
                    json.dumps(convert_decimals(
                        formatted_countries)),  # 当天按国家代码统计的订单数据
                    "formatted_data":
                    json.dumps(convert_decimals(formatted_data))  # 原始数据
                },
                "response_mode": "blocking",
                "user": "abc-123"
            })

        if res.json()['data'].get("status") == "succeeded":
            return {"status": "success", "message": "订单日报发送成功"}
        else:
            return {"status": "error", "message": "订单日报发送失败"}

    except Exception as e:
        print(f"获取订单数据出错: {str(e)}")
        return {"status": "error", "message": str(e)}


@shared_task
def get_week_orders_report_task():
    """
    Celery任务版本 - 每周订单统计报告
    """
    try:
        # 获取上周一和上周日的日期
        today = datetime.now()
        last_sunday = today - timedelta(days=today.weekday() + 1)
        last_monday = last_sunday - timedelta(days=6)

        # 获取上上周一和上上周日的日期
        prev_week_sunday = last_monday - timedelta(days=1)
        prev_week_monday = prev_week_sunday - timedelta(days=6)

        # 转换日期格式
        start_datetime = last_monday.strftime("%Y-%m-%d") + " 00:00:00"
        end_datetime = last_sunday.strftime("%Y-%m-%d") + " 23:59:59"
        prev_start_datetime = prev_week_monday.strftime(
            "%Y-%m-%d") + " 00:00:00"
        prev_end_datetime = prev_week_sunday.strftime("%Y-%m-%d") + " 23:59:59"

        # 获取上周总订单量前8的店铺
        top_stores = list(
            Orders.objects.filter(
                paid_time__range=(start_datetime, end_datetime)).values(
                    'store_name').annotate(count=Count('order_id')).order_by(
                        '-count').values_list('store_name', flat=True)[:8])

        if not top_stores:
            return {"status": "error", "message": "订单数据为空"}

        # 使用原始SQL查询两周的数据
        store_names = "','".join(top_stores)
        query = f"""
        SELECT
            DATE(paid_time) AS date,
            store_name,
            COUNT(id) AS count
        FROM orders
        WHERE
            (paid_time BETWEEN '{prev_start_datetime}' AND '{prev_end_datetime}'
            OR paid_time BETWEEN '{start_datetime}' AND '{end_datetime}')
            AND store_name IN ('{store_names}')
        GROUP BY date, store_name
        ORDER BY date
        """

        results = execute_query_dict(query)

        # 格式化结果
        formatted_data = {}
        for row in results:
            date_str = row['date'].strftime("%Y-%m-%d")
            if date_str not in formatted_data:
                formatted_data[date_str] = {}
            formatted_data[date_str][row['store_name']] = row['count']

        # 按店铺名整理两周数据
        store_stats_list = []
        for store in top_stores:
            # 获取上上周和上周的总销量
            prev_week_total = sum(
                row['count'] for row in results
                if datetime.strptime(row['date'].strftime(
                    "%Y-%m-%d"), "%Y-%m-%d") >= datetime.strptime(
                        prev_week_monday.strftime("%Y-%m-%d"), "%Y-%m-%d")
                and datetime.strptime(row['date'].strftime(
                    "%Y-%m-%d"), "%Y-%m-%d") <= datetime.strptime(
                        prev_week_sunday.strftime("%Y-%m-%d"), "%Y-%m-%d")
                and row['store_name'] == store)

            last_week_total = sum(
                row['count'] for row in results
                if datetime.strptime(row['date'].strftime(
                    "%Y-%m-%d"), "%Y-%m-%d") >= datetime.strptime(
                        last_monday.strftime("%Y-%m-%d"), "%Y-%m-%d")
                and datetime.strptime(row['date'].strftime(
                    "%Y-%m-%d"), "%Y-%m-%d") <= datetime.strptime(
                        last_sunday.strftime("%Y-%m-%d"), "%Y-%m-%d")
                and row['store_name'] == store)

            # 添加趋势标记
            trend = ""
            if prev_week_total > 0 and last_week_total < prev_week_total:
                trend = " ⬇️"

            store_stats_list.append({
                "store_name":
                store,
                "od_qty":
                f"{prev_week_total} → {last_week_total}{trend}"
            })

        # 获取上周总订单数量和总订单金额
        total_query = f"""
        SELECT
            COUNT(order_id) AS total_count,
            SUM(order_price_rmb) AS total_amount
        FROM orders
        WHERE
            paid_time BETWEEN '{start_datetime}' AND '{end_datetime}'
        """
        total_result = execute_query_dict(total_query)
        total_stats = {
            "total_count":
            total_result[0]['total_count'] if total_result else 0,
            "total_amount":
            f"{float(total_result[0]['total_amount']):,.2f} 元" if
            total_result and total_result[0]['total_amount'] else "0.00 元"
        }

        # 获取上周销量前10的商品
        top_products_query = f"""
        SELECT
            oi.sku,
            oi.item_name,
            oi.image_url,
            SUM(oi.item_qty) AS total_qty
        FROM orders o
        JOIN items oi ON o.id = oi.order_id
        WHERE
            o.paid_time BETWEEN '{start_datetime}' AND '{end_datetime}'
        GROUP BY oi.sku, oi.item_name, oi.image_url
        ORDER BY total_qty DESC
        LIMIT 10
        """
        top_products = execute_query_dict(top_products_query)

        # 格式化商品数据
        formatted_products = []
        for product in top_products:
            formatted_products.append({
                "sku":
                product["sku"],
                "item_name":
                product["item_name"],
                "image_url":
                product["image_url"],
                "total_qty":
                int(product["total_qty"])
            })

        # 获取上周按商品ID统计的订单数据(仅按item_id分组)
        item_stats_query = f"""
        SELECT
            oi.item_id,
            oi.item_url,
            MAX(oi.item_name) AS item_name,
            o.store_name,
            COUNT(DISTINCT o.id) AS order_count
        FROM orders o
        JOIN items oi ON o.id = oi.order_id
        WHERE
            o.paid_time BETWEEN '{start_datetime}' AND '{end_datetime}'
        GROUP BY oi.item_id
        ORDER BY order_count DESC
        LIMIT 10
        """
        item_stats = execute_query_dict(item_stats_query)

        # 格式化商品ID数据
        formatted_items = []
        for item in item_stats:
            item_name = item["item_name"]  # 保留item_name但可能不准确
            # 保留前10个汉字，超过部分用...替代
            short_name = (item_name[:10] +
                          '...') if len(item_name) > 10 else item_name
            formatted_items.append({
                "item_id": item["item_id"],
                "item_url": item["item_url"],
                "item_name": short_name,
                "store_name": item["store_name"],
                "order_count": item["order_count"]
            })

        # 获取上周金额前5的订单
        top_orders_query = f"""
        SELECT
            order_number,
            store_name,
            order_price_f,
            currency
        FROM orders
        WHERE
            paid_time BETWEEN '{start_datetime}' AND '{end_datetime}'
        ORDER BY order_price_rmb DESC
        LIMIT 5
        """
        top_orders = execute_query_dict(top_orders_query)

        # 格式化订单数据
        formatted_top_orders = []
        for order in top_orders:
            formatted_top_orders.append({
                "order_number":
                order["order_number"],
                "store_name":
                order["store_name"],
                "order_price_f":
                float(order["order_price_f"]),
                "currency":
                order["currency"]
            })

        # 获取上周按物流商统计的订单数据
        carrier_stats_query = f"""
        SELECT
            carrier_name,
            COUNT(order_id) AS order_count
        FROM orders
        WHERE
            paid_time BETWEEN '{start_datetime}' AND '{end_datetime}'
            AND carrier_name IS NOT NULL
        GROUP BY carrier_name
        ORDER BY order_count DESC
        """
        carrier_stats = execute_query_dict(carrier_stats_query)

        # 格式化物流商数据
        formatted_carriers = []
        for carrier in carrier_stats:
            formatted_carriers.append({
                "carrier_name":
                carrier["carrier_name"],
                "order_count":
                carrier["order_count"]
            })

        # 先获取上周订单量前8的店铺
        top_stores_query = f"""
        SELECT store_name
        FROM orders
        WHERE paid_time BETWEEN '{start_datetime}' AND '{end_datetime}'
        GROUP BY store_name
        ORDER BY COUNT(order_id) DESC
        LIMIT 6
        """
        top_stores_result = execute_query_dict(top_stores_query)
        top_store_names = [
            store['store_name'] for store in top_stores_result
        ]

        # 获取这些店铺上周每日订单数据
        account_daily_query = f"""
        SELECT
            store_name AS account,
            DAYNAME(paid_time) AS weekday,
            COUNT(order_id) AS order_count
        FROM orders
        WHERE
            paid_time BETWEEN '{start_datetime}' AND '{end_datetime}'
            AND store_name IN ('{"','".join(top_store_names)}')
        GROUP BY store_name, DAYNAME(paid_time)
        ORDER BY store_name, FIELD(weekday, 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')
        """
        account_daily_stats = execute_query_dict(account_daily_query)

        # 格式化账号每日数据
        formatted_account_daily = []
        weekday_cn_map = {
            'Monday': '周一',
            'Tuesday': '周二',
            'Wednesday': '周三',
            'Thursday': '周四',
            'Friday': '周五',
            'Saturday': '周六',
            'Sunday': '周日'
        }
        for stat in account_daily_stats:
            formatted_account_daily.append({
                "account":
                stat["account"],
                "type":
                weekday_cn_map.get(stat["weekday"], stat["weekday"]),
                "value":
                stat["order_count"]
            })

        res = requests.post(
            headers={
                "Authorization": f"Bearer {settings.MB_REPORT_TOKEN}"
            },
            url=settings.MB_DAY_REPORT_URL,
            json={
                "inputs": {
                    "report_type":
                    "WEEK",
                    "store_order_stats":
                    json.dumps(convert_decimals(
                        store_stats_list)),  # 按店铺名整理的每日订单数据
                    "total_count":
                    total_stats["total_count"],  # 当天总订单数量
                    "total_amount":
                    total_stats["total_amount"],  # 当天总订单金额
                    "full_date":
                    f"{last_monday.strftime('%Y-%m-%d')} 至 {last_sunday.strftime('%Y-%m-%d')}",  # 上一周
                    "formatted_carriers":
                    json.dumps(convert_decimals(
                        formatted_carriers)),  # 当天按物流商统计的订单数据
                    "formatted_products":
                    json.dumps(
                        convert_decimals(formatted_products)),  # 当天销量前5的商品
                    "formatted_items":
                    json.dumps(convert_decimals(
                        formatted_items)),  # 当天按商品item_id统计的订单数据
                    "formatted_top_orders":
                    json.dumps(convert_decimals(
                        formatted_top_orders)),  # 当天金额前5的订单
                    "formatted_account_daily":
                    json.dumps(formatted_account_daily),  # 账号每日订单数据
                    "formatted_data":
                    json.dumps(convert_decimals(formatted_data))  # 原始数据
                },
                "response_mode": "blocking",
                "user": "abc-123"
            })

        if res.json()['data'].get("status") == "succeeded":
            return {"status": "success", "message": "订单周报发送成功"}
        else:
            return {"status": "error", "message": "订单周报发送失败"}

    except Exception as e:
        print(f"获取订单数据出错: {str(e)}")
        return {"status": "error", "message": str(e)}


# ======================
# 低利润/亏本订单检查通知（马帮已结算运费订单）
# ======================

# 已结算运费订单 + 排除重发订单的筛选参数：
#   fixCategory[]=10 inside（已结算运费）；fixCategory[]=5 outside（重发订单排除）
# 重发订单必然亏本（补发成本），不计入检查。注意键名必须带[]，值为列表时
# urlencode成重复键 fixCategory%5B%5D=10&fixCategory%5B%5D=5，PHP端解析成数组后
# 按值配对 fixCategoryRange{值}；写成 {'fixCategory': [...]} 会丢方括号导致筛选静默失效
EXTRA_FORM_SETTLED = {
    'fixCategory[]': ['10', '5'],
    'fixCategoryRange10': 'inside',
    'fixCategoryRange5': 'outside',
}


# 飞书多维表格定位（低利润通知表，可由env覆盖；app_token/table_id为表定位符非密钥）
FEISHU_BITABLE_APP_TOKEN = 'T0KJbwfh8aPK4esrXyPcu0Ylnzc'
FEISHU_BITABLE_TABLE_ID = 'tblP9DxeczFnE5qV'

# tenant_access_token 进程内缓存（约2h有效，提前5分钟刷新；绝不打印token值）
_FEISHU_TOKEN_CACHE = {'token': '', 'expire_at': 0.0}

def _feishu_amount(log):
    """订单金额呈现：{order_amount_f} {currency}"""
    if log.order_amount_f is None:
        return ''
    return '{} {}'.format(log.order_amount_f,
                          (log.currency or '').strip()).strip()


def _account_feishu_uid(store_name):
    """店铺账号名→账号负责人的飞书用户id。

    匹配bonus账号表（Accounts）的帐号名称或账号昵称（名称优先），经账号
    负责人（Manager）取登记的飞书用户id；匹配不到或未登记返回''（通知行
    不写负责人列）。
    """
    name = (store_name or '').strip()
    if not name:
        return ''
    for field in ('name', 'nick_name'):
        for acc in Accounts.objects.filter(
                **{field: name}).select_related('manager').order_by('id'):
            uid = (acc.manager.feishu_user_id or '').strip() if acc.manager_id else ''
            if uid:
                return uid
    return ''


def _feishu_uid(log):
    """负责人飞书用户id：日志快照优先，为空时按店铺名实时匹配（补发旧批次也能带上）。"""
    return (log.feishu_user_id or '').strip() or _account_feishu_uid(log.store_name)


def _manager_display_name(store_name):
    """店铺账号名→负责人姓名（Manager.name）。

    匹配bonus账号表（Accounts）的帐号名称或账号昵称（名称优先），取账号
    负责人登记的姓名；匹配不到或未登记姓名返回''。
    """
    name = (store_name or '').strip()
    if not name:
        return ''
    for field in ('name', 'nick_name'):
        for acc in Accounts.objects.filter(
                **{field: name}).select_related('manager').order_by('id'):
            mgr_name = (acc.manager.name or '').strip() if acc.manager_id else ''
            if mgr_name:
                return mgr_name
    return ''


def _notify_person(log):
    """日志→(分组键, 显示名)，供群机器人统计分组。

    店铺匹配到负责人姓名则以姓名作分组键与显示名；否则有飞书uid则
    (uid, uid)独立分组；都没有归('未匹配', '未匹配负责人')。
    """
    name = _manager_display_name(log.store_name)
    if name:
        return name, name
    uid = _feishu_uid(log)
    if uid:
        return uid, uid
    return '未匹配', '未匹配负责人'


def _notify_stats_text(logs):
    """本批次通知日志→群机器人统计文本（负责人→需要跟进订单数）。

    口径：本次写入的订单，一单计1；同负责人多店铺合并计数；行按数量
    降序、同数按名称升序；表头日期取首条通知时间；尾行亏本/低利润按
    loss_type计数。格式（已批准样例）：
    【低利润订单跟进】2026-12-03 批次共 5 单
    张三：3 单
    李四：1 单
    未匹配负责人：1 单
    （亏本 2 单，低利润 3 单）
    """
    if not logs:
        return ''
    groups = {}
    for log in logs:
        key, display = _notify_person(log)
        if key in groups:
            groups[key][1] += 1
        else:
            groups[key] = [display, 1]
    # 未匹配组固定垫底，其余按数量降序、同数按显示名升序（对齐已批准样例）
    rows = sorted(groups.items(),
                  key=lambda kv: (kv[0] == '未匹配', -kv[1][1], kv[1][0]))
    loss = sum(1 for log in logs if log.loss_type == '亏本')
    low = sum(1 for log in logs if log.loss_type == '低利润')
    lines = ['【低利润订单跟进】{} 批次共 {} 单'.format(
        logs[0].notified_time.strftime('%Y-%m-%d'), len(logs))]
    for _, (display, count) in rows:
        lines.append('{}：{} 单'.format(display, count))
    lines.append('（亏本 {} 单，低利润 {} 单）'.format(loss, low))
    return '\n'.join(lines)


def _feishu_link_count(log):
    """链接通知次数：该单ItemID在本单之前已通知过的订单数。

    同单多个ItemID取并集（同一订单只计一次）；'之前'按通知时间先后，
    同一刻（同批次）按日志id先后累计；无ItemID返回''（不写该列）。
    """
    items = {i.strip() for i in (log.item_ids or '').split(',') if i.strip()}
    if not items:
        return ''
    q = Q()
    for i in items:
        q |= Q(item_ids__contains=i)
    count = 0
    for other in MbNotifyLog.objects.filter(q).exclude(id=log.id).values(
            'id', 'notified_time', 'item_ids'):
        if other['notified_time'] > log.notified_time or (
                other['notified_time'] == log.notified_time
                and other['id'] > log.id):
            continue  # 本单之后的通知不算
        if items & {x.strip()
                    for x in (other['item_ids'] or '').split(',') if x.strip()}:
            count += 1
    return count


# 多维表格列名 -> 日志字段（列名须与飞书表头完全一致，含'利润 (元)'括号前空格）
_FEISHU_FIELD_BUILDERS = {
    '订单号': lambda log: log.order_number or '',
    '店铺名称': lambda log: log.store_name or '',
    '付款时间': lambda log: log.paid_time,
    '订单金额': _feishu_amount,
    'ItemID': lambda log: log.item_ids or '',
    '链接通知次数': _feishu_link_count,
    '利润 (元)': lambda log: log.profit_rmb,
    '类型': lambda log: log.loss_type or '',
    '通知时间': lambda log: log.notified_time,
    '负责人': _feishu_uid,
}


def _feishu_env(key):
    """读取飞书配置：env优先，缺时回读.env文件兜底。

    web进程热重载不会重新执行settings的.env加载，运行中新增的配置
    只存在于文件里，直接回读保证各进程行为一致。
    """
    val = os.environ.get(key, '')
    if val:
        return val
    try:
        with open(os.path.join(settings.BASE_DIR, '.env'),
                  'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line.startswith(key + '='):
                    return line.split('=', 1)[1].strip()
    except OSError:
        pass
    return ''


def _feishu_tenant_token():
    """获取飞书 tenant_access_token（缓存复用），凭据从env/.env读取。"""
    cache = _FEISHU_TOKEN_CACHE
    if cache['token'] and datetime.now().timestamp() < cache['expire_at']:
        return cache['token']
    app_id = _feishu_env('FEISHU_APP_ID')
    app_secret = _feishu_env('FEISHU_APP_SECRET')
    if not app_id or not app_secret:
        raise RuntimeError('未配置FEISHU_APP_ID/FEISHU_APP_SECRET')
    resp = requests.post(
        'https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal',
        json={'app_id': app_id, 'app_secret': app_secret},
        timeout=15)
    data = resp.json()
    if data.get('code') != 0:
        raise RuntimeError('获取飞书token失败({}): {}'.format(
            data.get('code'), data.get('msg')))
    cache['token'] = data['tenant_access_token']
    cache['expire_at'] = datetime.now().timestamp() + data.get('expire', 7200) - 300
    return cache['token']


def _feishu_field_types(token, app_token, table_id):
    """拉取多维表格字段定义 {列名: 类型}，校验必需列齐全。

    类型取飞书字段type：1文本 2数字 3单选 5日期等；日期/数字由写入端按类型序列化。
    """
    resp = requests.get(
        'https://open.feishu.cn/open-apis/bitable/v1/apps/{}/tables/{}/fields'.format(
            app_token, table_id),
        headers={'Authorization': 'Bearer ' + token},
        timeout=15)
    data = resp.json()
    if data.get('code') != 0:
        raise RuntimeError('获取多维表格字段失败({}): {}'.format(
            data.get('code'), data.get('msg')))
    items = (data.get('data') or {}).get('items') or []
    types = {it['field_name']: it['type'] for it in items if it.get('field_name')}
    missing = [n for n in _FEISHU_FIELD_BUILDERS if n not in types]
    if missing:
        raise RuntimeError('多维表格缺少字段: {}'.format('、'.join(missing)))
    return types


def _feishu_number(value):
    """转数字（'12.34 USD'类文本取首段），失败返回None跳过该格。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        return float(str(value).split()[0])
    except (IndexError, ValueError):
        return None


def _feishu_uid_type(uid):
    """人员id类型识别：ou_→open_id（飞书默认），on_→union_id，其余→user_id；
    空id（该行无人员值）归open_id组，无类型约束。

    user_id/union_id写入人员字段必须在URL带user_id_type参数，否则转换失败
    (1254066 UserFieldConvFail)。
    """
    if not uid or uid.startswith('ou_'):
        return 'open_id'
    if uid.startswith('on_'):
        return 'union_id'
    return 'user_id'


def _feishu_record(log, field_types):
    """按多维表格实际字段类型序列化一行记录。

    日期(5)→毫秒时间戳int；数字(2)→float；人员(11)→[{'id': 飞书用户id}]；
    文本/单选→str（datetime格式化）；None/空串跳过。
    """
    fields = {}
    for name, build in _FEISHU_FIELD_BUILDERS.items():
        value = build(log)
        if value is None or value == '':
            continue
        ftype = field_types[name]
        if ftype == 5:  # 日期
            if isinstance(value, datetime):
                fields[name] = int(value.timestamp() * 1000)
        elif ftype == 2:  # 数字
            num = _feishu_number(value)
            if num is not None:
                fields[name] = num
        elif ftype == 11:  # 人员
            fields[name] = [{'id': str(value).strip()}]
        elif isinstance(value, datetime):
            fields[name] = value.strftime('%Y-%m-%d %H:%M:%S')
        elif isinstance(value, (int, float)):
            fields[name] = '{:g}'.format(value)
        else:
            fields[name] = value
    return {'fields': fields}


def send_feishu_bot_summary(logs):
    """把本批次通知统计（负责人→需要跟进订单数）推送到飞书群机器人。

    口径：logs为本批次写入的通知日志（一单一行，一单计1）。webhook从
    env/.env读FEISHU_BOT_WEBHOOK；未配置或logs为空跳过发送。
    返回追加到notify_message的说明：跳过返回''，成功返回'机器人已推送
    统计'，失败返回'机器人推送失败: ...'；任何异常不外抛（webhook成败
    不影响多维表格写入与批次sent状态）。绝不把webhook地址写入返回说明
    （含requests异常串，只留异常类型）。
    """
    if not logs:
        return ''
    try:
        # 统计生成/读取也放try内：任何异常都不外抛，避免写入成功后
        # 批次被误标failed导致补发重复写表
        webhook = _feishu_env('FEISHU_BOT_WEBHOOK')
        if not webhook:
            return ''
        text = _notify_stats_text(logs)
        resp = requests.post(
            webhook,
            json={'msg_type': 'text', 'content': {'text': text}},
            timeout=15)
        data = resp.json()
        for key in ('code', 'StatusCode'):
            val = data.get(key)
            if val is not None and val != 0:
                return '机器人推送失败: 飞书返回({}): {}'.format(
                    val, data.get('msg') or data.get('StatusMessage') or '')
        return '机器人已推送统计'
    except requests.exceptions.RequestException as e:
        # 异常串可能带webhook地址，只留异常类型，绝不外泄webhook
        return '机器人推送失败: 请求异常({})'.format(e.__class__.__name__)
    except Exception as e:
        return '机器人推送失败: {}'.format(str(e))


def _feishu_unfollowed_records(token, app_token, table_id):
    """拉取多维表格「跟进情况」未勾选(非True)的行，返回[fields字典, ...]。

    用 records/search 服务端筛选，只取未跟进行+跟进情况/负责人两列，避免全表
    读取随数据量变慢（716行实测全表53s vs 筛选后1-2s）。
    筛选口径：复选框 is false —— 探测实测与「非True」一致（is true 641 +
    is false 75 = 716 全表对账；未勾选行该字段返回缺失/False，本地仍按
    「is not True」兜底复核）。飞书复选框不支持isEmpty/isNot（报InvalidFilter）。
    分页：page_size=500跟page_token翻到底；API返回code!=0抛RuntimeError。
    has_more为真但page_token为空时防御性终止，防止死循环。
    """
    rows = []
    page_token = ''
    while True:
        params = {'page_size': 500}
        if page_token:
            params['page_token'] = page_token
        resp = requests.post(
            'https://open.feishu.cn/open-apis/bitable/v1/apps/{}/tables/{}/records/search'.format(
                app_token, table_id),
            headers={'Authorization': 'Bearer ' + token},
            params=params,
            json={
                'field_names': ['跟进情况', '负责人'],
                'filter': {'conjunction': 'and', 'conditions': [
                    {'field_name': '跟进情况', 'operator': 'is', 'value': ['false']}]},
            },
            timeout=120)  # 筛选后单页很快，保留余量防偶发慢请求
        data = resp.json()
        if data.get('code') != 0:
            raise RuntimeError('读取多维表格数据失败({}): {}'.format(
                data.get('code'), data.get('msg')))
        d = data.get('data') or {}
        for it in (d.get('items') or []):
            rows.append(it.get('fields') or {})
        if not d.get('has_more') or not d.get('page_token'):
            break
        page_token = d.get('page_token')
    return rows


def _unfollowed_stats_text(rows):
    """数据行→未跟进提醒文本（负责人→未跟进订单数）。

    未跟进=「跟进情况」非True（None/False/缺字段/怪值都算未跟进）。
    负责人取「负责人」人员列第一个name非空的显示名，否则归未匹配组。
    排序同_notify_stats_text：数量降序、同数按名称升序、未匹配组垫底。
    无未跟进行返回''。
    """
    groups = {}
    total = 0
    for row in rows:
        if row.get('跟进情况') is True:
            continue
        total += 1
        display = ''
        for person in (row.get('负责人') or []):
            name = ''
            if isinstance(person, dict):
                name = (person.get('name') or '').strip()
            if name:
                display = name
                break
        if display:
            key = display
        else:
            key, display = '未匹配', '未匹配负责人'
        if key in groups:
            groups[key][1] += 1
        else:
            groups[key] = [display, 1]
    if not total:
        return ''
    rows_sorted = sorted(
        groups.items(), key=lambda kv: (kv[0] == '未匹配', -kv[1][1], kv[1][0]))
    lines = ['【未跟进订单提醒】{} 共 {} 单未跟进'.format(
        datetime.now().strftime('%Y-%m-%d'), total)]
    for _, (display, count) in rows_sorted:
        lines.append('{}：{} 单'.format(display, count))
    lines.append('（处理后请到飞书表格勾选「跟进情况」）')
    return '\n'.join(lines)


@shared_task
def send_unfollowed_orders_reminder():
    """未跟进订单群提醒：读飞书表格「跟进情况」未勾选行，按负责人统计推群机器人。

    口径：未跟进=「跟进情况」非True；无未跟进行不发；webhook从env/.env读
    FEISHU_BOT_WEBHOOK，未配置跳过（不读表不推送）。整段读表/统计/推送包在
    try内，任何异常不外抛转status='error'返回。返回dict仅含str/int：
    {'status': 'sent'/'skipped'/'error', 'unfollowed_count': N, 'message': '...'}。
    绝不把webhook地址写入message（含requests异常串，只留异常类型）。
    错误按stage标注失败阶段（获取飞书token/读取多维表格数据/机器人推送），
    读表失败不得标成机器人推送失败。
    """
    stage = '获取飞书token'
    try:
        webhook = _feishu_env('FEISHU_BOT_WEBHOOK')
        if not webhook:
            return {'status': 'skipped', 'unfollowed_count': 0,
                    'message': '未配置FEISHU_BOT_WEBHOOK，跳过推送'}
        token = _feishu_tenant_token()
        app_token = _feishu_env('FEISHU_BITABLE_APP_TOKEN') or FEISHU_BITABLE_APP_TOKEN
        table_id = _feishu_env('FEISHU_BITABLE_TABLE_ID') or FEISHU_BITABLE_TABLE_ID
        stage = '读取多维表格数据'
        rows = _feishu_unfollowed_records(token, app_token, table_id)
        unfollowed_count = 0
        for row in rows:
            if row.get('跟进情况') is not True:
                unfollowed_count += 1
        text = _unfollowed_stats_text(rows)
        if not unfollowed_count:
            return {'status': 'skipped', 'unfollowed_count': 0,
                    'message': '无未跟进订单'}
        stage = '机器人推送'
        resp = requests.post(
            webhook,
            json={'msg_type': 'text', 'content': {'text': text}},
            timeout=15)
        data = resp.json()
        for key in ('code', 'StatusCode'):
            val = data.get(key)
            if val is not None and val != 0:
                return {'status': 'error', 'unfollowed_count': 0,
                        'message': '机器人推送失败: 飞书返回({}): {}'.format(
                            val, data.get('msg') or data.get('StatusMessage') or '')}
        return {'status': 'sent', 'unfollowed_count': unfollowed_count,
                'message': '已推送未跟进提醒'}
    except requests.exceptions.RequestException as e:
        # 异常串可能带webhook地址，只留异常类型，绝不外泄webhook
        return {'status': 'error', 'unfollowed_count': 0,
                'message': '{}失败: 请求异常({})'.format(stage, e.__class__.__name__)}
    except Exception as e:
        if stage == '机器人推送':
            msg = '机器人推送失败: {}'.format(str(e))
        else:
            # 读表链路helper错误自述原因（获取飞书token失败/读取多维表格数据失败…），原样透传
            msg = str(e) or '{}失败: 未知错误'.format(stage)
        return {'status': 'error', 'unfollowed_count': 0, 'message': msg}


def send_feishu_low_profit_notify(batch):
    """把本批次通知明细逐行写入飞书多维表格（records/batch_create，每批≤500行）。

    列映射：订单号/店铺名称/付款时间/订单金额({order_amount_f} {currency})/ItemID/
    链接通知次数（同ItemID在本单之前已通知过的订单数）/利润 (元)/类型/通知时间/
    负责人（人员字段写[{'id': 飞书用户id}]，匹配不到不写），按各列实际字段类型
    自动序列化。人员id按类型分组写入，user_id类自动带user_id_type=user_id查询参数
    （open_id为飞书默认）。
    成功置 batch.notify_status='sent'，失败置 'failed' 并记录 notify_message 供补发；
    无新通知明细时跳过发送（notify_status 保持 'logged'）。
    """
    logs = list(batch.logs.order_by('paid_time', 'id'))
    if not logs:
        return
    try:
        app_token = _feishu_env('FEISHU_BITABLE_APP_TOKEN') or FEISHU_BITABLE_APP_TOKEN
        table_id = _feishu_env('FEISHU_BITABLE_TABLE_ID') or FEISHU_BITABLE_TABLE_ID
        token = _feishu_tenant_token()
        field_types = _feishu_field_types(token, app_token, table_id)
        records = [_feishu_record(log, field_types) for log in logs]
        records = [r for r in records if r['fields']]
        # 人员id按类型分组写入：user_id/union_id必须带user_id_type查询参数，
        # 否则人员字段转换失败(1254066 UserFieldConvFail)；混排时分组各写一次
        groups = {'open_id': [], 'union_id': [], 'user_id': []}
        for r in records:
            person = r['fields'].get('负责人')
            uid = (person[0].get('id', '')
                   if isinstance(person, list) and person else '')
            groups[_feishu_uid_type(uid)].append(r)
        for uid_type in ('open_id', 'union_id', 'user_id'):
            group = groups[uid_type]
            for i in range(0, len(group), 500):
                resp = requests.post(
                    'https://open.feishu.cn/open-apis/bitable/v1/apps/{}/tables/{}/records/batch_create?user_id_type={}'.format(
                        app_token, table_id, uid_type),
                    headers={'Authorization': 'Bearer ' + token,
                             'Content-Type': 'application/json'},
                    json={'records': group[i:i + 500]},
                    timeout=30)
                data = resp.json()
                if data.get('code') != 0:
                    raise RuntimeError('飞书写入记录失败({}): {}'.format(
                        data.get('code'), data.get('msg')))
        # 写入成功后推送群机器人统计（失败只追加说明，不影响sent状态）
        note = send_feishu_bot_summary(logs)
        batch.notify_status = 'sent'
        batch.notify_message = ('飞书写入{}条记录'.format(len(records))
                                + ('；' + note if note else ''))[:500]
    except Exception as e:
        batch.notify_status = 'failed'
        batch.notify_message = str(e)[:500]
    batch.save(update_fields=['notify_status', 'notify_message'])


@shared_task
def sync_low_profit_orders(start_time=None, end_time=None):
    """抓取马帮已结算运费订单并检查利润，亏本/低利润记录通知日志。

    start_time/end_time: 可选覆盖抓取窗口（'YYYY-MM-DD HH:MM:SS'），供手动测试；
    不传则按配置 fetch_days 计算：fetch_days天前00:00:00 ~ 今天23:59:59。

    统计口径：loss_count/low_profit_count 为命中数（窗口内全部亏本/低利润订单，
    含已通知过的）；notified_count 为本次新通知数（写入日志的订单，已通知过的去重跳过）。
    重发订单（is_resent）不计不通知（必然亏本，抓取端 fixCategory[]=5 已排除）。
    """
    config = MbNotifyConfig.get_solo()
    if not start_time or not end_time:
        today = datetime.now()
        start_dt = (today - timedelta(days=config.fetch_days)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        end_dt = today.replace(hour=23, minute=59, second=59, microsecond=0)
        start_time = start_dt.strftime('%Y-%m-%d %H:%M:%S')
        end_time = end_dt.strftime('%Y-%m-%d %H:%M:%S')

    batch_id = 'MBN-{}-{}'.format(datetime.now().strftime('%Y%m%d%H%M%S'),
                                  uuid.uuid4().hex[:6])
    result = get_mb_orders(start_time, end_time, extra_form=EXTRA_FORM_SETTLED)

    # 每批次留痕（0命中/抓取失败也记录）
    batch = MbNotifyBatch.objects.create(
        batch_id=batch_id,
        fetch_days=config.fetch_days,
        profit_threshold=config.profit_threshold,
        start_time=robust_time_parse(start_time),
        end_time=robust_time_parse(end_time),
        fetch_status=result.get('status', 'error'),
        fetch_message=(result.get('message') or '')[:500],
        total_fetched=len(result.get('order_ids') or []))
    if result.get('status') != 'success':
        return {'status': 'error', 'batch_id': batch_id,
                'message': result.get('message')}

    threshold = config.profit_threshold
    now = datetime.now()
    loss_count = 0  # 命中亏本数（含已通知过的，命中口径）
    low_count = 0  # 命中低利润数（含已通知过的，命中口径）
    notified_count = 0  # 本次新通知数
    db_ids = result.get('order_ids') or []
    # 分批锁定候选行、同事务标记+写日志，防止并发重复通知（IN过长分批1000）
    for i in range(0, len(db_ids), 1000):
        chunk = db_ids[i:i + 1000]
        with transaction.atomic():
            hits = list(Orders.objects.select_for_update().filter(
                id__in=chunk,
                profit_rmb__lt=threshold).exclude(
                    is_resent=True).values(  # 双保险：重发订单不计不通知（防抓取端筛选静默失效）
                    'id', 'order_number', 'store_name', 'paid_time',
                    'order_price_f', 'currency', 'profit_rmb', 'is_notified'))
            for r in hits:
                if (r['profit_rmb'] or 0) < 0:
                    loss_count += 1
                else:
                    low_count += 1
            rows = [r for r in hits if not r['is_notified']]  # 去重：已通知过的跳过
            if not rows:
                continue
            Orders.objects.filter(id__in=[r['id'] for r in rows]).update(
                is_notified=True, notified_time=now)
            # 收集命中订单的ItemID（多个去重后逗号分隔）
            item_map = {}
            for oid, iid in OrderItems.objects.filter(
                    order_id__in=[r['id'] for r in rows]).values_list(
                        'order_id', 'item_id').order_by('id'):
                if not iid:
                    continue
                bucket = item_map.setdefault(oid, [])
                if iid not in bucket:
                    bucket.append(iid)
            for r in rows:
                notified_count += 1
                MbNotifyLog.objects.create(
                    batch=batch,
                    order_id=r['id'],
                    order_number=r['order_number'] or '',
                    store_name=r['store_name'],
                    feishu_user_id=_account_feishu_uid(r['store_name']) or None,
                    paid_time=r['paid_time'],
                    order_amount_f=r['order_price_f'],
                    currency=r['currency'],
                    item_ids=','.join(item_map.get(r['id'], [])) or None,
                    profit_rmb=r['profit_rmb'],
                    loss_type='亏本' if (r['profit_rmb'] or 0) < 0 else '低利润',
                    notified_time=now)

    batch.loss_count = loss_count
    batch.low_profit_count = low_count
    batch.notified_count = notified_count
    batch.save()

    send_feishu_low_profit_notify(batch)  # 写入飞书多维表格，成败记入 notify_status/notify_message

    return {
        'status': 'success',
        'batch_id': batch_id,
        'start_time': start_time,
        'end_time': end_time,
        'total_fetched': batch.total_fetched,
        'notified_count': batch.notified_count,
        'loss_count': loss_count,
        'low_profit_count': low_count,
        'message': '抓取 {} 单，命中 {} 单（亏本 {}，低利润 {}），本次新通知 {} 单'.format(
            batch.total_fetched, loss_count + low_count, loss_count, low_count,
            notified_count),
    }
