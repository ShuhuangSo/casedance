"""
物流分区/价格导入接口路由（保持mbapi项目原路径不变）
"""
from django.urls import path

from mbapi import views

urlpatterns = [
    # 导入物流分区代码
    path('import_area_code/',
         views.ImportAreaCodeView.as_view(),
         name='logistic_import_area_code'),
    # 导入物流价格数据
    path('import_post_price/',
         views.ImportPostPriceView.as_view(),
         name='logistic_import_post_price'),
]
