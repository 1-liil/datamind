"""Unified, request-scoped schema representation for the agent.

Why this exists: the eval harness (`scripts/v11_db/schema_index.py`) builds the
same structures from PostgreSQL catalogs and persists them to JSON. The online
agent cannot use that JSON - its datasets are created at runtime by users - so
the same dataclasses are rebuilt here from the live `analytics` schema.

Authorization is a property of construction, not of filtering afterwards: a
`DatasetSchema` is built from exactly the objects the caller is allowed to read,
and `authorized_map()` is what the SQL guard consumes. Nothing downstream can
widen it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import inspect
from sqlalchemy.engine import Connection


@dataclass(frozen=True)
class ColumnInfo:
    table: str
    name: str
    pg_type: str
    nullable: bool = True

    @property
    def ref(self) -> str:
        return f"{self.table}.{self.name}"

    def document(self) -> str:
        return f"{self.name} {self.table} {self.pg_type}"


@dataclass
class TableInfo:
    name: str
    schema: str = "analytics"
    columns: list[ColumnInfo] = field(default_factory=list)
    primary_key: list[str] = field(default_factory=list)

    def column_names(self) -> list[str]:
        return [c.name for c in self.columns]

    def document(self) -> str:
        cols = " ".join(c.document() for c in self.columns)
        return f"{self.name} {cols}"

    def ddl(self) -> str:
        lines = [f"  {c.name} {c.pg_type}" + ("" if c.nullable else " NOT NULL")
                 for c in self.columns]
        return f"TABLE {self.schema}.{self.name} (\n" + ",\n".join(lines) + "\n)"

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "schema": self.schema,
            "columns": [
                {"name": c.name, "type": c.pg_type, "nullable": c.nullable}
                for c in self.columns
            ],
            "primary_key": list(self.primary_key),
        }


@dataclass
class RelationInfo:
    """A joinable key pair between two tables in the same dataset."""

    left_table: str
    left_column: str
    right_table: str
    right_column: str
    kind: str = "foreign_key"      # foreign_key | name_match
    description: str = ""

    def document(self) -> str:
        return (f"{self.left_table}.{self.left_column} = "
                f"{self.right_table}.{self.right_column}")


@dataclass
class DatasetSchema:
    """Everything the agent may see about one dataset, and nothing more."""

    dataset_id: str
    tables: dict[str, TableInfo] = field(default_factory=dict)
    relations: list[RelationInfo] = field(default_factory=list)

    # ---- authorization -------------------------------------------------
    def authorized_map(self) -> dict[str, set[str]]:
        """{table: {column}} - the exact shape the SQL guard expects."""
        return {name: set(t.column_names()) for name, t in self.tables.items()}

    def table_names(self) -> list[str]:
        return list(self.tables)

    # ---- rendering -----------------------------------------------------
    def full_ddl(self) -> str:
        """Complete DDL for the default 'full schema' strategy."""
        parts = [t.ddl() for t in self.tables.values()]
        if self.relations:
            rels = "\n".join(f"  {r.document()}" for r in self.relations)
            parts.append("RELATIONS (join on these):\n" + rels)
        return "\n".join(parts)

    def as_dict(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "tables": [t.as_dict() for t in self.tables.values()],
            "relations": [
                {"left": f"{r.left_table}.{r.left_column}",
                 "right": f"{r.right_table}.{r.right_column}",
                 "kind": r.kind}
                for r in self.relations
            ],
        }

    def column_lookup(self) -> dict[str, set[str]]:
        """Lower-cased column name -> tables that own it (for repair hints)."""
        out: dict[str, set[str]] = {}
        for table in self.tables.values():
            for col in table.columns:
                out.setdefault(col.name.lower(), set()).add(table.name)
        return out


# ---------------------------------------------------------------------------
# build from the live database
# ---------------------------------------------------------------------------
def _infer_relations(tables: dict[str, TableInfo]) -> list[RelationInfo]:
    """Derive joinable edges from `<x>_id` conventions.

    Only keys that exist on BOTH sides are emitted. This is deliberately
    conservative: a wrong edge would let the planner build an invalid JOIN,
    which is worse than omitting a real one.
    """
    by_name: dict[str, list[tuple[str, str]]] = {}
    for table in tables.values():
        for col in table.columns:
            by_name.setdefault(col.name.lower(), []).append((table.name, col.name))

    edges: list[RelationInfo] = []
    seen: set[tuple[str, str, str, str]] = set()

    for table in tables.values():
        for col in table.columns:
            key = col.name.lower()
            if not key.endswith("_id") or key == "id":
                continue
            target_stem = key[:-3]
            # `city_id` -> table `city` or `cities`
            candidates = {target_stem, target_stem + "s", target_stem + "es"}
            for other_name, other in tables.items():
                if other_name == table.name:
                    continue
                stem_ok = (other_name.lower() in candidates
                           or other_name.lower().endswith(target_stem))
                if not stem_ok:
                    continue
                if key not in {c.name.lower() for c in other.columns}:
                    continue
                sig = (table.name, col.name, other_name, key)
                if sig in seen:
                    continue
                seen.add(sig)
                edges.append(RelationInfo(
                    left_table=table.name, left_column=col.name,
                    right_table=other_name, right_column=key,
                    kind="name_match",
                    description=f"{table.name}.{col.name} references {other_name}",
                ))
            # also allow same-named keys across tables (e.g. order_id on items)
            for other_name, other_col in by_name.get(key, []):
                if other_name == table.name:
                    continue
                sig = (table.name, col.name, other_name, other_col)
                if sig in seen:
                    continue
                seen.add(sig)
                edges.append(RelationInfo(
                    left_table=table.name, left_column=col.name,
                    right_table=other_name, right_column=other_col,
                    kind="name_match",
                    description=f"shared key {key}",
                ))
    return edges


def build_dataset_schema(
    conn: Connection,
    *,
    dataset_id: str,
    schema: str,
    table_name: str,
    authorized_tables: set[str] | None = None,
) -> DatasetSchema:
    """Read this dataset's tables from the live catalog.

    A dataset owns `table_name`. It may additionally own sibling tables sharing
    the same `<table_name>_<suffix>` prefix - that is how a multi-table dataset
    is modelled without a schema migration. Only prefixed siblings are included,
    so one dataset can never see another's tables.

    `authorized_tables` narrows the view further than the dataset itself.
    """
    inspector = inspect(conn)
    available = {n for n in inspector.get_table_names(schema=schema)}
    if table_name not in available:
        return DatasetSchema(dataset_id=dataset_id)

    # this dataset's tables = the base table plus `<base>_*`
    prefix = table_name + "_"
    owned = {table_name} | {n for n in available if n.startswith(prefix)}

    if authorized_tables is not None:
        owned &= set(authorized_tables)

    tables: dict[str, TableInfo] = {}
    for name in sorted(owned):
        cols = inspector.get_columns(name, schema=schema)
        pk = inspector.get_pk_constraint(name, schema=schema) or {}
        tables[name] = TableInfo(
            name=name,
            schema=schema,
            columns=[
                ColumnInfo(table=name, name=c["name"],
                           pg_type=str(c["type"]), nullable=bool(c.get("nullable", True)))
                for c in cols
            ],
            primary_key=list(pk.get("constrained_columns") or []),
        )

    return DatasetSchema(
        dataset_id=dataset_id,
        tables=tables,
        relations=_catalog_relations(inspector, schema, set(tables)),
    )


def _catalog_relations(inspector, schema: str, tables: set[str]) -> list[RelationInfo]:
    """Real foreign keys first; naming-convention guesses only as a fallback.

    Foreign keys are authoritative, so they are preferred. Guesses are added
    only for pairs not already covered, because a wrong edge would let the
    planner build an invalid JOIN.
    """
    edges: list[RelationInfo] = []
    covered: set[tuple[str, str, str, str]] = set()

    for name in sorted(tables):
        try:
            fks = inspector.get_foreign_keys(name, schema=schema)
        except Exception:
            fks = []
        for fk in fks:
            ref_table = fk.get("referred_table")
            if ref_table not in tables:
                continue
            local = fk.get("constrained_columns") or []
            remote = fk.get("referred_columns") or []
            for lc, rc in zip(local, remote):
                edges.append(RelationInfo(
                    left_table=name, left_column=lc,
                    right_table=ref_table, right_column=rc,
                    kind="foreign_key",
                    description=f"{name}.{lc} -> {ref_table}.{rc}",
                ))
                covered.add((name, lc, ref_table, rc))
                covered.add((ref_table, rc, name, lc))

    by_name: dict[str, list[tuple[str, str]]] = {}
    for name in tables:
        for col in inspector.get_columns(name, schema=schema):
            by_name.setdefault(col["name"].lower(), []).append((name, col["name"]))

    for key, owners in by_name.items():
        if not key.endswith("_id"):
            continue
        if len(owners) < 2:
            continue
        for (t1, c1), (t2, c2) in ((a, b) for i, a in enumerate(owners)
                                    for b in owners[i + 1:]):
            if (t1, c1, t2, c2) in covered:
                continue
            edges.append(RelationInfo(
                left_table=t1, left_column=c1,
                right_table=t2, right_column=c2,
                kind="name_match",
                description=f"shared key {key}",
            ))
            covered.add((t1, c1, t2, c2))
            covered.add((t2, c2, t1, c1))

    return edges
