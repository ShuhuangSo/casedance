"""
马帮ERP接口路由（保持mbapi项目原路径不变）
"""
from django.urls import path

from mbapi import views

urlpatterns = [
    # 获取订单数据100条
    path('orders/', views.AllOrdersView.as_view(), name='mb_orders'),
    # 执行安全SQL查询
    path('sql-query/', views.SqlQueryView.as_view(), name='mb_sql_query'),
    # 单个Celery任务结果查询（原路径无尾斜杠）
    path('result/<str:task_id>',
         views.TaskResultView.as_view(),
         name='mb_task_result'),
    # 同步mb订单数据
    path('sync_orders/', views.SyncOrdersView.as_view(), name='mb_sync_orders'),
    # 获取所有Celery任务状态
    path('celery/tasks/', views.CeleryTasksView.as_view(), name='mb_celery_tasks'),
    # 发送每日订单报告
    path('day_orders_report/',
         views.DayOrdersReportView.as_view(),
         name='mb_day_orders_report'),
    # 发送每周订单报告
    path('week_orders_report/',
         views.WeekOrdersReportView.as_view(),
         name='mb_week_orders_report'),
    # 获取已保存的mb token
    path('mb_token/', views.MbTokenView.as_view(), name='mb_mb_token'),
    # 更新mbtoken
    path('update_cookie/', views.UpdateCookieView.as_view(), name='mb_update_cookie'),
    # 获取mb订单额外信息(客服信息)
    path('get_order_info/',
         views.GetOrderInfoView.as_view(),
         name='mb_get_order_info'),
    # 获取mb订单列表额外信息(订单列表页)
    path('get_order_list_info/',
         views.GetOrderListView.as_view(),
         name='mb_get_order_list_info'),
    # 物流跟踪查询（UBI/SSD/中通国际渠道）
    path('get_tracking_info/',
         views.GetTrackingInfoView.as_view(),
         name='mb_get_tracking_info'),
    # 物流全部跟踪过程（UBI/SSD/中通国际渠道）
    path('get_tracking_detail/',
         views.GetTrackingDetailView.as_view(),
         name='mb_get_tracking_detail'),
    # 低利润通知设置查询/更新（抓取天数/低利润阈值）
    path('notify_settings/',
         views.NotifySettingsView.as_view(),
         name='mb_notify_settings'),
    # 低利润通知日志查询（?batch_id= 查批次明细）
    path('notify_logs/', views.NotifyLogsView.as_view(), name='mb_notify_logs'),
    # 手动触发低利润检查通知（测试用）
    path('sync_low_profit_orders/',
         views.SyncLowProfitOrdersView.as_view(),
         name='mb_sync_low_profit_orders'),
    # 重发飞书通知（批次发送失败后补发）
    path('notify_resend/',
         views.NotifyResendView.as_view(),
         name='mb_notify_resend'),
    # 手动触发未跟进订单群提醒（测试用）
    path('unfollowed_reminder/',
         views.UnfollowedReminderView.as_view(),
         name='mb_unfollowed_reminder'),
]
