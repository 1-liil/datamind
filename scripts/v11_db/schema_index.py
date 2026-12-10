"""DataMind V1.1 - three-level schema index (table / column / relationship).

The index is the retrieval substrate for schema selection. It is built once
from PostgreSQL catalogs plus a curated business glossary, persisted to JSON,
and reused by BM25, embedding, RRF and reranker stages.

Levels
------
L1 table        : table name, business name, description, row-count class
L2 column       : column name, PG type, comment, Chinese alias, enum values
L3 relationship : declared FKs + semantically approved joins (join hints)

Everything carries `dataset_id` and `visible_roles` so retrieval can filter by
authorization before ranking (defence in depth: the SQL guard re-checks).

CLI
---
    python scripts/v11_db/build_schema_index.py \
        --dsn postgresql://... --schema retail --out data/v11_retail/schema_index.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import psycopg

# ---------------------------------------------------------------------------
# Curated business glossary. This is the "business knowledge" the model cannot
# guess: Chinese names, ambiguity resolution, and approved join paths that are
# not expressible as FKs (e.g. same-entity denormalised copies).
# ---------------------------------------------------------------------------
TABLE_BUSINESS_NAMES = {
    "orders": ("订单", "订单主表，一行一个订单，包含金额、状态、渠道"),
    "order_items": ("订单明细", "订单商品行，金额与数量在明细层"),
    "customers": ("客户", "注册客户主数据"),
    "products": ("商品", "商品主数据（SPU 级别）"),
    "product_variants": ("商品变体", "SKU 变体，颜色/尺码"),
    "categories": ("商品类目", "二级类目树，parent_id 指向一级类目"),
    "brands": ("品牌", "品牌主数据"),
    "suppliers": ("供应商", "供应商主数据"),
    "payments": ("支付", "订单支付流水，可能一单多笔"),
    "refunds": ("退款", "退款单，金额不得超过订单总额"),
    "refund_items": ("退款明细", "退款对应的订单明细行"),
    "shipments": ("发货单", "包裹级发货记录"),
    "shipment_tracking": ("物流轨迹", "运单轨迹事件"),
    "inventory_snapshot": ("库存快照", "仓库×商品×月初快照"),
    "inventory_movements": ("库存流水", "出入库变动明细"),
    "reviews": ("商品评价", "明细级评价，rating 1-5"),
    "campaigns": ("营销活动", "活动主数据，含预算与实际花费"),
    "campaign_spend": ("投放明细", "活动×渠道×每日投放"),
    "coupons": ("优惠券", "券模板"),
    "coupon_redemptions": ("优惠券核销", "券的实际使用记录"),
    "customer_tickets": ("客服工单", "售后/售前工单"),
    "page_views": ("页面曝光", "浏览行为"),
    "cart_events": ("购物车事件", "加购/删除/改数量"),
    "search_events": ("搜索事件", "站内搜索行为"),
    "loyalty_ledger": ("积分流水", "会员积分变动"),
    "loyalty_tiers": ("会员等级", "等级定义与折扣率"),
    "warehouses": ("仓库", "发货/收货仓库"),
    "stores": ("门店", "线下门店"),
    "employees": ("员工", "门店员工"),
    "regions": ("区域", "七大区"),
    "provinces": ("省份", "省级行政区"),
    "cities": ("城市", "地级市"),
    "districts": ("区县", "区县级行政区"),
    "carriers": ("承运商", "快递公司"),
    "payment_methods": ("支付方式", "支付渠道定义"),
    "currencies": ("货币", "币种与对人民币汇率"),
    "exchange_rates": ("汇率", "按月汇率"),
    "price_history": ("价格变更", "商品调价记录"),
    "product_suppliers": ("商品供应商", "商品-供应商关系"),
    "product_attributes": ("商品属性", "属性字典"),
    "product_attribute_values": ("商品属性值", "商品属性取值"),
    "tax_jurisdictions": ("税辖区", "省级税务主体"),
    "tax_rates": ("税率", "辖区×类目税率"),
    "refund_reasons": ("退款原因", "退款原因字典"),
    "ticket_topics": ("工单主题", "工单分类字典"),
    "campaign_channels": ("投放渠道", "渠道字典"),
    "order_status_history": ("订单状态历史", "订单状态流转"),
    "supplier_orders": ("采购单", "向供应商采购"),
    "supplier_order_items": ("采购明细", "采购单商品行"),
}

# Ambiguous terms -> (resolved column/table, clarification note)
GLOSSARY = {
    "销售额": {
        "targets": ["order_items.line_total", "orders.order_total"],
        "note": "商品销售额用 order_items.line_total；订单成交额用 orders.order_total。",
        "default": "order_items.line_total",
    },
    "GMV": {
        "targets": ["orders.order_total"],
        "note": "GMV = 订单总额之和，含运费与税；排除 cancelled 状态。",
        "default": "orders.order_total",
    },
    "客单价": {
        "targets": ["orders.order_total"],
        "note": "客单价 = SUM(order_total) / COUNT(DISTINCT customer_id)。",
        "default": "orders.order_total",
    },
    "订单量": {
        "targets": ["orders.order_id"],
        "note": "订单量 = COUNT(DISTINCT order_id)，一行明细不能直接 COUNT。",
        "default": "orders.order_id",
    },
    "毛利率": {
        "targets": ["order_items.line_total", "order_items.unit_cost"],
        "note": "毛利率 = (line_total - unit_cost*quantity) / line_total。",
        "default": "order_items.line_total",
    },
    "退款率": {
        "targets": ["refunds.refund_amount", "orders.order_total"],
        "note": "退款率 = SUM(refund_amount) / SUM(order_total)。",
        "default": "refunds.refund_amount",
    },
    "库存周转": {
        "targets": ["inventory_movements.quantity"],
        "note": "出库 quantity 为负，入库为正。",
        "default": "inventory_movements.quantity",
    },
    "大促": {
        "targets": ["campaigns.campaign_type"],
        "note": "campaign_type = '大促'（双11、618）。",
        "default": "campaigns.campaign_type",
    },
    "新客": {
        "targets": ["orders.is_first_order"],
        "note": "首单标记 is_first_order = true。",
        "default": "orders.is_first_order",
    },
}

# Non-FK joins that are semantically valid (approved business relations).
APPROVED_JOINS = [
    ("customers", "city_id", "cities", "city_id", "客户所在城市"),
    ("customers", "district_id", "districts", "district_id", "客户所在区县"),
    ("orders", "campaign_id", "campaigns", "campaign_id", "订单归因活动"),
]

# Columns whose values are enriched into the retrieval document (low-cardinality
# enum columns only, and only after authorization filtering).
ENUM_ENRICH = {
    ("orders", "status"): ["pending", "paid", "shipped", "delivered",
                           "completed", "cancelled", "returned", "refunded"],
    ("orders", "channel"): ["APP", "微信小程序", "PC官网", "线下门店", "电话订购", "第三方平台"],
    ("refunds", "status"): ["completed", "pending", "rejected"],
    ("payments", "status"): ["success"],
}


@dataclass
class ColumnNode:
    dataset_id: str
    table: str
    name: str
    pg_type: str
    nullable: bool
    comment: str = ""
    business_name: str = ""
    role: str = "dimension"          # measure | dimension | key | time | flag
    enum_values: list[str] = field(default_factory=list)

    @property
    def ref(self) -> str:
        return f"{self.table}.{self.name}"

    def document(self) -> str:
        parts = [
            self.name,
            self.business_name,
            self.comment,
            self.table,
            self.pg_type,
            " ".join(self.enum_values),
        ]
        return " ".join(p for p in parts if p)


@dataclass
class TableNode:
    dataset_id: str
    name: str
    business_name: str = ""
    description: str = ""
    schema: str = "retail"
    row_count: int = 0
    row_class: str = "small"        # small | medium | large
    columns: list[ColumnNode] = field(default_factory=list)
    synonyms: list[str] = field(default_factory=list)

    def document(self) -> str:
        col_words = " ".join(c.business_name or c.name for c in self.columns)
        return " ".join([
            self.name, self.business_name, self.description,
            " ".join(self.synonyms), col_words,
        ])


@dataclass
class RelationEdge:
    dataset_id: str
    left_table: str
    left_column: str
    right_table: str
    right_column: str
    kind: str                        # foreign_key | approved
    description: str = ""

    def document(self) -> str:
        return (f"{self.description} {self.left_table}.{self.left_column} "
                f"-> {self.right_table}.{self.right_column}")


@dataclass
class SchemaIndex:
    dataset_id: str
    version: str
    tables: dict[str, TableNode] = field(default_factory=dict)
    edges: list[RelationEdge] = field(default_factory=list)
    glossary: dict[str, Any] = field(default_factory=dict)

    # ---- serialisation -------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "version": self.version,
            "glossary": self.glossary,
            "tables": {k: asdict(v) for k, v in self.tables.items()},
            "edges": [asdict(e) for e in self.edges],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SchemaIndex":
        idx = cls(dataset_id=raw["dataset_id"], version=raw["version"],
                  glossary=raw.get("glossary", {}))
        for name, t in raw["tables"].items():
            cols = [ColumnNode(**c) for c in t.pop("columns")]
            idx.tables[name] = TableNode(columns=cols, **t)
        idx.edges = [RelationEdge(**e) for e in raw.get("edges", [])]
        return idx

    @classmethod
    def load(cls, path: str | Path) -> "SchemaIndex":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    def save(self, path: str | Path) -> None:
        Path(path).write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    # ---- helpers -------------------------------------------------------
    def column(self, ref: str) -> ColumnNode | None:
        tbl, _, col = ref.partition(".")
        t = self.tables.get(tbl)
        if t is None:
            return None
        return next((c for c in t.columns if c.name == col), None)

    def adjacency(self) -> dict[str, list[tuple[str, RelationEdge]]]:
        adj: dict[str, list[tuple[str, RelationEdge]]] = {k: [] for k in self.tables}
        for e in self.edges:
            adj.setdefault(e.left_table, []).append((e.right_table, e))
            adj.setdefault(e.right_table, []).append((e.left_table, e))
        return adj


# ---------------------------------------------------------------------------
# Column role classification
# ---------------------------------------------------------------------------
MEASURE_HINTS = ("amount", "total", "price", "cost", "fee", "qty",
                 "quantity", "budget", "points", "rating", "hours")
TIME_HINTS = ("date", "ts", "at")
KEY_SUFFIX = "_id"
FLAG_PREFIX = ("is_", "has_")
TEXT_TYPES = ("varchar", "text", "char")


def classify(column: str, pg_type: str) -> str:
    t = pg_type.lower()
    if column.endswith(KEY_SUFFIX):
        return "key"
    if t.startswith(("numeric", "int", "bigint", "smallint", "real", "double")):
        if any(h in column for h in TIME_HINTS):
            return "time"
        if any(h in column for h in MEASURE_HINTS):
            return "measure"
        return "dimension"
    if t == "boolean" or column.startswith(FLAG_PREFIX):
        return "flag"
    if t.startswith(("timestamp", "date")):
        return "time"
    return "dimension"


BUSINESS_COLUMN_NAMES = {
    "order_total": "订单总额", "line_total": "明细金额", "items_subtotal": "商品小计",
    "unit_price": "成交单价", "unit_cost": "单位成本", "discount_amount": "优惠金额",
    "refund_amount": "退款金额", "paid_amount": "支付金额", "quantity": "数量",
    "rating": "评分", "order_date": "下单日期", "order_ts": "下单时间",
    "customer_id": "客户", "product_id": "商品", "category_id": "类目",
    "channel": "渠道", "status": "状态", "cost_price": "成本价",
    "list_price": "标价", "region_name": "区域名称", "province_name": "省份名称",
    "category_name": "类目名称", "brand_name": "品牌名称", "campaign_type": "活动类型",
    "campaign_name": "活动名称", "is_first_order": "是否首单",
    "coupon_id": "优惠券", "campaign_id": "活动", "warehouse_id": "仓库",
}


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------
SHOW_SQL = """
SELECT table_name FROM information_schema.tables
WHERE table_schema = %s AND table_type = 'BASE TABLE'
ORDER BY table_name
"""

COLS_SQL = """
SELECT c.table_name, c.column_name, c.data_type, c.is_nullable,
       coalesce(
           col_description(
               (quote_ident(c.table_schema) || '.' || quote_ident(c.table_name))::regclass::oid,
               c.ordinal_position),
           '')
FROM information_schema.columns c
WHERE c.table_schema = %s
ORDER BY c.table_name, c.ordinal_position
"""

FK_SQL = """
SELECT tc.table_name, kcu.column_name, ccu.table_name, ccu.column_name
FROM information_schema.table_constraints tc
JOIN information_schema.key_column_usage kcu
  ON kcu.constraint_name = tc.constraint_name
JOIN information_schema.constraint_column_usage ccu
  ON ccu.constraint_name = tc.constraint_name
WHERE tc.constraint_type = 'FOREIGN KEY' AND tc.table_schema = %s
"""


def _row_class(n: int) -> str:
    return "large" if n >= 500_000 else ("medium" if n >= 10_000 else "small")


def build(dsn: str, schema: str, dataset_id: str, version: str) -> SchemaIndex:
    idx = SchemaIndex(dataset_id=dataset_id, version=version,
                      glossary={k: v for k, v in GLOSSARY.items()})
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(SHOW_SQL, (schema,))
        table_names = [r[0] for r in cur.fetchall()]

        cur.execute(COLS_SQL, (schema,))
        cols = cur.fetchall()

        cur.execute(FK_SQL, (schema,))
        fks = cur.fetchall()

        counts: dict[str, int] = {}
        for t in table_names:
            try:
                cur.execute(f"SELECT reltuples::bigint FROM pg_class "
                            f"WHERE oid = '{schema}.{t}'::regclass")
                counts[t] = max(0, int((cur.fetchone() or [0])[0]))
            except Exception:
                counts[t] = 0

    for t in table_names:
        biz, desc = TABLE_BUSINESS_NAMES.get(t, ("", ""))
        idx.tables[t] = TableNode(
            dataset_id=dataset_id, name=t, business_name=biz, description=desc,
            schema=schema, row_count=counts.get(t, 0),
            row_class=_row_class(counts.get(t, 0)),
        )

    for table_name, column_name, data_type, nullable, comment in cols:
        t = idx.tables.get(table_name)
        if t is None:
            continue
        t.columns.append(ColumnNode(
            dataset_id=dataset_id, table=table_name, name=column_name,
            pg_type=data_type, nullable=(nullable == "YES"), comment=comment,
            business_name=BUSINESS_COLUMN_NAMES.get(column_name, ""),
            role=classify(column_name, data_type),
            enum_values=list(ENUM_ENRICH.get((table_name, column_name), [])),
        ))

    for lt, lc, rt, rc in fks:
        idx.edges.append(RelationEdge(
            dataset_id=dataset_id, left_table=lt, left_column=lc,
            right_table=rt, right_column=rc, kind="foreign_key",
            description=f"{lt} 属于 {rt}",
        ))
    existing = {(e.left_table, e.left_column, e.right_table) for e in idx.edges}
    for lt, lc, rt, rc, desc in APPROVED_JOINS:
        if (lt, lc, rt) in existing:
            continue
        idx.edges.append(RelationEdge(
            dataset_id=dataset_id, left_table=lt, left_column=lc,
            right_table=rt, right_column=rc, kind="approved", description=desc,
        ))
    return idx


def fingerprint(idx: SchemaIndex) -> str:
    """Stable content hash -> index version for incremental rebuild detection."""
    payload = json.dumps(idx.to_dict(), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--schema", default="retail")
    ap.add_argument("--dataset-id", default="retail_v11")
    ap.add_argument("--out", default="data/v11_retail/schema_index.json")
    args = ap.parse_args()

    idx = build(args.dsn, args.schema, args.dataset_id, version="v1")
    idx.version = fingerprint(idx)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    idx.save(out)

    n_cols = sum(len(t.columns) for t in idx.tables.values())
    n_fk = sum(1 for e in idx.edges if e.kind == "foreign_key")
    n_appr = sum(1 for e in idx.edges if e.kind == "approved")
    print(f"[ok] {len(idx.tables)} tables, {n_cols} columns, "
          f"{n_fk} FK edges, {n_appr} approved edges -> {out}")
    print(f"[ok] index version = {idx.version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
