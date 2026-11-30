from django.db import models


# 马帮订单表（从mbapi项目迁移，表名保持 orders 以兼容 /mb/sql-query/ 与报表SQL）
class Orders(models.Model):
    id = models.AutoField(primary_key=True)
    # 基础信息
    order_number = models.CharField(max_length=30, null=True, blank=True, verbose_name='订单编号')
    is_refund = models.BooleanField(default=False, null=True, verbose_name='是否已退款')
    is_change_confirm = models.BooleanField(default=False, verbose_name='变更是否确认')
    order_id = models.CharField(max_length=30, null=True, blank=True, verbose_name='订单ID')
    platform_number = models.CharField(max_length=30, null=True, blank=True, verbose_name='交易编号')
    platform_status = models.CharField(max_length=20, null=True, blank=True, verbose_name='平台订单状态')
    order_note = models.CharField(max_length=600, null=True, blank=True, verbose_name='订单备注')
    # 时间信息
    paid_time = models.DateTimeField(null=True, blank=True, verbose_name='付款时间')
    order_sent_time = models.DateTimeField(null=True, blank=True, verbose_name='发货时间')
    create_time = models.DateTimeField(null=True, blank=True, verbose_name='创建时间')
    # 物流信息
    carrier_company = models.CharField(max_length=50, null=True, blank=True, verbose_name='物流公司')
    carrier_name = models.CharField(max_length=50, null=True, blank=True, verbose_name='物流渠道')
    selected_carrier = models.CharField(max_length=100, null=True, blank=True, verbose_name='买家自选物流方式')
    tracking_number = models.CharField(max_length=50, null=True, blank=True, verbose_name='货运单号')
    country_code = models.CharField(max_length=10, null=True, blank=True, verbose_name='国家二字码')
    # 店铺信息
    store_name = models.CharField(max_length=50, null=True, blank=True, verbose_name='店铺名')
    platform = models.CharField(max_length=30, null=True, blank=True, verbose_name='平台')
    # 商品信息
    order_weight = models.FloatField(null=True, blank=True, verbose_name='订单重量')
    sku_total_qty = models.IntegerField(null=True, blank=True, verbose_name='SKU总数量')
    # 订单状态
    order_status = models.CharField(max_length=30, null=True, blank=True, verbose_name='订单状态')
    is_resent = models.BooleanField(default=False, null=True, verbose_name='是否重发订单')
    resent_reason = models.CharField(max_length=100, null=True, blank=True, verbose_name='重发原因')
    resent_sn = models.CharField(max_length=30, null=True, blank=True, verbose_name='重发来源订单编号')
    # 收件人信息
    buyer_id = models.CharField(max_length=100, null=True, blank=True, verbose_name='客户账号')
    buyer_name = models.CharField(max_length=100, null=True, blank=True, verbose_name='客户姓名')
    phone = models.CharField(max_length=20, null=True, blank=True, verbose_name='电话1')
    country = models.CharField(max_length=50, null=True, blank=True, verbose_name='国家')
    state = models.CharField(max_length=50, null=True, blank=True, verbose_name='省/州')
    city = models.CharField(max_length=80, null=True, blank=True, verbose_name='城市')
    post_code = models.CharField(max_length=20, null=True, blank=True, verbose_name='邮政编码')
    address = models.CharField(max_length=200, null=True, blank=True, verbose_name='邮寄地址')
    email = models.CharField(max_length=50, null=True, blank=True, verbose_name='联系邮箱')
    # 金额信息
    postage_in_f = models.FloatField(null=True, blank=True, verbose_name='原始运费金额')
    postage_in_rmb = models.FloatField(null=True, blank=True, verbose_name='运费收入')
    postage_out_rmb = models.FloatField(null=True, blank=True, verbose_name='支出运费')
    platform_fee_f = models.FloatField(null=True, blank=True, verbose_name='平台交易费')
    order_price_f = models.FloatField(null=True, blank=True, verbose_name='订单原始总金额')
    order_price_rmb = models.FloatField(null=True, blank=True, verbose_name='订单总金额')
    product_cost = models.FloatField(null=True, blank=True, verbose_name='商品总成本')
    currency = models.CharField(max_length=10, null=True, blank=True, verbose_name='币种')
    platform_fee_rmb = models.FloatField(null=True, blank=True, verbose_name='平台交易费(人民币)')
    profit_rmb = models.FloatField(null=True, blank=True, verbose_name='订单利润')
    profit_f = models.FloatField(null=True, blank=True, verbose_name='订单利润(原始货币)')
    margin = models.FloatField(null=True, blank=True, verbose_name='订单利润率')
    ad_fee_f = models.FloatField(null=True, blank=True, verbose_name='广告费(原始货币)')
    ad_fee_rmb = models.FloatField(null=True, blank=True, verbose_name='广告费(人民币)')
    ex_rate = models.FloatField(null=True, blank=True, verbose_name='汇率（原始货币）')
    transaction_id = models.CharField(max_length=30, null=True, blank=True, verbose_name='TransactionId')
    platform_note = models.CharField(max_length=600, null=True, blank=True, verbose_name='平台备注')
    # 低利润通知信息
    is_notified = models.BooleanField(default=False, null=True, verbose_name='是否已通知低利润')
    notified_time = models.DateTimeField(null=True, blank=True, verbose_name='低利润通知时间')

    class Meta:
        db_table = 'orders'
        verbose_name = '订单表'
        verbose_name_plural = verbose_name

    def __str__(self):
        return self.order_number or ''


# 马帮订单商品表（表名保持 items）
class OrderItems(models.Model):
    id = models.AutoField(primary_key=True)
    order = models.ForeignKey(Orders, related_name='order_items', on_delete=models.CASCADE, verbose_name='订单')
    platform_property = models.CharField(max_length=150, null=True, blank=True, verbose_name='平台SKU多属性')
    item_id = models.CharField(max_length=50, null=True, blank=True, verbose_name='商品编号(ItemId)')
    item_url = models.CharField(max_length=200, null=True, blank=True, verbose_name='平台链接')
    sku = models.CharField(max_length=30, null=True, blank=True, verbose_name='SKU')
    item_name = models.CharField(max_length=200, null=True, blank=True, verbose_name='订单商品名称')
    item_qty = models.IntegerField(null=True, blank=True, verbose_name='商品数量')
    image_url = models.CharField(max_length=200, null=True, blank=True, verbose_name='SKU图片链接')
    item_cost = models.FloatField(null=True, blank=True, verbose_name='商品成本')

    class Meta:
        db_table = 'items'
        verbose_name = '订单商品表'
        verbose_name_plural = verbose_name

    def __str__(self):
        return self.sku or ''


# 低利润通知配置（单例行，前端可查改）
class MbNotifyConfig(models.Model):
    id = models.AutoField(primary_key=True)
    fetch_days = models.IntegerField(default=30, verbose_name='抓取天数')
    profit_threshold = models.FloatField(default=5.0, verbose_name='低利润阈值(元)')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='更新时间')

    class Meta:
        db_table = 'mb_notify_config'
        verbose_name = '低利润通知配置'
        verbose_name_plural = verbose_name

    @classmethod
    def get_solo(cls):
        """单例配置（固定 pk=1），不存在时按默认值创建"""
        return cls.objects.get_or_create(pk=1)[0]

    def __str__(self):
        return 'fetch_days=%s,profit_threshold=%s' % (self.fetch_days,
                                                      self.profit_threshold)


# 低利润通知批次（每次执行一行，0命中/抓取失败也留痕）
class MbNotifyBatch(models.Model):
    id = models.AutoField(primary_key=True)
    batch_id = models.CharField(max_length=40, unique=True, db_index=True, verbose_name='批次号')
    fetch_days = models.IntegerField(default=0, verbose_name='抓取天数')
    profit_threshold = models.FloatField(default=0, verbose_name='低利润阈值(元)')
    start_time = models.DateTimeField(null=True, blank=True, verbose_name='抓取开始时间')
    end_time = models.DateTimeField(null=True, blank=True, verbose_name='抓取结束时间')
    fetch_status = models.CharField(max_length=10, verbose_name='抓取状态(success/error)')
    fetch_message = models.CharField(max_length=500, null=True, blank=True, verbose_name='抓取结果消息')
    total_fetched = models.IntegerField(default=0, verbose_name='抓取订单数')
    notified_count = models.IntegerField(default=0, verbose_name='本次新通知数')
    loss_count = models.IntegerField(default=0, verbose_name='亏本订单数(命中,含已通知)')
    low_profit_count = models.IntegerField(default=0, verbose_name='低利润订单数(命中,含已通知)')
    # logged(无新通知)/sent(飞书已写入)/failed(飞书发送失败,供补发)
    notify_status = models.CharField(max_length=10, default='logged', verbose_name='通知状态')
    notify_message = models.CharField(max_length=500, null=True, blank=True, verbose_name='通知结果消息')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='批次时间')

    class Meta:
        db_table = 'mb_notify_batch'
        verbose_name = '低利润通知批次'
        verbose_name_plural = verbose_name
        ordering = ['-id']

    def __str__(self):
        return self.batch_id


# 低利润通知明细（逐单一行，快照式不可变）
class MbNotifyLog(models.Model):
    id = models.AutoField(primary_key=True)
    batch = models.ForeignKey(MbNotifyBatch,
                              related_name='logs',
                              on_delete=models.CASCADE,
                              verbose_name='批次')
    order = models.ForeignKey(Orders,
                              null=True,
                              blank=True,
                              on_delete=models.SET_NULL,
                              verbose_name='订单')
    order_number = models.CharField(max_length=30, verbose_name='订单号')
    store_name = models.CharField(max_length=50, null=True, blank=True, verbose_name='店铺账号名')
    feishu_user_id = models.CharField(max_length=64,
                                      null=True,
                                      blank=True,
                                      verbose_name='负责人飞书用户id')
    paid_time = models.DateTimeField(null=True, blank=True, verbose_name='订单时间')
    order_amount_f = models.FloatField(null=True, blank=True, verbose_name='订单金额(原始货币)')
    currency = models.CharField(max_length=10, null=True, blank=True, verbose_name='币种')
    item_ids = models.CharField(max_length=500,
                                null=True,
                                blank=True,
                                verbose_name='ItemID列表(多个逗号分隔)')
    profit_rmb = models.FloatField(null=True, blank=True, verbose_name='利润(人民币)')
    loss_type = models.CharField(max_length=10, verbose_name='类型(亏本/低利润)')
    notified_time = models.DateTimeField(verbose_name='通知时间')

    class Meta:
        db_table = 'mb_notify_log'
        verbose_name = '低利润通知明细'
        verbose_name_plural = verbose_name
        ordering = ['-id']

    def __str__(self):
        return self.order_number or ''
