"""
一次性补数命令：把马帮项目的物流分区/价格Excel补入mercado的
ShippingAreaCode / ShippingPrice 表（mbapi迁移后订单价格计算依赖这两张表）。

只增不删不改：已存在的记录（含mercado侧手工修改）保持原样，仅插入缺失行。
分区自然键: country + carrier_code + postcode
价格自然键: country + carrier_code + area(NULL) + min_weight + max_weight

用法:
    python manage.py import_mb_logistics --dry-run   # 只看将新增的行数
    python manage.py import_mb_logistics             # 实际补数
"""
from datetime import datetime
from pathlib import Path

import openpyxl
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from mercado.models import ShippingAreaCode, ShippingPrice


def _norm(v):
    """统一Excel/DB值用于自然键比较（空串与NULL都视为None）"""
    if v is None:
        return None
    s = str(v).strip()
    return s if s != '' else None


class Command(BaseCommand):
    help = '导入马帮物流分区/价格Excel到mercado表（只增不删不改）'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run',
                            action='store_true',
                            help='只统计将新增的行数，不写库')
        parser.add_argument('--excel-dir',
                            default=str(Path(settings.MEDIA_ROOT) / 'load'),
                            help='Excel文件目录，默认 media/load')

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        excel_dir = Path(options['excel_dir'])
        if dry_run:
            self.stdout.write(self.style.WARNING('dry-run模式：不写库'))

        self.import_area_code(excel_dir / 'area_code.xlsx', dry_run)
        self.import_post_price(excel_dir / 'post_price.xlsx', dry_run)

    def _read_sheet(self, excel_path, required_columns):
        if not excel_path.exists():
            raise CommandError(f'Excel文件不存在: {excel_path}')
        workbook = openpyxl.load_workbook(excel_path, read_only=True)
        sheet = workbook.active
        rows = sheet.iter_rows(min_row=1, values_only=True)
        headers = list(next(rows))
        missing = [c for c in required_columns if c not in headers]
        if missing:
            raise CommandError(f'Excel缺少必要列: {", ".join(missing)}')
        data_rows = []
        for row in rows:
            if all(v is None for v in row):
                continue
            data_rows.append(row)
        workbook.close()
        return headers, data_rows

    def import_area_code(self, excel_path, dry_run):
        required_columns = [
            'country_code', 'name', 'ship_code', 'post_code', 'area', 'service'
        ]
        headers, data_rows = self._read_sheet(excel_path, required_columns)
        idx = {c: headers.index(c) for c in required_columns}

        # 已存在的自然键
        existing = set()
        for c, code, pc in ShippingAreaCode.objects.values_list(
                'country', 'carrier_code', 'postcode'):
            existing.add((_norm(c), _norm(code), _norm(pc)))

        to_create = []
        seen = set()
        for row in data_rows:
            key = (_norm(row[idx['country_code']]),
                   _norm(row[idx['ship_code']]), _norm(row[idx['post_code']]))
            if key in existing or key in seen:
                continue
            seen.add(key)
            to_create.append(
                ShippingAreaCode(
                    country=row[idx['country_code']],
                    carrier_name=row[idx['name']],
                    carrier_code=row[idx['ship_code']],
                    postcode=row[idx['post_code']],
                    area=row[idx['area']],  # 空值存真NULL
                    is_avaiable=False
                    if str(row[idx['service']]).lower() == "out of network"
                    else True,
                    update_time=datetime.now()))

        before = ShippingAreaCode.objects.count()
        if not dry_run and to_create:
            with transaction.atomic():
                ShippingAreaCode.objects.bulk_create(to_create,
                                                     batch_size=1000)
        after = ShippingAreaCode.objects.count()

        self.stdout.write(f'[分区] Excel行数: {len(data_rows)} '
                          f'已存在键: {len(existing)} '
                          f'本次新增: {len(to_create)} '
                          f'表行数: {before} -> {after}')

        # 覆盖度核对：各物流代码行数
        from django.db.models import Count
        for code, cnt in ShippingAreaCode.objects.values_list(
                'carrier_code').annotate(c=Count('id')).order_by('carrier_code'):
            self.stdout.write(f'    分区代码 {code}: {cnt} 行')

    def import_post_price(self, excel_path, dry_run):
        required_columns = [
            'country_code', 'carrier_name', 'carrier_code', 'min_weight',
            'max_weight', 'area', 'basic_price', 'calc_price', 'volume_ratio',
            'is_elec'
        ]
        headers, data_rows = self._read_sheet(excel_path, required_columns)
        idx = {c: headers.index(c) for c in required_columns}

        # 已存在的自然键（area可能为NULL）
        existing = set()
        for c, code, a, mn, mx in ShippingPrice.objects.values_list(
                'country', 'carrier_code', 'area', 'min_weight', 'max_weight'):
            existing.add(
                (_norm(c), _norm(code), _norm(a), mn, mx))

        to_create = []
        seen = set()
        for row in data_rows:
            key = (_norm(row[idx['country_code']]),
                   _norm(row[idx['carrier_code']]),
                   _norm(row[idx['area']]),
                   row[idx['min_weight']],
                   row[idx['max_weight']])
            if key in existing or key in seen:
                continue
            seen.add(key)
            to_create.append(
                ShippingPrice(
                    country=row[idx['country_code']],
                    carrier_name=row[idx['carrier_name']],
                    carrier_code=row[idx['carrier_code']],
                    min_weight=row[idx['min_weight']],
                    max_weight=row[idx['max_weight']],
                    area=row[idx['area']],  # 空值存真NULL
                    basic_price=row[idx['basic_price']],
                    calc_price=row[idx['calc_price']],
                    volume_ratio=row[idx['volume_ratio']],
                    is_elec=bool(row[idx['is_elec']])))

        before = ShippingPrice.objects.count()
        if not dry_run and to_create:
            with transaction.atomic():
                ShippingPrice.objects.bulk_create(to_create, batch_size=1000)
        after = ShippingPrice.objects.count()

        self.stdout.write(f'[价格] Excel行数: {len(data_rows)} '
                          f'已存在键: {len(existing)} '
                          f'本次新增: {len(to_create)} '
                          f'表行数: {before} -> {after}')

        # 覆盖度核对：各渠道代码行数 + area为NULL的行数
        from django.db.models import Count
        for code, cnt in ShippingPrice.objects.values_list(
                'carrier_code').annotate(c=Count('id')).order_by('carrier_code'):
            self.stdout.write(f'    价格代码 {code}: {cnt} 行')
        null_area = ShippingPrice.objects.filter(area__isnull=True).count()
        self.stdout.write(f'    area为NULL的价格行: {null_area} 行')
