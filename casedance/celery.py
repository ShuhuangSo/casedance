from __future__ import absolute_import, unicode_literals
import os
import warnings
from celery import Celery
from celery.schedules import crontab
from datetime import timedelta
from django.conf import settings

# 指定Django默认配置文件模块
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'casedance.settings')

# 这里指定从django的settings.py里读取celery配置
app = Celery('casedance')
app.config_from_object('django.conf:settings', namespace='CELERY')
# 下面的设置就是关于调度器beat的设置,
# 具体参考https://docs.celeryproject.org/en/latest/userguide/periodic-tasks.html
app.conf.beat_schedule = {
    'every-one-hour': {  # 取个名字
        'task': 'purchase.tasks.calc_sold_qty',  # 销量计算
        # 'schedule': crontab(), 调用crontab进行具体时间的定义
        'schedule': timedelta(hours=1),
    },
    'every-12-hour': {
        'task': 'purchase.tasks.calc_refill',  # 补货推荐计算
        'schedule': timedelta(hours=12),
    },
    'every-3-days': {
        'task': 'product.tasks.check_new_models',  # 获取最近更新的手机型号
        'schedule': timedelta(days=3),
    },
    'update_spec': {
        'task': 'product.tasks.update_spec',  # 获取手机型号参数
        'schedule': timedelta(days=5),
    },
    'calc_total_sales': {
        'task': 'report.tasks.calc_total_sale',  # 总销量计算
        'schedule': crontab(hour='0', minute='1'),  # 每天0点1分开始计算
    },
    'calc_customer_sales': {
        'task': 'report.tasks.calc_customer_report',  # 计算所有客户60天的销量数据
        'schedule': crontab(hour='0', minute='10'),  # 每天0点10分开始计算
    },
    'calc_product_sales': {
        'task': 'report.tasks.calc_product_sale',  # 计算sku产品60天每天销量
        'schedule': crontab(hour='0', minute='30'),  # 每天0点30分开始计算
    },
    'create_month': {
        'task': 'bonus.tasks.create_month',  # 生成当月月份
        'schedule': crontab(minute=0, hour=1, day_of_month=1),  # 每月1号执行
    },
    'delete_logs': {
        'task': 'product.tasks.delete_logs',  # 删除1个月前任务执行日志
        'schedule': crontab(minute=0, hour=2, day_of_month=1),  # 每月1号执行
    },
    'every-30-minues': {
        'task': 'mercado.tasks.sd_auto_sync',  # 每30分钟处理物流问题
        'schedule': timedelta(minutes=30),  # 每30分钟一次
    },
    'recover-stuck-tasks': {
        'task': 'productbase.tasks.recover_stuck_fetch_tasks',  # 恢复卡住的抓取任务
        'schedule': timedelta(minutes=1),  # 每1分钟一次
    },
    'retry-stuck-image-migrations': {
        'task': 'productbase.tasks.retry_stuck_image_migrations',  # 重试图片迁移
        'schedule': timedelta(minutes=30),  # 每30分钟一次
    },
    'mb-get-oneweek-orders-daily': {
        'task': 'mbapi.tasks.get_oneweek_orders',  # 获取马帮最近7天订单
        'schedule': crontab(minute='30', hour='0'),  # 每天0点30分执行
    },
    'mb-send-day-report-daily': {
        'task': 'mbapi.tasks.get_day_orders_report_task',  # 马帮订单日报发送飞书
        'schedule': crontab(minute='0', hour='9'),  # 每天9点执行
    },
    'mb-send-week-report-weekly': {
        'task': 'mbapi.tasks.get_week_orders_report_task',  # 马帮订单周报发送飞书
        'schedule': crontab(minute='0', hour='10', day_of_week=2),  # 每周二10点执行
    },
    'mb-low-profit-notify-daily': {
        'task': 'mbapi.tasks.sync_low_profit_orders',  # 马帮已结算订单低利润/亏本检查通知
        'schedule': crontab(minute='0', hour='11'),  # 每天11点执行
    },
    'mb-unfollowed-reminder-daily': {
        'task': 'mbapi.tasks.send_unfollowed_orders_reminder',  # 飞书表格未跟进订单群提醒
        'schedule': crontab(minute='0', hour='17'),  # 每天17点执行
    },
}
# 自动从所有已注册的django app中加载任务
app.autodiscover_tasks(lambda: settings.INSTALLED_APPS)
