"""Create a small multi-table dataset for P0 verification.

The two existing datasets are single-table, so the multi-table code path
(JOIN / CTE / subquery / window, multi-table guard, relation discovery) has
nothing to run against. This builds a tiny star schema that mirrors the shape of
the retail dataset used in the offline ablations:

    orders (order_id PK, customer_id FK, order_date, month, region, channel,
            order_total)
    customers (customer_id PK, customer_name, city_id FK)
    cities (city_id PK, province_name)
    order_items (item_id PK, order_id FK, product_name, qty, line_total)

Rows are derived deterministically from the existing sales CSV so the numbers
tie out and no new ground truth has to be invented.

Usage:
    python -m evals.create_multitable_dataset [--force]
"""

from __future__ import annotations

import argparse
from decimal import Decimal

import pandas as pd
from sqlalchemy import text
from sqlmodel import Session, select

from app.core.db import engine
from app.models import Dataset, User

from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"
CSV_PATH = DATA_DIR / "sales_demo_2026.csv"
DATASET_NAME = "sales_multitable_smoke"


def find_owner(session: Session) -> User:
    user = session.exec(select(User)).first()
    if user is None:
        raise SystemExit("no user in the database; run app.initial_data first")
    return user


def build(session: Session, force: bool) -> Dataset:
    existing = session.exec(
        select(Dataset).where(Dataset.name == DATASET_NAME)
    ).first()
    if existing is not None:
        if not force:
            table = f"ds_{existing.id.hex}"
            try:
                n = session.exec(
                    text(f'SELECT count(*) FROM analytics."{table}"')
                ).one()[0]
                print(f"{DATASET_NAME}: already ready {existing.id} rows={n}")
                return existing
            except Exception:
                pass
        session.rollback()
        for suffix in ("_cities", "_customers", "_order_items", ""):
            try:
                session.exec(text(
                    f'DROP TABLE IF EXISTS analytics."ds_{existing.id.hex}{suffix}" CASCADE'
                ))
                session.commit()
            except Exception:
                session.rollback()
        session.delete(existing)
        session.commit()

    df = pd.read_csv(CSV_PATH)
    owner = find_owner(session)
    session.exec(text("CREATE SCHEMA IF NOT EXISTS analytics"))

    ds = Dataset(name=DATASET_NAME,
                 description="multi-table smoke dataset (orders star schema)",
                 file_name=CSV_PATH.name, status="pending", owner_id=owner.id)
    session.add(ds)
    session.commit()
    session.refresh(ds)
    base = f"ds_{ds.id.hex}"

    # -- derive the star schema from the flat CSV -------------------------
    # The flat CSV has no customer dimension, so one is derived deterministically
    # from the order id (stable across runs) rather than invented randomly.
    df = df.copy()
    df["customer_id"] = df["order_id"].map(
        lambda oid: int(str(oid).split("-")[-1]) % 800 + 1
    )
    orders = df[["order_id", "customer_id", "order_date", "month", "region",
                 "channel", "category", "sales", "profit"]].copy()
    orders = orders.groupby("order_id", as_index=False).agg({
        "customer_id": "first", "order_date": "first", "month": "first",
        "region": "first", "channel": "first", "category": "first",
        "sales": "sum", "profit": "sum",
    })
    orders["order_total"] = orders["sales"].astype(float).round(2)

    # customers: one per distinct customer, mapped onto a few cities
    cust = orders[["customer_id"]].drop_duplicates().reset_index(drop=True)
    provinces = ["华北", "华东", "华南", "西南", "华中", "东北"]
    city_rows = []
    for i, prov in enumerate(provinces, start=1):
        for j in range(1, 4):
            city_rows.append({"city_id": i * 100 + j, "province_name": prov,
                              "city_name": f"{prov}市{j}"})
    cities = pd.DataFrame(city_rows)

    cust = cust.reset_index(drop=True)
    cust["customer_name"] = [f"客户{n:05d}" for n in range(1, len(cust) + 1)]
    city_ids = list(cities["city_id"])
    cust["city_id"] = [city_ids[i % len(city_ids)] for i in range(len(cust))]

    items = df[["order_id", "product", "quantity", "unit_price", "sales"]].copy()
    items = items.reset_index(drop=True)
    items.insert(0, "item_id", range(1, len(items) + 1))
    items = items.rename(columns={"product": "product_name",
                                  "sales": "line_total"})

    tables = {
        f"{base}_cities": cities,
        f"{base}_customers": cust,
        f"{base}": orders.drop(columns=["sales", "profit"]),
        f"{base}_order_items": items,
    }

    for name, frame in tables.items():
        frame.to_sql(name=name, con=session.connection(), schema="analytics",
                     if_exists="fail", index=False, chunksize=500)

    # primary keys / foreign keys make the relations discoverable
    ddl = [
        f'ALTER TABLE analytics."{base}_cities" ADD PRIMARY KEY (city_id)',
        f'ALTER TABLE analytics."{base}_customers" ADD PRIMARY KEY (customer_id)',
        f'ALTER TABLE analytics."{base}" ADD PRIMARY KEY (order_id)',
        f'ALTER TABLE analytics."{base}_order_items" ADD PRIMARY KEY (item_id)',
        f'ALTER TABLE analytics."{base}_customers" ADD CONSTRAINT fk_{base}_city '
        f'FOREIGN KEY (city_id) REFERENCES analytics."{base}_cities"(city_id)',
        f'ALTER TABLE analytics."{base}" ADD CONSTRAINT fk_{base}_cust '
        f'FOREIGN KEY (customer_id) REFERENCES analytics."{base}_customers"(customer_id)',
        f'ALTER TABLE analytics."{base}_order_items" ADD CONSTRAINT fk_{base}_order '
        f'FOREIGN KEY (order_id) REFERENCES analytics."{base}"(order_id)',
    ]
    for stmt in ddl:
        session.exec(text(stmt))

    ds.status = "ready"
    session.add(ds)
    session.commit()
    session.refresh(ds)

    for name in tables:
        n = session.exec(text(f'SELECT count(*) FROM analytics."{name}"')).one()[0]
        print(f"  {name}: {n} rows")
    print(f"{DATASET_NAME}: built {ds.id}")
    print("DATAMIND_MULTITABLE_DATASET_ID=" + str(ds.id))
    return ds


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    with Session(engine) as session:
        build(session, args.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
