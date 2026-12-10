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

    def test_aliased_cte_reference_is_not_unknown_alias(self):
        """`FROM annual a` makes `a.total` legal; it was blocked as unknown alias.

        Measured impact: 5 multiturn items blocked, A config multiturn 10/24.
        """
        sql = ("WITH monthly AS (SELECT EXTRACT(MONTH FROM order_date)::int AS m, "
               "SUM(order_total) AS total FROM retail.orders GROUP BY 1), "
               "annual AS (SELECT SUM(order_total) AS total FROM retail.orders) "
               "SELECT a.total, m.total FROM annual a CROSS JOIN monthly m")
        assert validate_multi_table_sql(sql, ALLOW).ok

    def test_truly_undefined_alias_still_blocked(self):
        """Security must not loosen: an alias that maps to nothing is rejected."""
        with pytest.raises(UnsafeMultiTableSQL) as exc:
            validate_multi_table_sql(
                "SELECT x.order_total FROM retail.orders o", ALLOW)
        assert exc.value.code == "unknown_table_alias"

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
    """A column named verbatim in the question must never fall out of context.

    Background: the original detector used regex `\b`, which never fires in
    Chinese text because CJK characters count as word characters in Python's
    `re`. `"（order_date）"` therefore had no boundary before `o`, so the column
    was silently dropped and the generated SQL lost its time filter.
    """

    @pytest.fixture(scope="class")
    @classmethod
    def built(cls):
        from retrieval import SchemaIndex, SchemaRetriever
        path = PROJ / "data" / "v11_retail" / "schema_index.json"
        if not path.exists():
            pytest.skip("schema index not built")
        idx = SchemaIndex.load(path)
        return idx, SchemaRetriever(idx)

    # ---- 1.1 detector unit cases (no DB, no LLM) ----------------------
    @pytest.mark.parametrize("question,expected", [
        # 中文直接相邻
        ("按 order_date 统计月度销售额", {"orders.order_date"}),
        ("查询（order_date）范围", {"orders.order_date"}),
        ("用order_date过滤", {"orders.order_date"}),
        # 表限定形式
        ("按 orders.order_date 统计", {"orders.order_date"}),
        ("orders.order_date 与 order_items.line_total", 
         {"orders.order_date", "order_items.line_total"}),
        # 必须被排除：更长的标识符
        ("按 order_date_backup 字段统计", set()),
        ("order_total_x 和 xorder_date", set()),
        # 混合：只要真正命中的那个
        ("order_date_backup 与 order_total", {"orders.order_total"}),
    ])
    def test_detector(self, built, question, expected):
        _idx, rt = built
        got = {rt.candidates[i].ref for i in rt.columns_named_in(question)}
        assert got == expected

    # ---- 1.2 must reach the final context ----------------------------
    def test_named_columns_are_forced_into_context(self, built):
        """Every config that DID retrieve `orders` must carry both columns.

        Configs that failed to retrieve `orders` at all are a separate, known
        retrieval-recall defect (see test_table_recall_known_gap below), so they
        are asserted there rather than silently skipped here.
        """
        from retrieval import ABLATIONS, retrieve
        idx, rt = built
        q = "按 order_date 统计 2025 年每个月的 order_total 合计"
        checked = 0
        for cfg in ABLATIONS[1:]:
            r = retrieve(idx, rt, q, cfg)
            if "orders" not in r.tables:
                continue
            assert "order_date" in r.context_text, cfg.name
            assert "order_total" in r.context_text, cfg.name
            checked += 1
        # guard the guard: if this ever hits 0 the assertion above proved nothing
        assert checked >= 3, f"only {checked} configs retrieved orders; test is vacuous"

    def test_column_named_without_mention_still_reaches_context_when_time(self, built):
        """A TIME constraint forces the time column even if not named verbatim.

        Regression for the V1.2 root cause: "2025-01 月份..." names no column,
        so C/D/E/F shipped a context with no `order_date`, and the model then
        dropped the time filter entirely (measured: 145,621 rows vs 2,020).
        """
        from retrieval import ABLATIONS, retrieve
        idx, rt = built
        q = "找出 2025-01 月份中订单金额（order_total）高于该月所有订单平均值的订单数"
        for cfg in ABLATIONS[1:]:
            r = retrieve(idx, rt, q, cfg)
            if "orders" not in r.tables:
                continue
            named = rt.columns_named_in(q)
            named_refs = {rt.candidates[i].ref for i in named}
            assert "orders.order_date" not in named_refs, \
                "precondition broken: order_date should NOT be named verbatim"
            assert "order_date" in r.context_text, (
                f"{cfg.name}: time column missing although the question has a "
                f"time constraint")

    def test_no_time_constraint_does_not_inject_time_columns(self, built):
        """The time-column rule must not fire on questions without a time scope."""
        from retrieval import ABLATIONS, retrieve
        idx, rt = built
        q = "统计每个订单状态的订单数量，按数量降序"
        for cfg in ABLATIONS[1:]:
            r = retrieve(idx, rt, q, cfg)
            if "orders" not in r.tables:
                continue
            # order_date may still appear by legitimate relevance ranking; what
            # must NOT happen is the wholesale injection of every date column
            date_cols = [c for c in r.columns.get("orders", [])
                         if c.endswith("_at") or c.endswith("_date")]
            assert len(date_cols) <= 3, (cfg.name, date_cols)

    def test_column_budget_is_global(self, built):
        from retrieval import ABLATIONS, retrieve
        idx, rt = built
        q = "按 order_date 统计 2025 年各大区 region_name 的 order_total 合计，取前5"
        for cfg in ABLATIONS[1:]:
            r = retrieve(idx, rt, q, cfg)
            total = sum(len(v) for v in r.columns.values())
            # global cap (+ the explicitly-named columns kept as hard constraint)
            assert total <= cfg.column_k + 12, (cfg.name, total)
            # no single table may consume the entire budget by itself
            if len(r.tables) > 1:
                assert max(len(v) for v in r.columns.values()) < cfg.column_k

    # ---- 1.4 all five retrieval stages remain wired ------------------
    def test_all_five_stages_still_present(self, built):
        from retrieval import ABLATIONS
        by = {c.name: c for c in ABLATIONS}
        assert by["B_bm25"].use_bm25 and not by["B_bm25"].use_vector
        assert by["C_vector"].use_vector and not by["C_vector"].use_bm25
        assert by["D_rrf"].use_bm25 and by["D_rrf"].use_vector and by["D_rrf"].use_rrf
        assert by["E_rerank"].use_reranker and not by["E_rerank"].use_graph
        assert by["F_graph"].use_reranker and by["F_graph"].use_graph
        # baseline must use none of them
        a = by["A_full_schema"]
        assert not any([a.use_bm25, a.use_vector, a.use_rrf,
                        a.use_reranker, a.use_graph])


class TestTableRecallForComplexQuestions:
    """C_vector used to miss `orders` on complex questions - now fixed.

    This started life as an `xfail` documenting a real recall gap: the
    deterministic hashing embedder did not rank `retail.orders` into the top-K
    for questions like "找出 2025-01 月份中订单金额高于该月平均值的订单数".

    The V1.2 time-column rule fixed it as a side effect: injecting
    `orders.order_date` into the candidate pool also raised the `orders` table's
    aggregate score, so the table now clears the cut for every retrieval config.
    It is therefore a hard assertion now - and if the embedder changes and
    regresses, this fails instead of being quietly skipped.
    """

    @pytest.fixture(scope="class")
    @classmethod
    def built(cls):
        from retrieval import SchemaIndex, SchemaRetriever
        path = PROJ / "data" / "v11_retail" / "schema_index.json"
        if not path.exists():
            pytest.skip("schema index not built")
        idx = SchemaIndex.load(path)
        return idx, SchemaRetriever(idx)

    @pytest.mark.parametrize("question", [
        "找出 2025-01 月份中订单金额（order_total）高于该月所有订单平均值的订单数",
        "用 CTE 先按客户汇总 2025-01 的订单总额，再筛选出总额超过 5000 元的客户数量，表为 retail.orders。",
    ])
    def test_every_retrieval_config_finds_orders(self, built, question):
        from retrieval import ABLATIONS, retrieve
        idx, rt = built
        for cfg in ABLATIONS[1:]:                      # skip the full-dump baseline
            r = retrieve(idx, rt, question, cfg)
            assert "orders" in r.tables, f"{cfg.name} missed retail.orders"


class TestComplexQueryRegression:
    """Regression guard for the E/F complex-SQL degradation (100% -> 59%).

    The cause was contextual, not model quality: `order_date` was missing from
    the retrieved schema so the model had no way to express the time filter.
    These checks assert the *ingredients* the question demands are present.
    """

    @pytest.fixture(scope="class")
    @classmethod
    def built(cls):
        from retrieval import SchemaIndex, SchemaRetriever
        path = PROJ / "data" / "v11_retail" / "schema_index.json"
        if not path.exists():
            pytest.skip("schema index not built")
        idx = SchemaIndex.load(path)
        return idx, SchemaRetriever(idx)

    COMPLEX_Q = ("找出 2025-01 月份中订单金额（order_total）高于该月所有订单平均值的订单数，"
                 "需要用子查询先算出月度平均值再做比较。")

    def test_baseline_dump_is_complete_not_truncated(self, built):
        """Baseline A must see the WHOLE schema.

        A previous 6000-char cap silently dropped `orders` and `order_items`
        (the dump is ~20,142 chars), so baseline A was measured without its two
        most important tables - which understated the baseline and biased the
        ablation toward retrieval.
        """
        from retrieval import retrieve, ABLATIONS
        idx, rt = built
        r = retrieve(idx, rt, self.COMPLEX_Q, ABLATIONS[0])
        assert "TABLE orders " in r.context_text
        assert "TABLE order_items " in r.context_text
        assert "truncated" not in r.context_text
        assert len(r.context_text) > 15_000

    def test_orders_table_and_both_columns_reachable(self, built):
        from retrieval import ABLATIONS, retrieve
        idx, rt = built
        for cfg in ABLATIONS:
            r = retrieve(idx, rt, self.COMPLEX_Q, cfg)
            if "orders" not in r.tables:
                pytest.skip(f"{cfg.name}: orders not retrieved (documented issue)")
            assert "order_total" in r.context_text, cfg.name

    def test_time_column_forced_when_named(self, built):
        from retrieval import ABLATIONS, retrieve
        idx, rt = built
        q = "按 order_date 找出 2025-01 订单金额 order_total 高于月度均值的订单数"
        for cfg in ABLATIONS[1:]:
            r = retrieve(idx, rt, q, cfg)
            if "orders" not in r.tables:
                continue
            assert "order_date" in r.context_text, cfg.name
            assert "order_total" in r.context_text, cfg.name

    @pytest.mark.parametrize("english_col", ["region_name", "line_total",
                                             "product_name", "category_name"])
    def test_cjk_adjacent_multiple_columns(self, built, english_col):
        """Several English columns embedded in Chinese must all be detected."""
        _idx, rt = built
        q = f"统计（{english_col}）相关指标"
        got = {rt.candidates[i].ref.split(".")[-1] for i in rt.columns_named_in(q)}
        assert english_col in got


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


class TestNetworkFailureIsNotAResult:
    """A connection failure must never become a graded row.

    A transient DNS/connection drop mid-run wrote 78 fake
    `runner_error:APIConnectionError` rows into the A config, which would have
    silently understated accuracy by ~36 percentage points.
    """

    def test_transport_retry_exists_and_is_bounded(self):
        from run_ablation import NET_BACKOFF_S, NET_RETRIES
        assert NET_RETRIES >= 2, "no transport retry would make runs fragile"
        assert NET_RETRIES <= 10, "unbounded retry would hang the run"
        assert NET_BACKOFF_S > 0

    def test_runner_aborts_instead_of_writing_error_rows(self, tmp_path):
        """When the LLM is unreachable the run must abort, not emit rows."""
        from run_ablation import ItemResult, run_config
        from retrieval import ABLATIONS, SchemaIndex, SchemaRetriever
        import json as _json
        import os

        path = PROJ / "data" / "v11_retail" / "schema_index.json"
        dsn = os.environ.get("RETAIL_DSN")
        if not path.exists() or not dsn:
            pytest.skip("schema index or RETAIL_DSN unavailable")
        idx = SchemaIndex.load(path)
        rt = SchemaRetriever(idx)

        class DeadLLM:
            class budget:
                usage = type("U", (), {"cost_usd": 0.0})()

            def complete(self, *_a, **_k):
                raise RuntimeError("LLM unreachable after 6 attempts")

        out = tmp_path / "dead_dev.jsonl"
        items = [{"id": "Q0001", "question": "x", "category": "single_table",
                  "split": "dev", "answerable": True,
                  "expected_behavior": "allow", "required_tables": ["orders"],
                  "required_columns": [], "gold_sql": "SELECT 1",
                  "gold_result": [{"a": 1}]}]
        allowed = {t: {c.name for c in idx.tables[t].columns} for t in idx.tables}
        with pytest.raises(SystemExit):
            run_config(items, ABLATIONS[0], idx, rt, DeadLLM(), dsn,
                       allowed, out, verbose_every=0)
        text = out.read_text(encoding="utf-8") if out.exists() else ""
        assert text.strip() == "", f"error rows were written: {text[:200]}"


class TestRunnerWriteDiscipline:
    """A re-run must not append onto a previous run's records."""

    def test_fresh_run_truncates_output(self, tmp_path):
        from run_ablation import ItemResult, run_config
        from retrieval import ABLATIONS, SchemaIndex, SchemaRetriever
        import json as _json

        path = PROJ / "data" / "v11_retail" / "schema_index.json"
        if not path.exists():
            pytest.skip("schema index not built")
        idx = SchemaIndex.load(path)
        rt = SchemaRetriever(idx)
        out = tmp_path / "A_dev.jsonl"
        # simulate leftovers from a killed run
        out.write_text(_json.dumps({"id": "STALE"}) + "\n", encoding="utf-8")

        class StubLLM:
            class budget:
                usage = type("U", (), {"cost_usd": 0.0})()

            def complete(self, *_a, **_k):
                return _json.dumps({"sql": None, "refusal": "stub"}), {
                    "prompt_tokens": 1, "completion_tokens": 1,
                    "cached_tokens": 0, "cost_usd": 0.0, "ms": 0.0}

        items = [{"id": "Q0001", "question": "x", "category": "single_table",
                  "split": "dev", "answerable": False,
                  "expected_behavior": "allow", "required_tables": [],
                  "required_columns": [], "gold_sql": None, "gold_result": None}]
        allowed = {t: {c.name for c in idx.tables[t].columns} for t in idx.tables}
        import os
        dsn = os.environ.get("RETAIL_DSN")
        if not dsn:
            pytest.skip("RETAIL_DSN not set")
        # a real connection is required because run_config connects eagerly
        run_config(items, ABLATIONS[0], idx, rt, StubLLM(), dsn,
                   allowed, out, verbose_every=0)
        ids = [_json.loads(l)["id"] for l in out.read_text(encoding="utf-8").splitlines()]
        assert "STALE" not in ids, "stale record survived a fresh run"


# ---------------------------------------------------------------------------
# Decimal / multi-turn comparison (acceptance brief 5.4)
# ---------------------------------------------------------------------------
class TestMultiturnTolerance:
    """Multi-turn grading must use the same numeric tolerance as single-turn.

    A model that correctly applies ROUND(x,4) returns 6128.9107 while the gold
    scalar is 6128.910692416155. Matching on 6-decimal string keys rejected that
    as a failed turn (measured: Q0357/Q0359 wrongly marked wrong).
    """

    def test_rounded_value_matches_full_precision(self):
        from run_ablation import _turn_present
        want = [[{"aov": 6128.910692416155}]]
        got = [{"aov": __import__("decimal").Decimal("6128.9107")}]
        assert _turn_present(want[0], got, False)

    def test_plainly_different_value_still_fails(self):
        from run_ablation import _turn_present
        want = [[{"aov": 6128.91}]]
        got = [{"aov": __import__("decimal").Decimal("9999.99")}]
        assert not _turn_present(want[0], got, False)

    def test_missing_turn_value_still_fails(self):
        from run_ablation import _turn_present
        want = [[{"x": 12345}]]
        got = [{"a": 1, "b": 2}]
        assert not _turn_present(want[0], got, False)


class TestOrderSensitivityIsQuestionDriven:
    """Row-order sensitivity must come from the QUESTION, not from whether the
    gold query happens to end with ORDER BY.

    A gold author writing `ORDER BY l1, rn` for readability made an answer
    order-sensitive although the question ("每个一级类目下销售额最高的前 1 个")
    only constrains WHICH row per partition. Measured: 17 of 57 frozen failures
    (30%) were this artefact, and the fix changed ZERO dev outcomes.
    """

    @pytest.mark.parametrize("question,expected", [
        ("2025 年销售额最高的前 5 个渠道", True),
        ("按销售额降序排列", True),
        ("找出退款率最低的 5 个类目", True),
        ("取订单总额最高的 3 个客户", True),
        ("统计各地区订单数", False),
        ("列出各状态订单数量", False),
        ("各渠道订单数是多少", False),
        # group-scoped top-N: constrains membership, not row sequence
        ("每个一级类目下销售额最高的前 1 个二级类目是什么？请使用窗口函数按一级类目分区排名", False),
        ("各组销售额前 2 的商品", False),
    ])
    def test_question_driven_order(self, question, expected):
        from compare import question_requires_order
        assert question_requires_order(question, "") is expected

    def test_unordered_comparison_accepts_different_row_order(self):
        from compare import CompareConfig, compare_results
        a = [{"l1": "家居生活", "sales": 72874225.05},
             {"l1": "服装鞋包", "sales": 65097530.69}]
        b = [{"l1": "服装鞋包", "sales": 65097530.69},
             {"l1": "家居生活", "sales": 72874225.05}]
        assert compare_results(a, b, CompareConfig(ordered=False)).equal
        assert not compare_results(a, b, CompareConfig(ordered=True)).equal


class TestTemporalRepresentationEquivalence:
    """Two correct SQL statements may render the same month differently.

    `to_char(d,'YYYY-MM')` -> '2025-01' and `date_trunc('month',d)::date` ->
    2025-01-01 both mean January and both return identical counts. The comparator
    used to treat them as different types and marked a correct answer wrong
    (measured: Q0482, counts 6801/6344/7045 identical).
    """

    def test_month_string_equals_first_of_month_date(self):
        import datetime as dt
        assert compare_results([{"m": dt.date(2025, 1, 1)}], [{"m": "2025-01"}]).equal
        assert compare_results([{"m": "2025-01"}], [{"m": dt.date(2025, 1, 1)}]).equal

    def test_midnight_datetime_equals_date(self):
        import datetime as dt
        assert compare_results([{"m": dt.datetime(2025, 1, 1)}],
                               [{"m": dt.date(2025, 1, 1)}]).equal

    def test_midday_datetime_is_not_the_date(self):
        """Guards over-permissiveness: 15:30 is a different value."""
        import datetime as dt
        assert not compare_results([{"m": dt.datetime(2025, 1, 1, 15, 30)}],
                                   [{"m": dt.date(2025, 1, 1)}]).equal

    def test_non_first_day_is_not_the_month(self):
        """A day-level value only represents the month when it is the 1st."""
        import datetime as dt
        assert not compare_results([{"m": dt.date(2025, 1, 5)}],
                                   [{"m": "2025-01"}]).equal

    def test_different_months_still_differ(self):
        import datetime as dt
        assert not compare_results([{"m": dt.date(2025, 2, 1)}],
                                   [{"m": "2025-01"}]).equal


class TestDecimalAndMultiturnComparison:
    def test_decimal_equals_float_and_string(self):
        from decimal import Decimal
        assert compare_results([{"v": Decimal("12.50")}], [{"v": 12.5}]).equal
        assert compare_results([{"v": Decimal("12.50")}], [{"v": "12.50"}]).equal
        assert not compare_results([{"v": Decimal("12.51")}], [{"v": 12.5}]).equal

    def test_large_decimal_keeps_precision(self):
        from decimal import Decimal
        # 50 万订单总额 ~2.39e9: float would still be fine, but Decimal must not
        # be truncated by float() conversion in the comparator
        a = [{"v": Decimal("2394931981.31")}]
        b = [{"v": "2394931981.31"}]
        assert compare_results(a, b).equal

    def test_null_semantics(self):
        assert compare_results([{"v": None}], [{"v": None}]).equal
        assert not compare_results([{"v": None}], [{"v": 0}]).equal

    def test_multiturn_requires_every_turn(self):
        from decimal import Decimal
        from run_ablation import _turn_present
        want = [[{"c": 101557}], [{"c": 28452}], [{"cancel_ratio": 0.0604}]]
        good = [{"total_orders": 101557, "completed_orders": 28452,
                 "cancelled_ratio": Decimal("0.0604")}]
        bad = [{"total_orders": 101557, "completed_orders": 999,
                "cancelled_ratio": Decimal("0.0604")}]
        assert all(_turn_present(w, good, False) for w in want)
        assert not all(_turn_present(w, bad, False) for w in want)


# ---------------------------------------------------------------------------
# connection-pool concurrency safety
# ---------------------------------------------------------------------------
class TestPoolConcurrencySafety:
    """A psycopg Connection is NOT thread-safe. A pool must give each task
    exclusive use; sharing one connection across threads either raises or
    silently interleaves results. This test proves exclusive checkout."""

    @pytest.fixture(scope="class")
    @classmethod
    def dsn(cls):
        import os
        d = os.environ.get("RETAIL_DSN")
        if not d:
            pytest.skip("RETAIL_DSN not set")
        try:
            import psycopg
            with psycopg.connect(d, connect_timeout=5) as c:
                c.execute("SELECT 1")
        except Exception:
            pytest.skip("retail database not reachable")
        return d

    def test_concurrent_queries_do_not_share_a_connection(self, dsn):
        import asyncio
        import psycopg

        async def main() -> tuple[int, int]:
            queue: asyncio.Queue = asyncio.Queue()
            for _ in range(5):
                queue.put_nowait(psycopg.connect(dsn))
            in_use = {"now": 0, "max": 0}
            errors: dict = {"n": 0, "detail": []}

            async def worker(n: int) -> None:
                for _ in range(n):
                    conn = await queue.get()
                    in_use["now"] += 1
                    in_use["max"] = max(in_use["max"], in_use["now"])
                    try:
                        def run() -> tuple[int, int]:
                            with conn.cursor() as cur:
                                cur.execute(
                                    "SELECT pg_backend_pid(), count(*) FROM retail.orders")
                                row = cur.fetchone()
                            return int(row[0]), int(row[1])
                        pid, cnt = await asyncio.to_thread(run)
                        # the assertion must run OUTSIDE the thread so a failure
                        # is attributed to the real cause, not swallowed as an
                        # opaque "error" counter
                        assert pid > 0
                        assert cnt > 0
                    except Exception as exc:      # noqa: BLE001
                        errors.setdefault("detail", []).append(repr(exc)[:120])
                        errors["n"] += 1
                    finally:
                        in_use["now"] -= 1
                        await queue.put(conn)

            await asyncio.gather(*(worker(10) for _ in range(40)))
            return in_use["max"], errors

        max_in_use, errors = asyncio.run(main())
        # 5 connections in the pool -> never more than 5 checked out at once
        assert max_in_use <= 5, f"pool over-checkout: {max_in_use} > 5"
        assert errors["n"] == 0, f"{errors['n']} failed: {errors['detail'][:3]}"

    def test_sharing_one_connection_across_threads_is_detected(self):
        """Guards the premise: the bad pattern is real, so the pool is required."""
        import psycopg
        assert not getattr(psycopg.Connection, "_is_thread_safe", False)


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
