"""Rebuild the demo dataset that the agent eval scripts depend on.

The `analytics` schema and the `dataset` table are currently empty, so the
existing eval scripts (which hardcode a DATASET_ID) cannot run. The CSV and its
ground truth are intact, so only the database objects need recreating.

This script mirrors the rules in `app/api/routes/datasets.py` exactly:
  * table name is `ds_<dataset.id.hex>` in schema `analytics`
  * column names must match [A-Za-z_][A-Za-z0-9_]{0,62}
  * import fails if a table of that name already exists

It does NOT re-derive the data: the CSV is regenerated deterministically from
SEED=20261111 only when missing.

Usage:
    python -m evals.rebuild_demo_dataset            # build if absent
    python -m evals.rebuild_demo_dataset --force    # drop and rebuild
"""

from __future__ import annotations

import argparse
import re
import uuid
from pathlib import Path

import pandas as pd
from sqlalchemy import text
from sqlmodel import Session, select

from app.core.db import engine
from app.models import Dataset, User

DATA_DIR = Path(__file__).resolve().parent / "data"
CSV_PATH = DATA_DIR / "sales_demo_2026.csv"


def ensure_csv() -> None:
    if CSV_PATH.exists():
        return
    import evals.generate_sales_demo as gen  # noqa: F401  (module runs on import)

    if not CSV_PATH.exists():
        raise SystemExit(f"failed to regenerate {CSV_PATH}")


def find_or_create_user(session: Session) -> User:
    user = session.exec(select(User)).first()
    if user is not None:
        return user
    raise SystemExit(
        "no user exists in the app database; create one first "
        "(the dataset needs an owner_id)"
    )


def drop_existing(session: Session, dataset: Dataset) -> None:
    table = f"ds_{dataset.id.hex}"
    session.exec(text(f'DROP TABLE IF EXISTS analytics."{table}"'))
    session.delete(dataset)
    session.commit()


def build(session: Session, force: bool) -> Dataset:
    df = pd.read_csv(CSV_PATH)

    for column in df.columns:
        if not isinstance(column, str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]{0,62}", column
        ):
            raise SystemExit(f"invalid column name: {column!r}")
    if df.empty or len(df.columns) == 0:
        raise SystemExit("dataset has no rows or columns")
    if len(df) > 30000 or len(df.columns) > 50:
        raise SystemExit("dataset exceeds import limits")

    existing = session.exec(select(Dataset)).first()
    if existing is not None:
        if not force:
            table = f"ds_{existing.id.hex}"
            count = session.exec(
                text(f'SELECT count(*) FROM analytics."{table}"')
            ).one()[0]
            if existing.status == "ready" and count == len(df):
                print(f"dataset already ready: {existing.id} rows={count}")
                return existing
            print(
                f"dataset exists but is not usable "
                f"(status={existing.status}, rows={count}); rebuilding"
            )
        drop_existing(session, existing)

    owner = find_or_create_user(session)
    session.exec(text("CREATE SCHEMA IF NOT EXISTS analytics"))

    dataset = Dataset(
        name="sales_demo_2026",
        description="Demo sales dataset for agent evaluation",
        file_name=CSV_PATH.name,
        status="pending",
        owner_id=owner.id,
    )
    session.add(dataset)
    session.commit()
    session.refresh(dataset)

    table = f"ds_{dataset.id.hex}"
    df.to_sql(
        name=table,
        con=session.connection(),
        schema="analytics",
        if_exists="fail",
        index=False,
        chunksize=500,
    )
    dataset.status = "ready"
    session.add(dataset)
    session.commit()
    session.refresh(dataset)

    count = session.exec(text(f'SELECT count(*) FROM analytics."{table}"')).one()[0]
    print(f"built dataset {dataset.id} -> analytics.{table} rows={count}")
    return dataset


RETAIL_CSV = DATA_DIR / "external" / "online_retail_2011_09_10_sample.csv"


def build_from(session: Session, csv_path: Path, name: str, force: bool) -> Dataset:
    """Same import rules as app/api/routes/datasets.py, for any CSV."""
    df = pd.read_csv(csv_path)
    for column in df.columns:
        if not isinstance(column, str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]{0,62}", column
        ):
            raise SystemExit(f"invalid column name: {column!r}")
    if df.empty:
        raise SystemExit(f"{csv_path} has no rows")
    if len(df) > 30000 or len(df.columns) > 50:
        raise SystemExit(f"{csv_path} exceeds import limits")

    existing = session.exec(select(Dataset).where(Dataset.name == name)).first()
    if existing is not None:
        table = f"ds_{existing.id.hex}"
        try:
            count = session.exec(text(f'SELECT count(*) FROM analytics."{table}"')).one()[0]
        except Exception:
            count = -1
        if existing.status == "ready" and count == len(df) and not force:
            print(f"{name}: already ready {existing.id} rows={count}")
            return existing
        session.exec(text(f'DROP TABLE IF EXISTS analytics."{table}"'))
        session.delete(existing)
        session.commit()

    owner = find_or_create_user(session)
    session.exec(text("CREATE SCHEMA IF NOT EXISTS analytics"))
    dataset = Dataset(name=name, description=f"agent eval dataset ({name})",
                      file_name=csv_path.name, status="pending", owner_id=owner.id)
    session.add(dataset)
    session.commit()
    session.refresh(dataset)

    table = f"ds_{dataset.id.hex}"
    df.to_sql(name=table, con=session.connection(), schema="analytics",
              if_exists="fail", index=False, chunksize=500)
    dataset.status = "ready"
    session.add(dataset)
    session.commit()
    session.refresh(dataset)
    count = session.exec(text(f'SELECT count(*) FROM analytics."{table}"')).one()[0]
    print(f"{name}: built {dataset.id} -> analytics.{table} rows={count}")
    return dataset


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="drop and rebuild")
    ap.add_argument("--with-retail", action="store_true",
                    help="also import the online-retail sample (R01 questions)")
    args = ap.parse_args()

    ensure_csv()
    with Session(engine) as session:
        dataset = build(session, args.force)
        print("DATAMIND_SALES_DATASET_ID=" + str(dataset.id))
        print("  TABLE=analytics.ds_" + dataset.id.hex)
        if args.with_retail and RETAIL_CSV.exists():
            retail = build_from(session, RETAIL_CSV, "online_retail_2011_09_10", args.force)
            print("DATAMIND_RETAIL_DATASET_ID=" + str(retail.id))
            print("  TABLE=analytics.ds_" + retail.id.hex)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
