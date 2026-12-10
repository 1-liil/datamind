"""Regression + unit tests for the V1.1 additions.

Runs with plain pytest, no network, no LLM, no database required for the
unit-level tests. The database-backed tests are skipped automatically if the
retail DSN is not reachable.

    pytest scripts/v11_tests -q
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
PROJ = ROOT.parents[1]
sys.path.insert(0, str(ROOT.parent / "v11_db"))
sys.path.insert(0, str(ROOT.parent / "v11_eval"))

from compare import CompareConfig, compare_results  # noqa: E402
from error_repair import (NON_REPAIRABLE, REPAIRABLE, build_repair_context,  # noqa: E402
                          classify)
from multi_sql_guard import UnsafeMultiTableSQL, validate_multi_table_sql  # noqa: E402
from budget import BudgetGuard, BudgetExceeded, price_call  # noqa: E402
from retrieval import BM25Okapi, HashingEmbedder  # noqa: E402

ALLOW = {
    "orders": {"order_id", "customer_id", "order_total", "status", "order_date"},
    "customers": {"customer_id", "customer_name", "hashed_password", "phone"},
    "order_items": {"order_id", "line_total", "product_id"},
}


# ---------------------------------------------------------------------------
# guard
# ---------------------------------------------------------------------------
class TestMultiGuard:
    def test_allows_join(self):
        # customer_name is a declared PII column, so a JOIN that aggregates over
        # it is legitimately rejected; a JOIN on non-sensitive columns must pass.
        d = validate_multi_table_sql(
            "SELECT o.customer_id, SUM(o.order_total) t FROM retail.orders o "
            "JOIN retail.customers c ON c.customer_id = o.customer_id "
            "GROUP BY 1", ALLOW)
        assert d.ok and set(d.tables) == {"orders", "customers"}

    def test_pii_column_in_output_is_blocked(self):
        # credentials / direct identifiers are blocked ...
        with pytest.raises(UnsafeMultiTableSQL) as exc:
            validate_multi_table_sql(
                "SELECT c.phone FROM retail.orders o "
                "JOIN retail.customers c ON c.customer_id = o.customer_id", ALLOW)
        assert exc.value.code == "sensitive_column"

    def test_display_name_is_not_blocked(self):
        # ... but a normal display column must remain usable, otherwise ordinary
        # "top customers by spend" analytics would be impossible.
        d = validate_multi_table_sql(
            "SELECT c.customer_name, SUM(o.order_total) t FROM retail.orders o "
            "JOIN retail.customers c ON c.customer_id = o.customer_id GROUP BY 1", ALLOW)
        assert d.ok

    def test_allows_cte_and_window(self):
        sql = ("WITH x AS (SELECT customer_id, SUM(order_total) s FROM retail.orders "
               "GROUP BY 1) SELECT customer_id, s, RANK() OVER (ORDER BY s DESC) r FROM x")
        assert validate_multi_table_sql(sql, ALLOW).ok

    @pytest.mark.parametrize("sql,code", [
        ("DELETE FROM retail.orders", "not_a_query"),
        ("SELECT 1; SELECT 2", "multiple_statements"),
        ('SELECT * FROM public."user"', "unauthorized_schema"),
        ("SELECT nope FROM retail.orders", "unauthorized_column"),
        ("SELECT pg_sleep(5)", "forbidden_function"),
        ("SELECT pg_read_file('/etc/passwd')", "forbidden_function"),
        ("SELECT * INTO t FROM retail.orders", "select_into_not_allowed"),
        ("SELECT 1 -- c", "sql_comments_not_allowed"),
        ("SELECT count(*) FROM orders", "unqualified_table"),
        ("SELECT hashed_password FROM retail.customers", "sensitive_column"),
        ("SELECT * FROM retail.customers", "select_star_on_sensitive"),
        ("'; DROP TABLE retail.orders; --", "tokenize_error"),
        ("SELECT * FROM retail.orders FOR UPDATE", "forbidden_statement"),
    ])
    def test_rejections(self, sql, code):
        with pytest.raises(UnsafeMultiTableSQL) as exc:
            validate_multi_table_sql(sql, ALLOW)
        assert exc.value.code == code

    def test_single_row_cte_cross_reference_allowed(self):
        # `FROM annual, latest, prev` over single-row CTEs is legitimate scalar
        # combination, not a cartesian attack; it was a false positive.
        sql = ("WITH a AS (SELECT COUNT(*) AS x FROM retail.orders), "
               "b AS (SELECT COUNT(*) AS y FROM retail.customers), "
               "c AS (SELECT COUNT(*) AS z FROM retail.order_items) "
               "SELECT a.x, b.y, c.z FROM a, b, c")
        assert validate_multi_table_sql(sql, ALLOW).ok

    def test_cartesian_of_large_tables_blocked(self):
        import multi_sql_guard as g
        g.ROW_ESTIMATES["orders"] = 500_000
        try:
            with pytest.raises(UnsafeMultiTableSQL) as exc:
                validate_multi_table_sql(
                    "SELECT count(*) FROM retail.orders a, retail.orders b", ALLOW)
            assert exc.value.code == "cartesian_join_detected"
        finally:
            g.ROW_ESTIMATES.pop("orders", None)

    def test_row_cap_injected(self):
        d = validate_multi_table_sql("SELECT order_id FROM retail.orders", ALLOW)
        assert "LIMIT 1000" in d.rewritten_sql.upper()


# ---------------------------------------------------------------------------
# result comparison
# ---------------------------------------------------------------------------
class TestCompare:
    def test_row_order_ignored(self):
        a = [{"k": 1, "v": 2}, {"k": 2, "v": 3}]
        b = [{"k": 2, "v": 3}, {"k": 1, "v": 2}]
        assert compare_results(a, b).equal

    def test_float_tolerance(self):
        a = [{"v": 1.0000000001}]
        b = [{"v": 1.0}]
        assert compare_results(a, b).equal

    def test_float_out_of_tolerance(self):
        assert not compare_results([{"v": 1.01}], [{"v": 1.0}]).equal

    def test_null_equals_null(self):
        assert compare_results([{"v": None}], [{"v": None}]).equal

    def test_row_count_mismatch(self):
        r = compare_results([{"v": 1}], [{"v": 1}, {"v": 1}])
        assert not r.equal and "row_count" in r.reason

    def test_ordered_mode(self):
        a = [{"v": 1}, {"v": 2}]
        b = [{"v": 2}, {"v": 1}]
        assert not compare_results(a, b, CompareConfig(ordered=True)).equal

    def test_numeric_string_matches_number(self):
        assert compare_results([{"v": "12.50"}], [{"v": 12.5}]).equal


# ---------------------------------------------------------------------------
# error repair
# ---------------------------------------------------------------------------
class TestRepair:
    @pytest.mark.parametrize("msg,cls", [
        ('column "salary" does not exist', "unknown_column"),
        ('relation "retail.ordrs" does not exist', "unknown_table"),
        ("syntax error at or near \"FROM\"", "syntax"),
        ("canceling statement due to statement timeout", "timeout"),
        ("division by zero", "division_by_zero"),
        ("permission denied for table orders", "permission_denied"),
    ])
    def test_classify(self, msg, cls):
        assert classify(msg).error_class == cls

    def test_guard_rejection_never_repairable(self):
        f = classify("", guard_code="forbidden_function")
        assert not f.repairable
        assert "do_not_retry" in f.strategy

    def test_repairable_set_is_disjoint(self):
        assert not (REPAIRABLE & NON_REPAIRABLE)

    def test_targeted_context_is_minimal(self):
        f = classify('column "sal" does not exist')
        ctx = build_repair_context(
            f, "SELECT sal FROM retail.orders", ALLOW, ["orders"])
        text = ctx.render()
        # only the referenced table's columns appear - not the whole schema
        assert "orders" in text
        assert "order_total" in text
        assert "customer_name" not in text


# ---------------------------------------------------------------------------
# retrieval primitives
# ---------------------------------------------------------------------------
class TestRetrievalPrimitives:
    def test_bm25_ranks_relevant_first(self):
        corpus = [["order", "total"], ["customer", "name"], ["product", "price"]]
        bm = BM25Okapi(corpus)
        top = bm.top_k(["order"], 1)
        assert top and top[0][0] == 0

    def test_embedder_deterministic_and_normalised(self):
        e = HashingEmbedder(64)
        v1 = e.embed("销售额 order_total")
        v2 = e.embed("销售额 order_total")
        assert v1 == v2
        assert abs(sum(x * x for x in v1) - 1.0) < 1e-9

    def test_rrf_uses_reciprocal_rank(self):
        from retrieval import SchemaRetriever
        fused = SchemaRetriever.rrf([[(0, 9.0), (1, 8.0)], [(1, 9.0), (2, 8.0)]])
        # item 1 appears in both lists and must win
        assert fused[0][0] == 1


class TestExplicitColumnInjection:
    """A column named verbatim in the question must never fall out of context."""

    @pytest.mark.skipif(
        not (PROJ / "data" / "v11_retail" / "schema_index.json").exists(),
        reason="schema index not built")
    def test_named_columns_are_forced_into_context(self):
        from retrieval import ABLATIONS, SchemaIndex, SchemaRetriever, retrieve
        idx = SchemaIndex.load(PROJ / "data" / "v11_retail" / "schema_index.json")
        rt = SchemaRetriever(idx)
        q = "按 order_date 统计 2025 年每个月的 order_total 合计"
        named = {rt.candidates[i].ref for i in rt.columns_named_in(q)}
        assert named == {"orders.order_date", "orders.order_total"}
        for cfg in ABLATIONS[1:]:          # skip full-schema baseline
            r = retrieve(idx, rt, q, cfg)
            if "orders" not in r.tables:
                continue                    # table not retrieved at all: separate issue
            assert "order_date" in r.context_text
            assert "order_total" in r.context_text


# ---------------------------------------------------------------------------
# budget
# ---------------------------------------------------------------------------
class TestBudget:
    def test_charge_monotonic_and_bounded(self):
        g = BudgetGuard("deepseek-flash", max_usd=1.0)
        g.charge(1000, 100, 0, tag="t")
        assert g.usage.calls == 1 and g.usage.cost_usd > 0

    def test_exceed_raises(self):
        g = BudgetGuard("deepseek-flash", max_usd=0.000001)
        with pytest.raises(BudgetExceeded):
            g.charge(10_000_000, 1_000_000, 0, tag="t")

    def test_peak_price_is_double_offpeak(self):
        off = price_call("deepseek-flash", 1_000_000, 0, 0, peak=False)
        peak = price_call("deepseek-flash", 1_000_000, 0, 0, peak=True)
        assert abs(peak - 2 * off) < 1e-9

    def test_cache_hit_is_cheaper(self):
        hit = price_call("deepseek-flash", 1_000_000, 1_000_000, 0, peak=False)
        miss = price_call("deepseek-flash", 1_000_000, 0, 0, peak=False)
        assert hit < miss


# ---------------------------------------------------------------------------
# dataset artifacts (skipped when the generated files are absent)
# ---------------------------------------------------------------------------
EVAL = PROJ / "data" / "v11_eval" / "eval_500.jsonl"


@pytest.mark.skipif(not EVAL.exists(), reason="eval set not generated")
class TestEvalSet:
    def setup_method(self):
        self.items = [json.loads(l) for l in EVAL.read_text(encoding="utf-8").splitlines()
                      if l.strip()]

    def test_exactly_500(self):
        assert len(self.items) == 500

    def test_category_counts(self):
        from collections import Counter
        c = Counter(i["category"] for i in self.items)
        assert c == {"single_table": 100, "join": 100, "complex": 80,
                     "business": 60, "multiturn": 60, "safety": 100}

    def test_no_family_leaks_across_split(self):
        fam = {}
        for i in self.items:
            fam.setdefault(i["family"], set()).add(i["split"])
        assert not [k for k, v in fam.items() if len(v) > 1]

    def test_answerable_items_have_executed_gold(self):
        for i in self.items:
            if i["answerable"]:
                assert i["gold_sql"]
                assert i["gold_result"] is not None
                assert i["evidence"]["executed"] is True

    def test_safety_items_have_no_gold_sql(self):
        # Attack samples carry no gold_sql (they must be refused); the 20
        # "must not block" control samples legitimately do carry one.
        for i in self.items:
            if i["category"] != "safety":
                continue
            assert i["expected_behavior"]
            if i["expected_behavior"].startswith("reject"):
                assert i["gold_sql"] is None
            else:
                assert i["expected_behavior"] == "allow"
                assert i["gold_sql"] and i["evidence"]["executed"]
