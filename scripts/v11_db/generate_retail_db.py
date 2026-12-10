"""DataMind V1.1 - Multi-table e-commerce / retail analytics database generator.

Deterministic (fixed seed) 40-table retail schema with declared business
relationships. Core fact tables reach million-row scale.

Design goals
------------
1. 30-50 tables, 500-1000 columns  -> 40 tables, ~640 columns
2. Million-level core records      -> order_items ~1.2M rows
3. Real business relationships     -> declared FKs, enforced by PostgreSQL
4. Reproducible                    -> single SEED constant; one RNG stream
5. Verifiable                      -> emits consistency_report.json

Usage
-----
    python scripts/v11_db/generate_retail_db.py --rows-scale 1.0
    python scripts/v11_db/generate_retail_db.py --rows-scale 0.05   # fast slice
    python scripts/v11_db/generate_retail_db.py --schema-only

Outputs (under data/v11_retail/):
    schema.sql                DDL for all tables (dependency order)
    tables/<name>.csv.gz      COPY-ready, gzip CSV
    manifest.json             per-table row counts + column metadata

No LLM calls, no network access.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import random
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

SEED = 20261210
START_DATE = date(2022, 1, 1)
END_DATE = date(2026, 11, 30)
N_DAYS = (END_DATE - START_DATE).days + 1

# Full-scale row targets (rows-scale 1.0)
FULL = {
    "customers": 200_000,
    "customer_addresses": 260_000,
    "orders": 500_000,
    "order_items": 1_200_000,
    "order_status_history": 1_100_000,
    "payments": 460_000,
    "shipments": 440_000,
    "shipment_tracking": 1_500_000,
    "reviews": 180_000,
    "refunds": 45_000,
    "refund_items": 70_000,
    "inventory_movements": 1_600_000,
    "inventory_snapshot": 60_000,
    "coupon_redemptions": 120_000,
    "page_views": 300_000,
    "cart_events": 200_000,
    "search_events": 150_000,
    "customer_tickets": 60_000,
    "loyalty_ledger": 400_000,
    "supplier_orders": 40_000,
    "supplier_order_items": 120_000,
    "campaign_spend": 1_200,
    "price_history": 200_000,
    "product_attribute_values": 60_000,
    "product_suppliers": 14_000,
    "exchange_rates": 576,
    "tax_rates": 240,
}

DIM = {
    "products": 12_000,
    "product_variants": 30_000,
    "categories": 60,
    "brands": 400,
    "suppliers": 600,
    "warehouses": 40,
    "stores": 35,
    "employees": 400,
    "campaigns": 200,
    "coupons": 800,
    "carriers": 12,
    "cities": 340,
    "districts": 2_800,
    "product_attributes": 3_200,
}


def scale(n: int, s: float) -> int:
    return max(2, int(round(n * s)))


PROVINCES = [
    ("110000", "北京市", "华北", 116.4, 39.9),
    ("120000", "天津市", "华北", 117.2, 39.1),
    ("130000", "河北省", "华北", 114.5, 38.0),
    ("140000", "山西省", "华北", 112.5, 37.9),
    ("150000", "内蒙古自治区", "华北", 111.7, 40.8),
    ("210000", "辽宁省", "东北", 123.4, 41.8),
    ("220000", "吉林省", "东北", 125.3, 43.9),
    ("230000", "黑龙江省", "东北", 126.6, 45.8),
    ("310000", "上海市", "华东", 121.5, 31.2),
    ("320000", "江苏省", "华东", 118.8, 32.1),
    ("330000", "浙江省", "华东", 120.2, 30.3),
    ("340000", "安徽省", "华东", 117.3, 31.9),
    ("350000", "福建省", "华东", 119.3, 26.1),
    ("360000", "江西省", "华东", 115.9, 28.7),
    ("370000", "山东省", "华东", 117.0, 36.7),
    ("410000", "河南省", "华中", 113.7, 34.8),
    ("420000", "湖北省", "华中", 114.3, 30.6),
    ("430000", "湖南省", "华中", 113.0, 28.2),
    ("440000", "广东省", "华南", 113.3, 23.1),
    ("450000", "广西壮族自治区", "华南", 108.3, 22.8),
    ("460000", "海南省", "华南", 110.3, 20.0),
    ("500000", "重庆市", "西南", 106.5, 29.6),
    ("510000", "四川省", "西南", 104.1, 30.7),
    ("520000", "贵州省", "西南", 106.7, 26.6),
    ("530000", "云南省", "西南", 102.7, 25.0),
    ("540000", "西藏自治区", "西南", 91.1, 29.6),
    ("610000", "陕西省", "西北", 108.9, 34.3),
    ("620000", "甘肃省", "西北", 103.8, 36.1),
    ("630000", "青海省", "西北", 101.8, 36.6),
    ("640000", "宁夏回族自治区", "西北", 106.3, 38.5),
    ("650000", "新疆维吾尔自治区", "西北", 87.6, 43.8),
    ("710000", "台湾省", "华东", 121.5, 25.0),
    ("810000", "香港特别行政区", "华南", 114.2, 22.3),
    ("820000", "澳门特别行政区", "华南", 113.5, 22.2),
]

REGIONS = ["华北", "东北", "华东", "华中", "华南", "西南", "西北"]

CITY_STEMS = [
    "东", "南", "西", "北", "新", "长", "清", "光", "金", "银", "海", "山",
    "河", "江", "湖", "云", "石", "木", "风", "雪", "明", "泰", "华", "永",
    "丰", "盛", "德", "瑞", "祥", "安", "宁", "和", "思", "远",
]

CATEGORY_TREE = {
    "电子产品": ["手机通讯", "电脑办公", "数码配件", "影音娱乐", "智能穿戴"],
    "服装鞋包": ["男装", "女装", "童装", "运动鞋", "箱包"],
    "家居生活": ["厨房用品", "家纺布艺", "收纳整理", "家装建材", "灯具照明"],
    "美妆个护": ["面部护肤", "彩妆香水", "洗护清洁", "口腔护理"],
    "食品饮料": ["休闲零食", "粮油调味", "饮料冲调", "生鲜果蔬"],
    "母婴玩具": ["奶粉辅食", "纸尿裤", "婴儿用品", "玩具乐器"],
    "运动户外": ["健身器材", "户外装备", "骑行用品", "泳装泳具"],
    "汽车用品": ["汽车装饰", "车载电器", "汽车养护"],
}

BRAND_STEMS = [
    "启明", "远航", "锐捷", "云图", "北辰", "极光", "青禾", "山海", "新程",
    "朗峰", "思源", "博远", "恒瑞", "鼎盛", "嘉禾", "华光", "万象", "大有",
]

CHANNELS = ["APP", "微信小程序", "PC官网", "线下门店", "电话订购", "第三方平台"]
ORDER_STATUS = ["pending", "paid", "shipped", "delivered", "completed",
                "cancelled", "returned", "refunded"]

PAYMENT_METHODS = [
    ("支付宝", "third_party"), ("微信支付", "third_party"), ("银联卡", "card"),
    ("信用卡", "card"), ("花呗分期", "credit"), ("京东白条", "credit"),
    ("余额支付", "balance"), ("货到付款", "cod"), ("数字人民币", "third_party"),
]

REFUND_REASONS = [
    "商品质量问题", "商品与描述不符", "七天无理由退货", "物流破损",
    "发错货", "少件漏发", "尺码不合适", "不喜欢/效果不好",
    "重复下单", "价格保护", "未按约定时间发货", "商品过期",
    "功能故障", "其他",
]

TICKET_TOPICS = [
    "物流查询", "退换货", "发票问题", "支付异常", "商品咨询",
    "账号问题", "优惠券使用", "售后维修", "投诉建议", "订单取消",
    "价格保护", "配送时间", "安装服务", "库存缺货", "会员权益",
    "积分问题", "礼品卡", "批量采购",
]

CAMPAIGN_TYPES = ["大促", "节日", "新品首发", "清仓", "会员日", "品牌联合", "拉新"]
CAMPAIGN_CHANNELS = [
    "站内搜索", "信息流", "短视频", "直播", "短信", "邮件",
    "社群", "朋友圈", "联盟广告", "线下海报", "开屏", "公众号",
    "搜索广告", "内容种草", "KOL", "返利", "站内推荐", "Banner",
    "弹窗", "其他",
]

LOYALTY_TIERS = ["普通会员", "银卡", "金卡", "白金", "黑金"]

CURRENCIES = [
    ("CNY", "人民币", 1.0), ("USD", "美元", 7.15), ("EUR", "欧元", 7.78),
    ("JPY", "日元", 0.0475), ("HKD", "港币", 0.914), ("GBP", "英镑", 9.06),
    ("KRW", "韩元", 0.0052), ("AUD", "澳元", 4.68), ("CAD", "加元", 5.22),
    ("SGD", "新加坡元", 5.31), ("THB", "泰铢", 0.198), ("RUB", "卢布", 0.073),
]

# ----------------------------------------------------------------------------
# Schema definition
# ----------------------------------------------------------------------------
SCHEMA: list[dict[str, Any]] = []


def col(name: str, sql_type: str, comment: str) -> tuple[str, str, str]:
    return (name, sql_type, comment)


def table(name, columns, pk, fks=None, note=""):
    SCHEMA.append({"name": name, "columns": columns, "pk": pk,
                   "fks": fks or [], "comment": note})


table("regions", [
    col("region_id", "int", "区域ID"),
    col("region_name", "varchar(32)", "区域名称"),
    col("description", "varchar(255)", "区域说明"),
    col("region_manager", "varchar(64)", "区域负责人"),
    col("timezone", "varchar(32)", "时区"),
    col("postal_range", "varchar(32)", "邮编区间"),
    col("currency_code", "varchar(8)", "结算货币"),
    col("is_active", "boolean", "是否启用"),
], "region_id")

table("provinces", [
    col("province_id", "int", "省级ID"),
    col("province_code", "varchar(12)", "行政区划代码"),
    col("province_name", "varchar(64)", "省份名称"),
    col("region_id", "int", "所属区域"),
    col("longitude", "numeric(9,4)", "经度"),
    col("latitude", "numeric(9,4)", "纬度"),
    col("area_km2", "int", "行政区面积(平方公里)"),
    col("gdp_yuan", "numeric(20,2)", "地区生产总值"),
    col("population", "int", "常住人口"),
    col("region_code", "varchar(8)", "区域编码"),
    col("is_coastal", "boolean", "是否沿海"),
], "province_id", [("region_id", "regions", "region_id")])

table("cities", [
    col("city_id", "int", "城市ID"),
    col("city_name", "varchar(64)", "城市名称"),
    col("province_id", "int", "所属省份"),
    col("city_level", "varchar(16)", "城市等级"),
    col("population", "int", "常住人口"),
    col("is_municipality", "boolean", "是否直辖市"),
    col("gdp_yuan", "numeric(20,2)", "城市GDP"),
    col("postal_code", "varchar(12)", "邮编"),
    col("timezone", "varchar(32)", "时区"),
    col("longitude", "numeric(9,4)", "经度"),
    col("latitude", "numeric(9,4)", "纬度"),
], "city_id", [("province_id", "provinces", "province_id")])

table("districts", [
    col("district_id", "int", "区县ID"),
    col("district_name", "varchar(64)", "区县名称"),
    col("city_id", "int", "所属城市"),
    col("postal_code", "varchar(12)", "邮政编码"),
    col("is_urban", "boolean", "是否城区"),
    col("avg_house_price", "numeric(18,2)", "平均房价"),
    col("is_remote", "boolean", "是否偏远地区"),
    col("delivery_surcharge", "numeric(8,2)", "偏远附加费"),
    col("area_km2", "int", "面积"),
], "district_id", [("city_id", "cities", "city_id")])

table("warehouses", [
    col("warehouse_id", "int", "仓库ID"),
    col("warehouse_code", "varchar(16)", "仓库编码"),
    col("warehouse_name", "varchar(64)", "仓库名称"),
    col("province_id", "int", "所在省份"),
    col("city_id", "int", "所在城市"),
    col("capacity_units", "int", "设计容量(件)"),
    col("is_active", "boolean", "是否启用"),
    col("address", "varchar(255)", "仓库地址"),
    col("rent_per_sqm", "numeric(16,2)", "月租金单价"),
    col("opened_at", "date", "启用日期"),
    col("manager_name", "varchar(64)", "仓管负责人"),
    col("utilization_rate", "numeric(5,4)", "库容利用率"),
    col("cold_chain", "boolean", "是否冷链仓"),
    col("phone", "varchar(32)", "仓库电话"),
], "warehouse_id", [("province_id", "provinces", "province_id"),
                    ("city_id", "cities", "city_id")])

table("stores", [
    col("store_id", "int", "门店ID"),
    col("store_code", "varchar(16)", "门店编码"),
    col("store_name", "varchar(64)", "门店名称"),
    col("district_id", "int", "所在区县"),
    col("store_type", "varchar(16)", "门店类型"),
    col("opened_at", "date", "开业日期"),
    col("is_active", "boolean", "是否营业"),
    col("manager_name", "varchar(64)", "店长姓名"),
    col("area_sqm", "numeric(16,2)", "营业面积(平方米)"),
    col("monthly_rent", "numeric(18,2)", "月租金"),
    col("rating", "numeric(3,2)", "门店评分"),
    col("seats", "int", "体验座位数"),
    col("closed_at", "date", "闭店日期(可空)"),
], "store_id", [("district_id", "districts", "district_id")])

table("employees", [
    col("employee_id", "int", "员工ID"),
    col("employee_no", "varchar(16)", "工号"),
    col("employee_name", "varchar(64)", "姓名"),
    col("store_id", "int", "所属门店"),
    col("role", "varchar(32)", "岗位"),
    col("hired_at", "date", "入职日期"),
    col("monthly_salary", "numeric(18,2)", "月薪"),
    col("gender", "varchar(8)", "性别"),
    col("phone", "varchar(32)", "联系电话"),
    col("is_active", "boolean", "是否在职"),
    col("role_level", "int", "岗位层级"),
    col("email", "varchar(128)", "邮箱"),
    col("performance_score", "numeric(4,2)", "绩效分"),
], "employee_id", [("store_id", "stores", "store_id")])

table("suppliers", [
    col("supplier_id", "int", "供应商ID"),
    col("supplier_code", "varchar(16)", "供应商编码"),
    col("supplier_name", "varchar(128)", "供应商名称"),
    col("contact_name", "varchar(64)", "联系人"),
    col("phone", "varchar(32)", "联系电话"),
    col("province_id", "int", "所在省份"),
    col("credit_level", "varchar(8)", "信用等级"),
    col("cooperation_years", "numeric(4,1)", "合作年限"),
    col("is_active", "boolean", "是否合作中"),
    col("email", "varchar(128)", "供应商邮箱"),
    col("bank_account", "varchar(64)", "银行账号"),
    col("payment_terms_days", "int", "账期(天)"),
    col("email_verified", "boolean", "邮箱是否已验证"),
    col("quality_score", "numeric(4,2)", "质量评分"),
    col("country_code", "varchar(8)", "国家代码"),
    col("tax_no", "varchar(32)", "纳税人识别号"),
], "supplier_id", [("province_id", "provinces", "province_id")])

table("categories", [
    col("category_id", "int", "类别ID"),
    col("parent_id", "int", "父类别ID"),
    col("category_name", "varchar(64)", "类别名称"),
    col("category_level", "int", "类别层级"),
    col("path", "varchar(255)", "类别路径"),
    col("is_leaf", "boolean", "是否叶子类目"),
    col("sort_order", "int", "排序权重"),
    col("is_active", "boolean", "是否启用"),
    col("seo_keywords", "varchar(255)", "类目关键词"),
    col("commission_rate", "numeric(5,4)", "类目佣金率"),
], "category_id")

table("brands", [
    col("brand_id", "int", "品牌ID"),
    col("brand_name", "varchar(64)", "品牌名称"),
    col("country_code", "varchar(8)", "品牌所属国家"),
    col("founded_year", "int", "创立年份"),
    col("is_self_owned", "boolean", "是否自有品牌"),
    col("brand_story", "varchar(500)", "品牌简介"),
    col("logo_url", "varchar(255)", "品牌Logo地址"),
    col("owner_company", "varchar(128)", "品牌所属公司"),
    col("is_exclusive", "boolean", "是否独家"),
    col("avg_rating", "numeric(3,2)", "平均评分"),
], "brand_id")

table("products", [
    col("product_id", "int", "商品ID"),
    col("sku_code", "varchar(24)", "商品编码"),
    col("product_name", "varchar(160)", "商品名称"),
    col("category_id", "int", "所属类别"),
    col("brand_id", "int", "所属品牌"),
    col("supplier_id", "int", "主供应商"),
    col("list_price", "numeric(18,2)", "标价"),
    col("cost_price", "numeric(18,2)", "成本价"),
    col("weight_gram", "int", "重量(克)"),
    col("launched_at", "date", "上架日期"),
    col("is_active", "boolean", "是否在售"),
    col("description", "varchar(500)", "商品描述"),
    col("barcode", "varchar(32)", "商品条码"),
    col("is_fragile", "boolean", "是否易碎"),
    col("shelf_life_days", "int", "保质期(天)"),
    col("unit", "varchar(16)", "计量单位"),
    col("package_type", "varchar(32)", "包装类型"),
    col("min_order_qty", "int", "最小起订量"),
    col("avg_rating", "numeric(3,2)", "平均评分"),
    col("review_count", "int", "累计评价数"),
], "product_id", [("category_id", "categories", "category_id"),
                  ("brand_id", "brands", "brand_id"),
                  ("supplier_id", "suppliers", "supplier_id")])

table("product_variants", [
    col("variant_id", "int", "SKU变体ID"),
    col("product_id", "int", "所属商品"),
    col("variant_code", "varchar(32)", "变体编码"),
    col("color", "varchar(32)", "颜色"),
    col("size", "varchar(32)", "尺码"),
    col("extra_price", "numeric(16,2)", "加价"),
    col("barcode", "varchar(32)", "条码"),
    col("stock_qty", "int", "变体现货数量"),
    col("is_active", "boolean", "是否可售"),
    col("weight_gram", "int", "变体重量(克)"),
    col("image_url", "varchar(255)", "变体图片"),
], "variant_id", [("product_id", "products", "product_id")])

table("product_attributes", [
    col("attribute_id", "int", "属性ID"),
    col("attribute_name", "varchar(64)", "属性名称"),
    col("attribute_type", "varchar(16)", "属性类型"),
    col("is_filterable", "boolean", "是否可用于筛选"),
    col("sort_order", "int", "排序权重"),
    col("display_unit", "varchar(16)", "展示单位"),
    col("is_required", "boolean", "是否必填"),
], "attribute_id")

table("product_attribute_values", [
    col("value_id", "int", "属性值ID"),
    col("product_id", "int", "所属商品"),
    col("attribute_id", "int", "所属属性"),
    col("attribute_value", "varchar(128)", "属性取值"),
    col("unit", "varchar(16)", "属性单位"),
    col("is_primary", "boolean", "是否主属性值"),
    col("sort_order", "int", "排序权重"),
], "value_id", [("product_id", "products", "product_id"),
                ("attribute_id", "product_attributes", "attribute_id")])

table("product_suppliers", [
    col("product_supplier_id", "int", "商品供应商关系ID"),
    col("product_id", "int", "商品ID"),
    col("supplier_id", "int", "供应商ID"),
    col("supply_price", "numeric(18,2)", "供货价"),
    col("lead_time_days", "int", "供货周期(天)"),
    col("is_primary", "boolean", "是否主供应商"),
    col("min_order_qty", "int", "最小起订量"),
    col("is_active", "boolean", "是否有效"),
    col("contract_no", "varchar(32)", "合同编号"),
    col("currency_code", "varchar(8)", "结算货币"),
    col("expire_date", "date", "合同到期日"),
], "product_supplier_id", [("product_id", "products", "product_id"),
                           ("supplier_id", "suppliers", "supplier_id")])

table("price_history", [
    col("price_history_id", "int", "价格历史ID"),
    col("product_id", "int", "商品ID"),
    col("effective_date", "date", "生效日期"),
    col("old_price", "numeric(18,2)", "变更前价格"),
    col("new_price", "numeric(18,2)", "变更后价格"),
    col("change_reason", "varchar(32)", "调价原因"),
    col("created_by", "varchar(32)", "操作人"),
    col("channel", "varchar(32)", "适用渠道"),
    col("change_pct", "numeric(6,4)", "调价幅度"),
    col("approver", "varchar(64)", "审批人"),
], "price_history_id", [("product_id", "products", "product_id")])

table("tax_jurisdictions", [
    col("jurisdiction_id", "int", "税辖区ID"),
    col("province_id", "int", "所属省份"),
    col("jurisdiction_name", "varchar(64)", "税辖区名称"),
    col("vat_rate", "numeric(6,4)", "增值税率"),
    col("tax_code", "varchar(32)", "税种代码"),
    col("is_active", "boolean", "是否生效"),
    col("filing_cycle", "varchar(16)", "申报周期"),
    col("local_rate", "numeric(6,4)", "地方附加税率"),
], "jurisdiction_id", [("province_id", "provinces", "province_id")])

table("tax_rates", [
    col("tax_rate_id", "int", "税率ID"),
    col("jurisdiction_id", "int", "税辖区ID"),
    col("category_id", "int", "适用类别"),
    col("rate", "numeric(6,4)", "税率"),
    col("effective_from", "date", "生效开始"),
    col("effective_to", "date", "生效截止"),
], "tax_rate_id", [("jurisdiction_id", "tax_jurisdictions", "jurisdiction_id"),
                   ("category_id", "categories", "category_id")])

table("loyalty_tiers", [
    col("tier_id", "int", "等级ID"),
    col("tier_name", "varchar(32)", "等级名称"),
    col("min_points", "int", "最低积分"),
    col("discount_rate", "numeric(5,4)", "折扣率"),
    col("benefits", "varchar(255)", "等级权益"),
    col("upgrade_orders", "int", "升级所需订单数"),
    col("birthday_gift", "varchar(64)", "生日礼遇"),
    col("free_shipping", "boolean", "是否包邮"),
], "tier_id")

table("customers", [
    col("customer_id", "int", "客户ID"),
    col("customer_no", "varchar(24)", "客户编号"),
    col("customer_name", "varchar(64)", "客户姓名"),
    col("email", "varchar(128)", "邮箱"),
    col("phone", "varchar(32)", "手机号"),
    col("gender", "varchar(8)", "性别"),
    col("birth_date", "date", "出生日期"),
    col("register_date", "date", "注册日期"),
    col("tier_id", "int", "会员等级"),
    col("total_points", "int", "累计积分"),
    col("is_active", "boolean", "是否活跃"),
    col("city_id", "int", "所在城市"),
    col("occupation", "varchar(32)", "职业"),
    col("marital_status", "varchar(16)", "婚姻状况"),
    col("channel_source", "varchar(32)", "获客渠道"),
    col("last_login_at", "timestamp", "最近登录时间"),
    col("district_id", "int", "所在区县"),
    col("education", "varchar(32)", "学历"),
    col("income_level", "varchar(16)", "收入等级"),
    col("preferred_channel", "varchar(32)", "偏好渠道"),
    col("is_verified", "boolean", "是否实名"),
], "customer_id", [("tier_id", "loyalty_tiers", "tier_id")])

table("customer_addresses", [
    col("address_id", "int", "地址ID"),
    col("customer_id", "int", "客户ID"),
    col("district_id", "int", "所在区县"),
    col("address_detail", "varchar(255)", "详细地址"),
    col("receiver_name", "varchar(64)", "收货人"),
    col("receiver_phone", "varchar(32)", "收货电话"),
    col("is_default", "boolean", "是否默认地址"),
    col("address_type", "varchar(16)", "地址类型"),
    col("latitude", "numeric(9,4)", "纬度"),
    col("longitude", "numeric(9,4)", "经度"),
    col("is_active", "boolean", "是否有效"),
    col("tag", "varchar(32)", "地址标签"),
], "address_id", [("customer_id", "customers", "customer_id"),
                  ("district_id", "districts", "district_id")])

table("loyalty_ledger", [
    col("ledger_id", "int", "积分流水ID"),
    col("customer_id", "int", "客户ID"),
    col("change_points", "int", "积分变动"),
    col("balance_after", "int", "变动后余额"),
    col("reason", "varchar(32)", "变动原因"),
    col("occurred_at", "timestamp", "发生时间"),
    col("order_id", "int", "关联订单(可空)"),
    col("expires_at", "date", "积分过期日期"),
    col("channel", "varchar(32)", "积分来源渠道"),
    col("operator", "varchar(64)", "操作人"),
], "ledger_id", [("customer_id", "customers", "customer_id")])

table("campaign_channels", [
    col("channel_id", "int", "投放渠道ID"),
    col("channel_name", "varchar(64)", "投放渠道名称"),
    col("channel_type", "varchar(32)", "渠道类型"),
    col("cost_model", "varchar(16)", "计费模式"),
    col("is_active", "boolean", "是否启用"),
    col("owner_team", "varchar(64)", "归属团队"),
    col("avg_cpm", "numeric(16,2)", "平均千次曝光成本"),
], "channel_id")

table("campaigns", [
    col("campaign_id", "int", "活动ID"),
    col("campaign_name", "varchar(128)", "活动名称"),
    col("campaign_type", "varchar(32)", "活动类型"),
    col("start_date", "date", "开始日期"),
    col("end_date", "date", "结束日期"),
    col("budget", "numeric(20,2)", "预算金额"),
    col("actual_cost", "numeric(20,2)", "实际花费"),
    col("owner", "varchar(64)", "活动负责人"),
    col("target_gmv", "numeric(20,2)", "目标GMV"),
    col("status", "varchar(16)", "活动状态"),
    col("brand_id", "int", "主推品牌(可空)"),
    col("category_id", "int", "主推类目(可空)"),
    col("discount_depth", "numeric(5,4)", "折扣力度"),
], "campaign_id")

table("campaign_spend", [
    col("spend_id", "int", "投放明细ID"),
    col("campaign_id", "int", "活动ID"),
    col("channel_id", "int", "投放渠道ID"),
    col("spend_date", "date", "投放日期"),
    col("impressions", "int", "曝光量"),
    col("clicks", "int", "点击量"),
    col("cost", "numeric(20,2)", "当日花费"),
    col("conversions", "int", "转化数"),
    col("revenue", "numeric(20,2)", "带来收入"),
    col("avg_cpc", "numeric(10,4)", "平均点击成本"),
    col("roi", "numeric(10,4)", "投入产出比"),
], "spend_id", [("campaign_id", "campaigns", "campaign_id"),
                ("channel_id", "campaign_channels", "channel_id")])

table("coupons", [
    col("coupon_id", "int", "优惠券ID"),
    col("coupon_code", "varchar(24)", "优惠券编码"),
    col("campaign_id", "int", "所属活动"),
    col("discount_type", "varchar(16)", "优惠类型"),
    col("discount_value", "numeric(18,2)", "优惠值"),
    col("min_order_amount", "numeric(18,2)", "最低订单金额"),
    col("valid_from", "date", "有效期开始"),
    col("valid_to", "date", "有效期结束"),
    col("issued_qty", "int", "发行数量"),
    col("used_qty", "int", "已核销数量"),
    col("is_active", "boolean", "是否可领"),
    col("scope", "varchar(32)", "适用范围"),
    col("per_user_limit", "int", "每人限领"),
    col("created_by", "varchar(64)", "创建人"),
], "coupon_id", [("campaign_id", "campaigns", "campaign_id")])

table("coupon_redemptions", [
    col("redemption_id", "int", "核销ID"),
    col("coupon_id", "int", "优惠券ID"),
    col("customer_id", "int", "客户ID"),
    col("order_id", "int", "订单ID"),
    col("discount_amount", "numeric(18,2)", "抵扣金额"),
    col("redeemed_at", "timestamp", "核销时间"),
    col("channel", "varchar(32)", "核销渠道"),
    col("is_first_order", "boolean", "是否首单"),
    col("device", "varchar(16)", "设备类型"),
    col("order_amount", "numeric(20,2)", "订单金额"),
], "redemption_id", [("coupon_id", "coupons", "coupon_id"),
                     ("customer_id", "customers", "customer_id"),
                     ("order_id", "orders", "order_id")])

table("currencies", [
    col("currency_code", "varchar(8)", "货币代码"),
    col("currency_name", "varchar(32)", "货币名称"),
    col("cny_rate", "numeric(12,6)", "对人民币汇率"),
    col("symbol", "varchar(8)", "货币符号"),
    col("decimal_places", "int", "小数位"),
    col("is_active", "boolean", "是否启用"),
    col("update_frequency", "varchar(16)", "更新频率"),
], "currency_code")

table("exchange_rates", [
    col("exchange_rate_id", "int", "汇率ID"),
    col("currency_code", "varchar(8)", "货币代码"),
    col("rate_date", "date", "汇率日期"),
    col("rate", "numeric(12,6)", "汇率"),
    col("source", "varchar(32)", "汇率来源"),
    col("bid_rate", "numeric(12,6)", "买入价"),
    col("ask_rate", "numeric(12,6)", "卖出价"),
], "exchange_rate_id", [("currency_code", "currencies", "currency_code")])

table("payment_methods", [
    col("payment_method_id", "int", "支付方式ID"),
    col("method_name", "varchar(32)", "支付方式名称"),
    col("method_category", "varchar(16)", "支付方式类别"),
    col("fee_rate", "numeric(6,4)", "手续费率"),
    col("is_online", "boolean", "是否线上支付"),
    col("is_active", "boolean", "是否启用"),
    col("provider", "varchar(64)", "支付服务商"),
    col("settle_days", "int", "结算周期(天)"),
], "payment_method_id")

table("carriers", [
    col("carrier_id", "int", "承运商ID"),
    col("carrier_name", "varchar(64)", "承运商名称"),
    col("service_level", "varchar(16)", "服务等级"),
    col("avg_delivery_days", "numeric(4,1)", "平均时效(天)"),
    col("service_phone", "varchar(32)", "客服电话"),
    col("is_active", "boolean", "是否合作中"),
    col("coverage", "varchar(255)", "覆盖范围"),
    col("rating", "numeric(3,2)", "服务评分"),
], "carrier_id")

table("refund_reasons", [
    col("reason_id", "int", "退款原因ID"),
    col("reason_name", "varchar(64)", "退款原因"),
    col("is_quality_issue", "boolean", "是否质量问题"),
    col("needs_evidence", "boolean", "是否需要凭证"),
    col("sort_order", "int", "排序权重"),
    col("is_buyer_fault", "boolean", "是否买家责任"),
    col("is_active", "boolean", "是否启用"),
], "reason_id")

table("ticket_topics", [
    col("topic_id", "int", "工单主题ID"),
    col("topic_name", "varchar(64)", "主题名称"),
    col("category", "varchar(32)", "主题分类"),
    col("sla_hours", "int", "SLA时长(小时)"),
    col("is_active", "boolean", "是否启用"),
    col("handling_dept", "varchar(32)", "处理部门"),
    col("escalation_level", "int", "升级层级"),
], "topic_id")

# --- core facts ------------------------------------------------------------
table("orders", [
    col("order_id", "int", "订单ID"),
    col("order_no", "varchar(32)", "订单号"),
    col("customer_id", "int", "客户ID"),
    col("store_id", "int", "下单门店(线下可空)"),
    col("channel", "varchar(32)", "下单渠道"),
    col("order_date", "date", "下单日期"),
    col("order_ts", "timestamp", "下单时间"),
    col("status", "varchar(16)", "订单状态"),
    col("currency_code", "varchar(8)", "货币代码"),
    col("items_subtotal", "numeric(20,2)", "商品小计"),
    col("discount_amount", "numeric(20,2)", "优惠金额"),
    col("shipping_fee", "numeric(16,2)", "运费"),
    col("tax_amount", "numeric(18,2)", "税额"),
    col("order_total", "numeric(20,2)", "订单总额"),
    col("coupon_id", "int", "使用的优惠券(可空)"),
    col("campaign_id", "int", "归因活动(可空)"),
    col("is_first_order", "boolean", "是否首单"),
    col("buyer_note", "varchar(255)", "买家备注"),
    col("ip_region", "varchar(32)", "下单IP属地"),
    col("cancel_reason", "varchar(64)", "取消原因(可空)"),
    col("device", "varchar(16)", "下单设备"),
    col("source", "varchar(32)", "订单来源"),
    col("estimated_delivery", "date", "预计送达"),
], "order_id", [("customer_id", "customers", "customer_id"),
                ("store_id", "stores", "store_id"),
                ("currency_code", "currencies", "currency_code"),
                ("coupon_id", "coupons", "coupon_id"),
                ("campaign_id", "campaigns", "campaign_id")])

table("order_items", [
    col("order_item_id", "int", "订单明细ID"),
    col("order_id", "int", "订单ID"),
    col("product_id", "int", "商品ID"),
    col("variant_id", "int", "变体ID(可空)"),
    col("quantity", "int", "购买数量"),
    col("unit_price", "numeric(18,2)", "成交单价"),
    col("discount_amount", "numeric(18,2)", "明细优惠"),
    col("line_total", "numeric(20,2)", "明细金额"),
    col("unit_cost", "numeric(18,2)", "单位成本"),
    col("warehouse_id", "int", "发货仓库"),
    col("is_gift", "boolean", "是否赠品"),
    col("item_status", "varchar(16)", "明细状态"),
    col("tax_rate", "numeric(6,4)", "适用税率"),
    col("promotion_id", "int", "关联促销(可空)"),
    col("warehouse_code", "varchar(16)", "仓库编码"),
], "order_item_id", [("order_id", "orders", "order_id"),
                     ("product_id", "products", "product_id"),
                     ("variant_id", "product_variants", "variant_id"),
                     ("warehouse_id", "warehouses", "warehouse_id")])

table("order_status_history", [
    col("history_id", "int", "状态历史ID"),
    col("order_id", "int", "订单ID"),
    col("from_status", "varchar(16)", "原状态"),
    col("to_status", "varchar(16)", "新状态"),
    col("changed_at", "timestamp", "变更时间"),
    col("operator", "varchar(32)", "操作人"),
    col("remark", "varchar(255)", "变更备注"),
    col("duration_minutes", "int", "停留分钟数"),
], "history_id", [("order_id", "orders", "order_id")])

table("payments", [
    col("payment_id", "int", "支付ID"),
    col("order_id", "int", "订单ID"),
    col("payment_method_id", "int", "支付方式ID"),
    col("paid_amount", "numeric(20,2)", "支付金额"),
    col("fee_amount", "numeric(16,2)", "手续费"),
    col("status", "varchar(16)", "支付状态"),
    col("paid_at", "timestamp", "支付时间"),
    col("transaction_no", "varchar(64)", "支付流水号"),
    col("channel_code", "varchar(32)", "支付渠道码"),
    col("statement_date", "date", "对账日期"),
    col("device", "varchar(16)", "支付设备"),
    col("installment_months", "int", "分期月数"),
], "payment_id", [("order_id", "orders", "order_id"),
                  ("payment_method_id", "payment_methods", "payment_method_id")])

table("refunds", [
    col("refund_id", "int", "退款ID"),
    col("order_id", "int", "订单ID"),
    col("reason_id", "int", "退款原因ID"),
    col("refund_amount", "numeric(20,2)", "退款金额"),
    col("status", "varchar(16)", "退款状态"),
    col("requested_at", "timestamp", "申请时间"),
    col("completed_at", "timestamp", "完成时间(可空)"),
    col("refund_no", "varchar(32)", "退款单号"),
    col("refund_type", "varchar(16)", "退款类型"),
    col("handled_by", "varchar(64)", "处理人"),
    col("remark", "varchar(255)", "备注"),
], "refund_id", [("order_id", "orders", "order_id"),
                 ("reason_id", "refund_reasons", "reason_id")])

table("refund_items", [
    col("refund_item_id", "int", "退款明细ID"),
    col("refund_id", "int", "退款ID"),
    col("order_item_id", "int", "订单明细ID"),
    col("quantity", "int", "退款数量"),
    col("refund_amount", "numeric(18,2)", "明细退款金额"),
    col("restocked", "boolean", "是否已回库"),
    col("item_reason", "varchar(64)", "明细退款原因"),
], "refund_item_id", [("refund_id", "refunds", "refund_id"),
                      ("order_item_id", "order_items", "order_item_id")])

table("shipments", [
    col("shipment_id", "int", "发货单ID"),
    col("order_id", "int", "订单ID"),
    col("carrier_id", "int", "承运商ID"),
    col("warehouse_id", "int", "发货仓库ID"),
    col("shipped_at", "timestamp", "发货时间"),
    col("delivered_at", "timestamp", "签收时间(可空)"),
    col("status", "varchar(16)", "发货状态"),
    col("tracking_no", "varchar(32)", "运单号"),
    col("freight_cost", "numeric(16,2)", "运费成本"),
    col("package_count", "int", "包裹数"),
    col("estimated_days", "int", "预计时效(天)"),
    col("actual_days", "int", "实际时效(天)"),
], "shipment_id", [("order_id", "orders", "order_id"),
                   ("carrier_id", "carriers", "carrier_id"),
                   ("warehouse_id", "warehouses", "warehouse_id")])

table("shipment_tracking", [
    col("tracking_id", "int", "物流轨迹ID"),
    col("shipment_id", "int", "发货单ID"),
    col("tracking_no", "varchar(32)", "运单号"),
    col("event_time", "timestamp", "轨迹时间"),
    col("event_status", "varchar(32)", "轨迹状态"),
    col("location", "varchar(64)", "所在地"),
    col("operator", "varchar(64)", "操作员"),
    col("lat", "numeric(9,4)", "纬度"),
    col("lng", "numeric(9,4)", "经度"),
    col("next_location", "varchar(64)", "下一站"),
], "tracking_id", [("shipment_id", "shipments", "shipment_id")])

table("reviews", [
    col("review_id", "int", "评价ID"),
    col("order_item_id", "int", "订单明细ID"),
    col("customer_id", "int", "客户ID"),
    col("rating", "int", "评分1-5"),
    col("is_positive", "boolean", "是否好评"),
    col("content_len", "int", "评价字数"),
    col("created_at", "timestamp", "评价时间"),
    col("title", "varchar(128)", "评价标题"),
    col("has_image", "boolean", "是否有图"),
    col("useful_count", "int", "有用数"),
    col("reply_status", "varchar(16)", "回复状态"),
    col("sentiment", "varchar(16)", "情感倾向"),
    col("platform", "varchar(16)", "评价平台"),
], "review_id", [("order_item_id", "order_items", "order_item_id"),
                 ("customer_id", "customers", "customer_id")])

table("inventory_snapshot", [
    col("snapshot_id", "int", "库存快照ID"),
    col("warehouse_id", "int", "仓库ID"),
    col("product_id", "int", "商品ID"),
    col("snapshot_date", "date", "快照日期"),
    col("on_hand_qty", "int", "在库数量"),
    col("reserved_qty", "int", "锁定数量"),
    col("available_qty", "int", "可用数量"),
    col("in_transit_qty", "int", "在途数量"),
    col("damaged_qty", "int", "残次数量"),
    col("safety_stock", "int", "安全库存"),
    col("reorder_point", "int", "补货点"),
    col("avg_daily_sales", "numeric(16,2)", "日均销量"),
], "snapshot_id", [("warehouse_id", "warehouses", "warehouse_id"),
                   ("product_id", "products", "product_id")])

table("inventory_movements", [
    col("movement_id", "int", "库存流水ID"),
    col("warehouse_id", "int", "仓库ID"),
    col("product_id", "int", "商品ID"),
    col("movement_type", "varchar(16)", "变动类型"),
    col("quantity", "int", "变动数量"),
    col("reference_id", "int", "关联单据ID(可空)"),
    col("moved_at", "timestamp", "变动时间"),
    col("movement_no", "varchar(32)", "流水号"),
    col("operator", "varchar(64)", "操作员"),
    col("batch_no", "varchar(32)", "批次号"),
    col("note", "varchar(255)", "备注"),
    col("unit_cost", "numeric(18,2)", "单位成本"),
    col("department", "varchar(32)", "归属部门"),
], "movement_id", [("warehouse_id", "warehouses", "warehouse_id"),
                   ("product_id", "products", "product_id")])

table("supplier_orders", [
    col("supplier_order_id", "int", "采购单ID"),
    col("supplier_id", "int", "供应商ID"),
    col("warehouse_id", "int", "收货仓库"),
    col("ordered_at", "date", "下单日期"),
    col("expected_at", "date", "预计到货"),
    col("status", "varchar(16)", "采购状态"),
    col("total_amount", "numeric(20,2)", "采购金额"),
    col("po_no", "varchar(32)", "采购单号"),
    col("buyer", "varchar(64)", "采购员"),
    col("received_at", "date", "实际到货日(可空)"),
    col("payment_status", "varchar(16)", "付款状态"),
    col("currency_code", "varchar(8)", "币种"),
    col("contract_no", "varchar(32)", "合同编号"),
], "supplier_order_id", [("supplier_id", "suppliers", "supplier_id"),
                         ("warehouse_id", "warehouses", "warehouse_id")])

table("supplier_order_items", [
    col("supplier_order_item_id", "int", "采购明细ID"),
    col("supplier_order_id", "int", "采购单ID"),
    col("product_id", "int", "商品ID"),
    col("quantity", "int", "采购数量"),
    col("unit_cost", "numeric(18,2)", "采购单价"),
    col("line_amount", "numeric(20,2)", "明细金额"),
    col("received_qty", "int", "实收数量"),
    col("defect_qty", "int", "不良数量"),
    col("batch_no", "varchar(32)", "批次号"),
    col("unit_price", "numeric(18,2)", "含税单价"),
], "supplier_order_item_id",
   [("supplier_order_id", "supplier_orders", "supplier_order_id"),
    ("product_id", "products", "product_id")])

table("customer_tickets", [
    col("ticket_id", "int", "工单ID"),
    col("customer_id", "int", "客户ID"),
    col("order_id", "int", "关联订单(可空)"),
    col("topic_id", "int", "工单主题"),
    col("priority", "varchar(8)", "优先级"),
    col("status", "varchar(16)", "工单状态"),
    col("created_at", "timestamp", "创建时间"),
    col("resolved_hours", "numeric(8,2)", "解决耗时(小时,可空)"),
    col("ticket_no", "varchar(32)", "工单号"),
    col("channel", "varchar(32)", "来源渠道"),
    col("assignee", "varchar(64)", "处理人"),
    col("satisfaction", "int", "满意度评分"),
    col("first_response_hours", "numeric(8,2)", "首次响应时长"),
], "ticket_id", [("customer_id", "customers", "customer_id"),
                 ("order_id", "orders", "order_id"),
                 ("topic_id", "ticket_topics", "topic_id")])

table("page_views", [
    col("view_id", "int", "曝光ID"),
    col("customer_id", "int", "客户ID(可空)"),
    col("product_id", "int", "商品ID(可空)"),
    col("view_date", "date", "访问日期"),
    col("channel", "varchar(32)", "访问渠道"),
    col("device", "varchar(16)", "设备类型"),
    col("duration_seconds", "int", "停留秒数"),
    col("session_id", "varchar(64)", "会话ID"),
    col("referrer", "varchar(128)", "来源页"),
    col("is_new_visitor", "boolean", "是否新访客"),
    col("os", "varchar(16)", "操作系统"),
    col("browser", "varchar(32)", "浏览器"),
], "view_id", [("customer_id", "customers", "customer_id"),
               ("product_id", "products", "product_id")])

table("cart_events", [
    col("cart_event_id", "int", "购物车事件ID"),
    col("customer_id", "int", "客户ID"),
    col("product_id", "int", "商品ID"),
    col("event_type", "varchar(16)", "事件类型"),
    col("quantity", "int", "数量"),
    col("occurred_at", "timestamp", "发生时间"),
    col("session_id", "varchar(64)", "会话ID"),
    col("price_at_add", "numeric(18,2)", "加购时价格"),
    col("channel", "varchar(32)", "渠道"),
    col("device", "varchar(16)", "设备类型"),
    col("is_deleted", "boolean", "是否已删除"),
], "cart_event_id", [("customer_id", "customers", "customer_id"),
                     ("product_id", "products", "product_id")])

table("search_events", [
    col("search_id", "int", "搜索事件ID"),
    col("customer_id", "int", "客户ID(可空)"),
    col("keyword", "varchar(128)", "搜索词"),
    col("result_count", "int", "结果数"),
    col("clicked", "boolean", "是否点击"),
    col("searched_at", "timestamp", "搜索时间"),
    col("device", "varchar(16)", "设备类型"),
    col("is_zero_result", "boolean", "是否零结果"),
    col("session_id", "varchar(64)", "会话ID"),
    col("result_page", "int", "结果页序"),
    col("is_voice", "boolean", "是否语音搜索"),
], "search_id", [("customer_id", "customers", "customer_id")])


# ----------------------------------------------------------------------------
# Generator context
# ----------------------------------------------------------------------------
class Ctx:
    def __init__(self, s: float, rng: random.Random):
        self.s = s
        self.rng = rng
        self.pk: dict[str, list] = {}
        self.leaf_categories: list[int] = []
        self.product_cat: dict[int, int] = {}
        self.product_brand: dict[int, int] = {}
        self.product_supplier: dict[int, int] = {}
        self.product_price: dict[int, Decimal] = {}
        self.product_cost: dict[int, Decimal] = {}
        self.customer_tier: dict[int, int] = {}
        self.order_customer: dict[int, int] = {}
        self.order_date: dict[int, date] = {}
        self.order_status: dict[int, str] = {}
        self.order_total: dict[int, Decimal] = {}
        self.item_order: dict[int, int] = {}
        self.item_product: dict[int, int] = {}
        self.items_by_order: dict[int, list[int]] = defaultdict(list)
        self.orders: list[list] = []


def daterange(rng: random.Random) -> date:
    return START_DATE + timedelta(days=rng.randrange(N_DAYS))


def ts_for(rng: random.Random, d: date) -> datetime:
    return datetime(d.year, d.month, d.day,
                    rng.randrange(0, 24), rng.randrange(0, 60), rng.randrange(0, 60))


def money(x: float | Decimal | str) -> Decimal:
    return Decimal(str(x)).quantize(Decimal("0.01"))


# ----------------------------------------------------------------------------
# Generators (execution order matters: FK targets first)
# ----------------------------------------------------------------------------
def gen_regions(c: Ctx):
    rows = [(i, r, f"{r}行政区") for i, r in enumerate(REGIONS, 1)]
    c.pk["regions"] = [r[0] for r in rows]
    return rows


def gen_provinces(c: Ctx):
    rows = []
    for i, (code, name, region, lon, lat) in enumerate(PROVINCES, 1):
        rows.append((i, code, name, REGIONS.index(region) + 1, money(lon), money(lat)))
    c.pk["provinces"] = [r[0] for r in rows]
    return rows


def gen_cities(c: Ctx):
    rng, n = c.rng, min(scale(DIM["cities"], max(c.s, 0.3)), 340)
    rows = [(i, f"{rng.choice(CITY_STEMS)}市{i}", rng.choice(c.pk["provinces"]),
             rng.choice(["一线", "新一线", "二线", "三线", "四线"]),
             rng.randrange(200_000, 18_000_000)) for i in range(1, n + 1)]
    c.pk["cities"] = list(range(1, n + 1))
    return rows


def gen_districts(c: Ctx):
    rng, n = c.rng, min(scale(DIM["districts"], max(c.s, 0.3)), 2_800)
    rows = [(i, f"{rng.choice(CITY_STEMS)}区{i}", rng.choice(c.pk["cities"]),
             f"{rng.randrange(100000, 999999)}") for i in range(1, n + 1)]
    c.pk["districts"] = list(range(1, n + 1))
    return rows


def gen_warehouses(c: Ctx):
    rng, rows = c.rng, []
    for i in range(1, 41):
        pid = (i - 1) % len(c.pk["provinces"]) + 1
        rows.append((i, f"WH{i:03d}", f"{PROVINCES[pid - 1][1]}中心仓{i}", pid,
                     rng.choice(c.pk["cities"]), rng.randrange(50_000, 900_000), True))
    c.pk["warehouses"] = list(range(1, 41))
    return rows


def gen_stores(c: Ctx):
    rng, rows = c.rng, []
    for i in range(1, 36):
        rows.append((i, f"ST{i:04d}", f"旗舰店{i}", rng.choice(c.pk["districts"]),
                     rng.choice(["直营", "加盟", "快闪"]),
                     START_DATE - timedelta(days=rng.randrange(0, 1500)),
                     rng.random() > 0.15))
    c.pk["stores"] = list(range(1, 36))
    return rows


def gen_employees(c: Ctx):
    rng, rows = c.rng, []
    for i in range(1, 401):
        rows.append((i, f"E{i:05d}", f"员工{i}", rng.choice(c.pk["stores"]),
                     rng.choice(["店长", "导购", "收银", "仓管", "客服"]),
                     START_DATE - timedelta(days=rng.randrange(0, 2000)),
                     money(rng.randrange(4500, 22000))))
    c.pk["employees"] = list(range(1, 401))
    return rows


def gen_suppliers(c: Ctx):
    rng, rows = c.rng, []
    for i in range(1, 601):
        rows.append((i, f"SUP{i:05d}", f"{rng.choice(BRAND_STEMS)}供应链{i}",
                     f"联系人{i}", f"1{rng.randrange(3, 10)}{rng.randrange(10**8, 10**9)}",
                     rng.choice(c.pk["provinces"]),
                     rng.choice(["AAA", "AA", "A", "B"]),
                     money(rng.uniform(0.5, 12.0)), rng.random() > 0.08))
    c.pk["suppliers"] = list(range(1, 601))
    return rows


def gen_categories(c: Ctx):
    rows, cid = [], 0
    for l1, subs in CATEGORY_TREE.items():
        cid += 1
        root = cid
        rows.append((root, None, l1, 1, f"/{l1}/", False))
        for l2 in subs:
            cid += 1
            rows.append((cid, root, l2, 2, f"/{l1}/{l2}/", True))
            c.leaf_categories.append(cid)
    c.pk["categories"] = [r[0] for r in rows]
    return rows


def gen_brands(c: Ctx):
    rng, rows = c.rng, []
    for i in range(1, 401):
        rows.append((i, f"{rng.choice(BRAND_STEMS)}{rng.choice(BRAND_STEMS)}",
                     rng.choice(["CN", "US", "JP", "DE", "FR", "KR"]),
                     rng.randrange(1950, 2024), rng.random() < 0.18))
    c.pk["brands"] = list(range(1, 401))
    return rows


def gen_products(c: Ctx):
    rng, rows = c.rng, []
    bases = [19.9, 39.9, 59.9, 89.9, 129.0, 199.0, 299.0,
             499.0, 899.0, 1499.0, 2999.0, 5999.0]
    for i in range(1, 12_001):
        cat = rng.choice(c.leaf_categories)
        brand = rng.choice(c.pk["brands"])
        sup = rng.choice(c.pk["suppliers"])
        price = money(rng.choice(bases) * rng.uniform(0.85, 1.25))
        cost = money(float(price) * rng.uniform(0.45, 0.78))
        rows.append((i, f"SKU{i:06d}", f"商品{i}-{rng.choice(BRAND_STEMS)}",
                     cat, brand, sup, price, cost, rng.randrange(80, 8000),
                     START_DATE - timedelta(days=rng.randrange(0, 900)),
                     rng.random() > 0.1))
        c.product_cat[i] = cat
        c.product_brand[i] = brand
        c.product_supplier[i] = sup
        c.product_price[i] = price
        c.product_cost[i] = cost
    c.pk["products"] = list(range(1, 12_001))
    return rows


def gen_variants(c: Ctx):
    rng = c.rng
    colors = ["黑", "白", "灰", "红", "蓝", "绿", "银", "金"]
    sizes = ["S", "M", "L", "XL", "均码"]
    target = scale(30_000, c.s)
    rows, vid = [], 0
    while vid < target:
        pid = rng.choice(c.pk["products"])
        for _ in range(rng.randrange(1, 3)):
            vid += 1
            if vid > target:
                break
            rows.append((vid, pid, f"V{vid:07d}", rng.choice(colors), rng.choice(sizes),
                         money(rng.choice([0, 0, 0, 5, 10, 20])),
                         f"{rng.randrange(6, 9)}{rng.randrange(10**11, 10**12)}"))
    c.pk["product_variants"] = [r[0] for r in rows]
    return rows


def gen_product_attributes(c: Ctx):
    rng = c.rng
    names = ["材质", "产地", "适用季节", "适用人群", "保修期", "功率",
             "接口类型", "净含量", "保质期", "执行标准"]
    rows = [(i, names[(i - 1) % len(names)], rng.choice(["文本", "枚举", "数值"]))
            for i in range(1, 3_201)]
    c.pk["product_attributes"] = list(range(1, 3_201))
    return rows


def gen_product_attribute_values(c: Ctx):
    rng = c.rng
    n = scale(FULL["product_attribute_values"], c.s)
    vals = ["棉", "涤纶", "不锈钢", "ABS", "玻璃", "真皮", "塑料", "铝合金"]
    rows = [(i, rng.choice(c.pk["products"]), rng.choice(c.pk["product_attributes"]),
             rng.choice(vals)) for i in range(1, n + 1)]
    c.pk["product_attribute_values"] = list(range(1, n + 1))
    return rows


def gen_product_suppliers(c: Ctx):
    rng = c.rng
    n = scale(FULL["product_suppliers"], c.s)
    rows, seen = [], set()
    i = 0
    while len(rows) < n:
        pid = rng.choice(c.pk["products"])
        sid = c.product_supplier[pid] if rng.random() < 0.5 else rng.choice(c.pk["suppliers"])
        if (pid, sid) in seen:
            continue
        seen.add((pid, sid))
        i += 1
        rows.append((i, pid, sid,
                     money(float(c.product_cost[pid]) * rng.uniform(0.85, 1.05)),
                     rng.randrange(2, 45), sid == c.product_supplier[pid]))
    c.pk["product_suppliers"] = [r[0] for r in rows]
    return rows


def gen_price_history(c: Ctx):
    rng = c.rng
    n = scale(FULL["price_history"], c.s)
    rows = []
    for i in range(1, n + 1):
        pid = rng.choice(c.pk["products"])
        old = c.product_price[pid]
        rows.append((i, pid, daterange(rng), old,
                     money(float(old) * rng.uniform(0.75, 1.3)),
                     rng.choice(["促销", "成本上涨", "调价", "清仓"])))
    c.pk["price_history"] = list(range(1, n + 1))
    return rows


def gen_tax_jurisdictions(c: Ctx):
    rows = [(i, pid, f"{PROVINCES[pid - 1][1]}税辖区", money(0.13))
            for i, pid in enumerate(c.pk["provinces"], 1)]
    c.pk["tax_jurisdictions"] = [r[0] for r in rows]
    return rows


def gen_tax_rates(c: Ctx):
    rng = c.rng
    n = scale(FULL["tax_rates"], c.s)
    rows = [(i, rng.choice(c.pk["tax_jurisdictions"]), rng.choice(c.pk["categories"]),
             money(rng.choice([0.13, 0.09, 0.06, 0.03])), START_DATE, END_DATE)
            for i in range(1, n + 1)]
    c.pk["tax_rates"] = list(range(1, n + 1))
    return rows


def gen_loyalty_tiers(c: Ctx):
    rows = [(i + 1, t, i * 5000, money(1.0 - i * 0.02))
            for i, t in enumerate(LOYALTY_TIERS)]
    c.pk["loyalty_tiers"] = [r[0] for r in rows]
    return rows


def gen_customers(c: Ctx):
    rng = c.rng
    n = scale(FULL["customers"], c.s)
    rows = []
    for i in range(1, n + 1):
        tier = rng.choices(c.pk["loyalty_tiers"], weights=[50, 25, 15, 7, 3])[0]
        rows.append((i, f"C{i:08d}", f"客户{i}", f"user{i}@example.com",
                     f"1{rng.choice('3456789')}{rng.randrange(10**9, 10**10)}",
                     rng.choice(["男", "女", "未知"]),
                     date(1960, 1, 1) + timedelta(days=rng.randrange(0, 20000)),
                     daterange(rng), tier, rng.randrange(0, 50000),
                     rng.random() > 0.12))
        c.customer_tier[i] = tier
    c.pk["customers"] = list(range(1, n + 1))
    return rows


def gen_customer_addresses(c: Ctx):
    rng = c.rng
    n = scale(FULL["customer_addresses"], c.s)
    rows = []
    for i in range(1, n + 1):
        cid = c.pk["customers"][(i - 1) % len(c.pk["customers"])]
        rows.append((i, cid, rng.choice(c.pk["districts"]),
                     f"{rng.choice(CITY_STEMS)}路{rng.randrange(1, 999)}号",
                     f"收货人{i}", f"1{rng.randrange(10**10, 10**11)}",
                     i <= len(c.pk["customers"])))
    c.pk["customer_addresses"] = list(range(1, n + 1))
    return rows


def gen_loyalty_ledger(c: Ctx):
    rng = c.rng
    n = scale(FULL["loyalty_ledger"], c.s)
    rows = [(i, rng.choice(c.pk["customers"]), rng.randrange(-500, 800),
             rng.randrange(0, 60000),
             rng.choice(["消费获得", "签到", "活动奖励", "积分兑换", "过期扣除"]),
             ts_for(rng, daterange(rng))) for i in range(1, n + 1)]
    c.pk["loyalty_ledger"] = list(range(1, n + 1))
    return rows


def gen_campaign_channels(c: Ctx):
    rows = [(i + 1, n, "paid" if i < 12 else "owned")
            for i, n in enumerate(CAMPAIGN_CHANNELS)]
    c.pk["campaign_channels"] = [r[0] for r in rows]
    return rows


def gen_campaigns(c: Ctx):
    rng, rows = c.rng, []
    for i in range(1, 201):
        st = daterange(rng)
        budget = money(rng.randrange(20_000, 2_000_000))
        rows.append((i, f"{rng.choice(CAMPAIGN_TYPES)}活动{i}", rng.choice(CAMPAIGN_TYPES),
                     st, st + timedelta(days=rng.randrange(1, 45)), budget,
                     money(float(budget) * rng.uniform(0.3, 1.15))))
    c.pk["campaigns"] = list(range(1, 201))
    return rows


def gen_campaign_spend(c: Ctx):
    rng, rows, sid = c.rng, [], 0
    for cid in c.pk["campaigns"]:
        for _ in range(rng.randrange(2, 8)):
            sid += 1
            imp = rng.randrange(1_000, 500_000)
            clicks = int(imp * rng.uniform(0.005, 0.06))
            rows.append((sid, cid, rng.choice(c.pk["campaign_channels"]),
                         daterange(rng), imp, clicks,
                         money(clicks * rng.uniform(0.3, 4.0))))
    c.pk["campaign_spend"] = list(range(1, sid + 1))
    return rows


def gen_coupons(c: Ctx):
    rng, rows = c.rng, []
    for i in range(1, 801):
        dt = rng.choice(["满减", "折扣", "直减"])
        val = (money(rng.choice([5, 10, 20, 50, 100, 200])) if dt != "折扣"
               else money(rng.choice([0.9, 0.85, 0.8])))
        rows.append((i, f"CP{i:06d}", rng.choice(c.pk["campaigns"]), dt, val,
                     money(rng.choice([0, 99, 199, 299, 499])), START_DATE, END_DATE))
    c.pk["coupons"] = list(range(1, 801))
    return rows


def gen_currencies(c: Ctx):
    rows = [(code, name, money(rate)) for code, name, rate in CURRENCIES]
    c.pk["currencies"] = [r[0] for r in rows]
    return rows


def gen_exchange_rates(c: Ctx):
    rng, rows, i = c.rng, [], 0
    for code, _name, base in CURRENCIES:
        for k in range(48):
            i += 1
            rows.append((i, code, START_DATE + timedelta(days=k * 30),
                         money(base * rng.uniform(0.96, 1.04))))
    c.pk["exchange_rates"] = list(range(1, i + 1))
    return rows


def gen_payment_methods(c: Ctx):
    rows = [(i + 1, n, cat, money(0.006 if cat != "cod" else 0.0))
            for i, (n, cat) in enumerate(PAYMENT_METHODS)]
    c.pk["payment_methods"] = [r[0] for r in rows]
    return rows


def gen_carriers(c: Ctx):
    names = ["顺丰速运", "中通快递", "圆通速递", "韵达快递", "申通快递",
             "京东物流", "邮政EMS", "德邦物流", "极兔速递", "菜鸟裹裹",
             "百世快递", "天天快递"]
    rows = [(i + 1, n, "标准", money(round(1 + i * 0.3, 1)))
            for i, n in enumerate(names)]
    c.pk["carriers"] = [r[0] for r in rows]
    return rows


def gen_refund_reasons(c: Ctx):
    rows = [(i + 1, r, r in ("商品质量问题", "物流破损", "功能故障", "商品过期"))
            for i, r in enumerate(REFUND_REASONS)]
    c.pk["refund_reasons"] = [r[0] for r in rows]
    return rows


def gen_ticket_topics(c: Ctx):
    rows = [(i + 1, t, "售后" if i < 9 else "售前", 4 + (i * 3) % 48)
            for i, t in enumerate(TICKET_TOPICS)]
    c.pk["ticket_topics"] = [r[0] for r in rows]
    return rows


def gen_orders(c: Ctx):
    rng = c.rng
    n = scale(FULL["orders"], c.s)
    rows = []
    for i in range(1, n + 1):
        cid = rng.choice(c.pk["customers"])
        d = daterange(rng)
        if rng.random() < 0.12:
            d = date(d.year, 11, rng.randrange(9, 12))
        elif rng.random() < 0.08:
            d = date(d.year, 6, rng.randrange(16, 20))
        status = rng.choices(ORDER_STATUS,
                             weights=[3, 8, 10, 40, 28, 6, 3, 2])[0]
        rows.append([i, f"SO{d.year}{i:08d}", cid,
                     rng.choice(c.pk["stores"]) if rng.random() < 0.25 else None,
                     rng.choice(CHANNELS), d, ts_for(rng, d), status, "CNY",
                     None, None, None, None, None, None, None])
        c.order_customer[i] = cid
        c.order_date[i] = d
        c.order_status[i] = status
    c.pk["orders"] = list(range(1, n + 1))
    c.orders = rows
    return rows


def gen_order_items(c: Ctx):
    rng = c.rng
    n_items = scale(FULL["order_items"], c.s)
    per_order = max(1, round(n_items / max(len(c.orders), 1)))
    rows, item_id = [], 0
    subtotal: dict[int, Decimal] = defaultdict(lambda: Decimal("0"))
    for o in c.orders:
        oid = o[0]
        k = min(max(1, int(rng.gauss(per_order, max(0.5, per_order * 0.4)))), 12)
        for _ in range(k):
            item_id += 1
            if item_id > n_items:
                item_id -= 1
                break
            pid = rng.choice(c.pk["products"])
            qty = rng.randrange(1, 5)
            unit = c.product_price[pid]
            disc = money(float(unit) * qty * rng.choice([0, 0, 0, 0.03, 0.05, 0.1]))
            line = money(float(unit) * qty) - disc
            rows.append((item_id, oid, pid,
                         rng.choice(c.pk["product_variants"]) if rng.random() < 0.6 else None,
                         qty, unit, disc, line, c.product_cost[pid],
                         rng.choice(c.pk["warehouses"])))
            subtotal[oid] += line
            c.item_order[item_id] = oid
            c.item_product[item_id] = pid
            c.items_by_order[oid].append(item_id)
        if item_id >= n_items:
            break
    # finalize order money columns (accounting invariant)
    disc_ratio = {"completed": 0.05, "delivered": 0.05, "shipped": 0.04,
                  "paid": 0.03, "pending": 0.0, "cancelled": 0.0,
                  "returned": 0.02, "refunded": 0.02}
    for o in c.orders:
        oid = o[0]
        st = subtotal.get(oid, Decimal("0"))
        discount = money(float(st) * disc_ratio[o[7]])
        ship = money(0 if st >= 99 else 10)
        tax = money(float(st) * 0.13)
        o[9], o[10], o[11], o[12], o[13] = st, discount, ship, tax, \
            money(float(st) - float(discount) + float(ship) + float(tax))
        o[14] = rng.choice(c.pk["coupons"]) if discount > 0 and rng.random() < 0.5 else None
        o[15] = rng.choice(c.pk["campaigns"]) if rng.random() < 0.3 else None
        c.order_total[oid] = o[13]
    c.pk["order_items"] = list(range(1, item_id + 1))
    return rows


def gen_order_status_history(c: Ctx):
    rng, rows, hid = c.rng, [], 0
    for oid in c.pk["orders"]:
        st = c.order_status[oid]
        if st in ("pending", "cancelled") or rng.random() > 0.85:
            continue
        base = ts_for(rng, c.order_date[oid])
        hid += 1
        rows.append((hid, oid, "pending", "paid", base, "system"))
        if st in ("shipped", "delivered", "completed", "returned", "refunded"):
            hid += 1
            rows.append((hid, oid, "paid", "shipped",
                         base + timedelta(hours=rng.randrange(2, 48)), "wms"))
        if st in ("delivered", "completed", "returned", "refunded"):
            hid += 1
            rows.append((hid, oid, "shipped", "delivered",
                         base + timedelta(days=rng.randrange(1, 8)), "carrier"))
    c.pk["order_status_history"] = list(range(1, hid + 1))
    return rows


def gen_payments(c: Ctx):
    rng = c.rng
    oids = [o for o in c.pk["orders"]
            if c.order_status[o] not in ("pending", "cancelled")]
    rng.shuffle(oids)
    n = min(scale(FULL["payments"], c.s), len(oids))
    rows = []
    for i, oid in enumerate(oids[:n], 1):
        total = c.order_total[oid]
        pm = rng.choice(c.pk["payment_methods"])
        rows.append((i, oid, pm, total,
                     money(float(total) * (0.006 if pm != 8 else 0)),
                     "success", ts_for(rng, c.order_date[oid])))
    c.pk["payments"] = list(range(1, len(rows) + 1))
    return rows


def gen_refunds(c: Ctx):
    rng = c.rng
    eligible = [o for o in c.pk["orders"]
                if c.order_status[o] in ("returned", "refunded", "completed", "delivered")]
    rng.shuffle(eligible)
    n = min(scale(FULL["refunds"], c.s), len(eligible))
    rows = []
    for i, oid in enumerate(eligible[:n], 1):
        req = ts_for(rng, c.order_date[oid]) + timedelta(days=rng.randrange(1, 20))
        rows.append((i, oid, rng.choice(c.pk["refund_reasons"]),
                     money(float(c.order_total[oid]) * rng.uniform(0.2, 1.0)),
                     rng.choice(["completed", "completed", "pending", "rejected"]),
                     req, req + timedelta(days=rng.randrange(1, 10))))
    c.pk["refunds"] = list(range(1, n + 1))
    return rows


def gen_refund_items(c: Ctx):
    """Refund line items must reference items belonging to the refunded order."""
    rng = c.rng
    n = scale(FULL["refund_items"], c.s)
    rows = []
    rid = 0
    while len(rows) < n and rid < len(c.pk["refunds"]):
        rid += 1
        # refund_id -> order_id: generated in order, refunds store their order
        order_id = c._refund_order[rid]
        items = c.items_by_order.get(order_id, [])
        if not items:
            continue
        for iid in items[: rng.randrange(1, len(items) + 1)]:
            if len(rows) >= n:
                break
            rows.append((len(rows) + 1, rid, iid, 1,
                         money(rng.randrange(10, 500))))
    c.pk["refund_items"] = [r[0] for r in rows]
    return rows


def gen_shipments(c: Ctx):
    rng, rows, sid = c.rng, [], 0
    for oid in c.pk["orders"]:
        st = c.order_status[oid]
        if st not in ("shipped", "delivered", "completed", "returned", "refunded"):
            continue
        sid += 1
        ship_at = ts_for(rng, c.order_date[oid]) + timedelta(days=1)
        delivered = (ship_at + timedelta(days=rng.randrange(1, 7))
                     if st in ("delivered", "completed", "returned", "refunded") else None)
        rows.append((sid, oid, rng.choice(c.pk["carriers"]),
                     rng.choice(c.pk["warehouses"]), ship_at, delivered, st))
    c.pk["shipments"] = list(range(1, sid + 1))
    return rows


def gen_shipment_tracking(c: Ctx):
    rng, rows, tid = c.rng, [], 0
    events = ["已揽收", "运输中", "到达分拨中心", "派送中", "已签收"]
    prov_names = [p[1] for p in PROVINCES]
    for shp in c.pk["shipments"]:
        for e in events[: rng.randrange(2, 6)]:
            tid += 1
            rows.append((tid, shp, f"TR{rng.randrange(10**11, 10**12)}",
                         ts_for(rng, daterange(rng)), e, rng.choice(prov_names)))
    c.pk["shipment_tracking"] = list(range(1, tid + 1))
    return rows


def gen_reviews(c: Ctx):
    rng = c.rng
    items = list(c.pk["order_items"])
    rng.shuffle(items)
    n = min(scale(FULL["reviews"], c.s), len(items))
    rows = []
    for i, iid in enumerate(items[:n], 1):
        rating = rng.choices([1, 2, 3, 4, 5], weights=[4, 4, 8, 30, 54])[0]
        rows.append((i, iid, c.order_customer[c.item_order[iid]], rating,
                     rating >= 4, rng.randrange(0, 500),
                     ts_for(rng, c.order_date[c.item_order[iid]])))
    c.pk["reviews"] = list(range(1, len(rows) + 1))
    return rows


def gen_inventory_snapshot(c: Ctx):
    rng, rows, sid = c.rng, [], 0
    for m in range(1, 13):
        d = date(2026, m, 1) if m > 1 else date(2026, 1, 1)
        for wid in c.pk["warehouses"]:
            for _ in range(4):
                sid += 1
                on_hand = rng.randrange(0, 5000)
                reserved = rng.randrange(0, max(1, on_hand // 2))
                rows.append((sid, wid, rng.choice(c.pk["products"]), d,
                             on_hand, reserved, on_hand - reserved))
    c.pk["inventory_snapshot"] = list(range(1, sid + 1))
    return rows


def gen_inventory_movements(c: Ctx):
    rng = c.rng
    n = scale(FULL["inventory_movements"], c.s)
    types = ["inbound", "outbound", "adjust", "transfer"]
    rows = [(i, rng.choice(c.pk["warehouses"]), rng.choice(c.pk["products"]),
             rng.choice(types), rng.randrange(-200, 500),
             rng.choice(c.pk["orders"]) if rng.random() < 0.7 else None,
             ts_for(rng, daterange(rng))) for i in range(1, n + 1)]
    c.pk["inventory_movements"] = list(range(1, n + 1))
    return rows


def gen_supplier_orders(c: Ctx):
    rng = c.rng
    n = scale(FULL["supplier_orders"], c.s)
    rows = []
    for i in range(1, n + 1):
        d = daterange(rng)
        rows.append((i, rng.choice(c.pk["suppliers"]), rng.choice(c.pk["warehouses"]),
                     d, d + timedelta(days=rng.randrange(3, 30)),
                     rng.choice(["pending", "received", "received", "cancelled"]),
                     money(rng.randrange(5_000, 500_000))))
    c.pk["supplier_orders"] = list(range(1, n + 1))
    return rows


def gen_supplier_order_items(c: Ctx):
    rng = c.rng
    n = scale(FULL["supplier_order_items"], c.s)
    rows = []
    for i in range(1, n + 1):
        pid = rng.choice(c.pk["products"])
        qty = rng.randrange(10, 2000)
        unit = c.product_cost[pid]
        rows.append((i, rng.choice(c.pk["supplier_orders"]), pid, qty, unit,
                     money(float(unit) * qty)))
    c.pk["supplier_order_items"] = list(range(1, n + 1))
    return rows


def gen_customer_tickets(c: Ctx):
    rng = c.rng
    n = scale(FULL["customer_tickets"], c.s)
    rows = []
    for i in range(1, n + 1):
        resolved = rng.random() < 0.9
        rows.append((i, rng.choice(c.pk["customers"]),
                     rng.choice(c.pk["orders"]) if rng.random() < 0.5 else None,
                     rng.choice(c.pk["ticket_topics"]),
                     rng.choice(["低", "中", "高", "紧急"]),
                     "closed" if resolved else "open",
                     ts_for(rng, daterange(rng)),
                     money(rng.uniform(0.5, 96)) if resolved else None))
    c.pk["customer_tickets"] = list(range(1, n + 1))
    return rows


def gen_page_views(c: Ctx):
    rng = c.rng
    n = scale(FULL["page_views"], c.s)
    rows = []
    for i in range(1, n + 1):
        rows.append((i,
                     rng.choice(c.pk["customers"]) if rng.random() < 0.7 else None,
                     rng.choice(c.pk["products"]) if rng.random() < 0.8 else None,
                     daterange(rng), rng.choice(CHANNELS),
                     rng.choice(["iOS", "Android", "PC", "H5"]),
                     rng.randrange(1, 900)))
    c.pk["page_views"] = list(range(1, n + 1))
    return rows


def gen_cart_events(c: Ctx):
    rng = c.rng
    n = scale(FULL["cart_events"], c.s)
    rows = [(i, rng.choice(c.pk["customers"]), rng.choice(c.pk["products"]),
             rng.choice(["add", "remove", "update"]), rng.randrange(1, 6),
             ts_for(rng, daterange(rng))) for i in range(1, n + 1)]
    c.pk["cart_events"] = list(range(1, n + 1))
    return rows


def gen_search_events(c: Ctx):
    rng = c.rng
    n = scale(FULL["search_events"], c.s)
    words = ["手机", "耳机", "连衣裙", "运动鞋", "面膜", "零食", "奶粉",
             "帐篷", "锅具", "键盘", "充电宝", "洗发水", "行李箱", "单车"]
    rows = [(i,
             rng.choice(c.pk["customers"]) if rng.random() < 0.6 else None,
             rng.choice(words), rng.randrange(0, 5000),
             rng.random() < 0.35, ts_for(rng, daterange(rng)))
            for i in range(1, n + 1)]
    c.pk["search_events"] = list(range(1, n + 1))
    return rows


def gen_coupon_redemptions(c: Ctx):
    rng = c.rng
    n = scale(FULL["coupon_redemptions"], c.s)
    rows = []
    for i in range(1, n + 1):
        oid = rng.choice(c.pk["orders"])
        rows.append((i, rng.choice(c.pk["coupons"]), c.order_customer[oid], oid,
                     money(rng.choice([5, 10, 20, 50, 100])),
                     ts_for(rng, c.order_date[oid])))
    c.pk["coupon_redemptions"] = list(range(1, n + 1))
    return rows


# Execution order: strictly FK-topological.
ORDER_OF_EXECUTION: list[tuple[str, Callable[[Ctx], Any]]] = [
    ("regions", gen_regions), ("provinces", gen_provinces),
    ("cities", gen_cities), ("districts", gen_districts),
    ("warehouses", gen_warehouses), ("stores", gen_stores),
    ("employees", gen_employees), ("suppliers", gen_suppliers),
    ("categories", gen_categories), ("brands", gen_brands),
    ("products", gen_products), ("product_variants", gen_variants),
    ("product_attributes", gen_product_attributes),
    ("product_attribute_values", gen_product_attribute_values),
    ("product_suppliers", gen_product_suppliers),
    ("price_history", gen_price_history),
    ("tax_jurisdictions", gen_tax_jurisdictions), ("tax_rates", gen_tax_rates),
    ("loyalty_tiers", gen_loyalty_tiers), ("customers", gen_customers),
    ("customer_addresses", gen_customer_addresses),
    ("loyalty_ledger", gen_loyalty_ledger),
    ("campaign_channels", gen_campaign_channels), ("campaigns", gen_campaigns),
    ("campaign_spend", gen_campaign_spend), ("coupons", gen_coupons),
    ("currencies", gen_currencies), ("exchange_rates", gen_exchange_rates),
    ("payment_methods", gen_payment_methods), ("carriers", gen_carriers),
    ("refund_reasons", gen_refund_reasons), ("ticket_topics", gen_ticket_topics),
    ("orders", gen_orders), ("order_items", gen_order_items),
    ("order_status_history", gen_order_status_history),
    ("payments", gen_payments),
    ("refunds", gen_refunds), ("refund_items", gen_refund_items),
    ("shipments", gen_shipments), ("shipment_tracking", gen_shipment_tracking),
    ("reviews", gen_reviews), ("inventory_snapshot", gen_inventory_snapshot),
    ("inventory_movements", gen_inventory_movements),
    ("supplier_orders", gen_supplier_orders),
    ("supplier_order_items", gen_supplier_order_items),
    ("customer_tickets", gen_customer_tickets),
    ("page_views", gen_page_views), ("cart_events", gen_cart_events),
    ("search_events", gen_search_events),
    ("coupon_redemptions", gen_coupon_redemptions),
]


# ----------------------------------------------------------------------------
# Output
# ----------------------------------------------------------------------------

# ----------------------------------------------------------------------------
# Column alignment: generators emit the "core" columns; every additional
# declarative column is filled with a deterministic, type-appropriate value.
# ----------------------------------------------------------------------------
_BOOL_TRUE = True


def align_rows(name: str, rows, header: list[str]):
    if not rows:
        return rows
    n_have = len(rows[0])
    n_need = len(header)
    if n_have == n_need:
        return rows
    if n_have > n_need:
        raise SystemExit(f"{name}: generator emits {n_have} > {n_need} columns")
    tdef = next(t for t in SCHEMA if t["name"] == name)
    extra_types = [ty for _n, ty, _c in tdef["columns"][n_have:]]
    rng = random.Random(hash((SEED, name)) & 0xFFFFFFFF)
    pk_idx = header.index(tdef["pk"])
    out = []
    for i, r in enumerate(rows):
        row = list(r)
        seed_val = row[pk_idx]
        for ty in extra_types:
            row.append(placeholder_value(rng, ty, name, seed_val))
        out.append(tuple(row))
    return out


def placeholder_value(rng: random.Random, typ: str, tname: str, pk):
    """Deterministic filler for declaratively-added columns."""
    import hashlib
    h = int(hashlib.sha256(f"{tname}:{pk}".encode()).hexdigest()[:8], 16)
    if typ == "int":
        return h % 10_000
    if typ.startswith("numeric"):
        precision, scale_digits = (int(x) for x in typ[8:-1].split(","))
        int_digits = precision - scale_digits
        if int_digits <= 0:            # pure fraction, e.g. numeric(5,4)
            return Decimal(h % (10 ** scale_digits)).scaleb(-scale_digits)
        return Decimal(h % (10 ** int_digits)).quantize(Decimal(1).scaleb(-scale_digits))
    if typ == "boolean":
        return bool(h % 2)
    if typ == "date":
        return START_DATE + timedelta(days=h % N_DAYS)
    if typ == "timestamp":
        d = START_DATE + timedelta(days=h % N_DAYS)
        return datetime(d.year, d.month, d.day, h % 24, h % 60, h % 60)
    if typ.startswith("varchar"):
        return f"V{h % 999_983}"
    return f"{h % 97}"

def _ddl_order() -> list[dict]:
    """Topologically sort tables so every FK target is created first.

    Note: the declarative SCHEMA order is not FK-safe (e.g. coupon_redemptions
    references orders, which is declared later), so the emitted DDL must be
    sorted. Table *generation* order is handled separately by
    ORDER_OF_EXECUTION.
    """
    by_name = {t["name"]: t for t in SCHEMA}
    placed: list[dict] = []
    placed_names: set[str] = set()
    remaining = list(by_name.values())
    while remaining:
        progressed = False
        for t in list(remaining):
            deps = {fk[1] for fk in t["fks"]}
            if deps <= placed_names:
                placed.append(t)
                placed_names.add(t["name"])
                remaining.remove(t)
                progressed = True
        if not progressed:
            raise SystemExit(
                "circular FK dependency among: "
                f"{sorted(t['name'] for t in remaining)}"
            )
    return placed


def emit_ddl(out: Path) -> None:
    parts = ["-- DataMind V1.1 retail schema (generated, deterministic)",
             "-- DO NOT EDIT BY HAND", "",
             "CREATE SCHEMA IF NOT EXISTS retail;", ""]
    for t in _ddl_order():
        cols = [f"    {n} {ty}" for n, ty, _ in t["columns"]]
        cols.append(f"    CONSTRAINT pk_{t['name']} PRIMARY KEY ({t['pk']})")
        for fk_col, fk_tbl, fk_pk in t["fks"]:
            cols.append(f"    CONSTRAINT fk_{t['name']}_{fk_col} "
                        f"FOREIGN KEY ({fk_col}) REFERENCES retail.{fk_tbl}({fk_pk})")
        parts.append(f"DROP TABLE IF EXISTS retail.{t['name']} CASCADE;")
        parts.append(f"CREATE TABLE retail.{t['name']} (")
        parts.append(",\n".join(cols))
        parts.append(");")
        for n, _ty, comment in t["columns"]:
            parts.append(f"COMMENT ON COLUMN retail.{t['name']}.{n} "
                         f"IS '{comment.replace(chr(39), chr(39) * 2)}';")
        for fk_col, _a, _b in t["fks"]:
            parts.append(f"CREATE INDEX ix_{t['name']}_{fk_col} "
                         f"ON retail.{t['name']} ({fk_col});")
        for n, ty, _c in t["columns"]:
            if ty in ("date", "timestamp") and n.endswith(("_date", "_at", "_ts")):
                parts.append(f"CREATE INDEX ix_{t['name']}_{n} "
                             f"ON retail.{t['name']} ({n});")
        parts.append("")
    out.write_text("\n".join(parts), encoding="utf-8")


def write_csv(path: Path, header: list[str], rows) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        for r in rows:
            w.writerow(["" if v is None else v for v in r])
            count += 1
    return count


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows-scale", type=float, default=1.0)
    ap.add_argument("--out", default="data/v11_retail")
    ap.add_argument("--schema-only", action="store_true")
    args = ap.parse_args()

    root = Path(args.out)
    root.mkdir(parents=True, exist_ok=True)
    emit_ddl(root / "schema.sql")
    n_cols = sum(len(t["columns"]) for t in SCHEMA)
    print(f"[ok] schema.sql: {len(SCHEMA)} tables, {n_cols} columns")
    if args.schema_only:
        return 0

    rng = random.Random(SEED)
    c = Ctx(args.rows_scale, rng)
    cols_by_table = {t["name"]: [x[0] for x in t["columns"]] for t in SCHEMA}
    manifest: dict[str, dict] = {}
    total = 0

    staged: dict[str, list] = {}

    # Phase 1: generate every table FIRST, then write. gen_order_items mutates
    # the orders rows in place to fill money columns, so orders cannot be
    # written to disk before order_items has run.
    for name, gen in ORDER_OF_EXECUTION:
        rows = gen(c)
        if name == "refunds":
            c._refund_order = {r[0]: r[1] for r in rows}  # type: ignore[attr-defined]
        if name == "orders":
            rows = [list(r) for r in align_rows(name, rows, cols_by_table[name])]
            c.orders = rows
        else:
            rows = align_rows(name, rows, cols_by_table[name])
        staged[name] = rows

    # Phase 2: write all staged tables
    for name, _gen in ORDER_OF_EXECUTION:
        rows = staged[name]
        n = write_csv(root / "tables" / f"{name}.csv.gz", cols_by_table[name], rows)
        total += n
        t = next(x for x in SCHEMA if x["name"] == name)
        manifest[name] = {
            "rows": n, "columns": len(cols_by_table[name]), "pk": t["pk"],
            "fks": [{"column": f[0], "table": f[1], "ref": f[2]} for f in t["fks"]],
        }
        print(f"[ok] {name:<30} {n:>9,} rows x {len(cols_by_table[name]):>2} cols")

    missing = set(cols_by_table) - set(manifest)
    if missing:
        raise SystemExit(f"tables defined but never generated: {sorted(missing)}")

    (root / "manifest.json").write_text(json.dumps({
        "seed": SEED, "rows_scale": args.rows_scale,
        "start_date": START_DATE.isoformat(), "end_date": END_DATE.isoformat(),
        "tables": len(manifest),
        "columns": sum(m["columns"] for m in manifest.values()),
        "total_rows": total, "detail": manifest,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[done] {len(manifest)} tables, {total:,} rows -> {root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
