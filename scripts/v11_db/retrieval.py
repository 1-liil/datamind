"""DataMind V1.1 - schema retrieval: BM25, embedding, RRF, reranker, graph expansion.

This module is the ablatable core of V1.1. Every stage is independently
switchable so the evaluation harness can measure A/B/C/D/E/F configs with
identical prompts and models.

Design notes
------------
* No GPU, no external embedding service. Embeddings are produced locally by a
  deterministic hashing + character/word n-gram model (see `HashingEmbedder`).
  Rationale: the budget is for LLM calls, not for a second paid API; and a
  local embedder keeps the experiment reproducible byte-for-byte. The trade-off
  is weaker semantic recall on pure synonyms - reported honestly in V1.1.
* BM25 is provided by `bm25s` when available, else a pure-Python fallback with
  identical scoring (`BM25Okapi` formula), so results never depend on
  whether an optional package is installed.
* Reranker is a lightweight feature-based cross-encoder substitute: it scores
  (question, candidate) pairs with lexical overlap, table-name hit, role
  agreement and graph proximity. A heavier model would need budget we do not
  have; this is stated in the report.

All stages read the shared `SchemaIndex` (table/column/relationship levels) and
respect an authorization filter before ranking.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from schema_index import ColumnNode, RelationEdge, SchemaIndex, TableNode

# ---------------------------------------------------------------------------
# Tokenisation
# ---------------------------------------------------------------------------
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]*|\d+")
_CJK = re.compile(r"[\u4e00-\u9fff]")

STOP = {
    "the", "a", "an", "of", "and", "or", "to", "in", "for", "by", "on",
    "is", "are", "what", "which", "how", "many", "much", "show", "me",
    "list", "give", "please", "all", "with", "from", "select",
    "的", "了", "和", "与", "在", "是", "有", "个", "多少", "哪些", "什么",
    "请", "帮", "我", "每个", "分别", "按照", "根据", "一下", "查询", "统计",
}


def tokenize(text: str) -> list[str]:
    """Word tokens for ASCII, character bigrams for CJK.

    Chinese has no spaces; character bigrams give BM25 usable pseudo-words
    without needing a segmentation dictionary.
    """
    text = text.lower()
    tokens = [w for w in _WORD.findall(text) if w not in STOP]
    cjk = [ch for ch in _CJK.findall(text)]
    tokens.extend(cjk)
    tokens.extend("".join(cjk[i:i + 2]) for i in range(len(cjk) - 1))
    return [t for t in tokens if t and t not in STOP]


# ---------------------------------------------------------------------------
# BM25
# ---------------------------------------------------------------------------
class BM25Okapi:
    """Okapi BM25 with the standard k1/b defaults (k1=1.5, b=0.75)."""

    def __init__(self, corpus: Sequence[Sequence[str]], k1: float = 1.5,
                 b: float = 0.75):
        self.k1, self.b = k1, b
        self.docs = [list(d) for d in corpus]
        self.n = len(self.docs)
        self.doc_len = [len(d) for d in self.docs]
        self.avgdl = (sum(self.doc_len) / self.n) if self.n else 0.0
        self.freqs = [Counter(d) for d in self.docs]
        df: Counter[str] = Counter()
        for f in self.freqs:
            df.update(f.keys())
        self.idf = {
            t: math.log(1 + (self.n - c + 0.5) / (c + 0.5))
            for t, c in df.items()
        }

    def score(self, query: Sequence[str], idx: int) -> float:
        f, dl = self.freqs[idx], self.doc_len[idx]
        s = 0.0
        for t in query:
            if t not in f:
                continue
            tf = f[t]
            idf = self.idf.get(t, 0.0)
            denom = tf + self.k1 * (1 - self.b + self.b * dl / (self.avgdl or 1))
            s += idf * tf * (self.k1 + 1) / denom
        return s

    def top_k(self, query: Sequence[str], k: int) -> list[tuple[int, float]]:
        scored = [(i, self.score(query, i)) for i in range(self.n)]
        scored = [(i, s) for i, s in scored if s > 0]
        scored.sort(key=lambda x: -x[1])
        return scored[:k]


# ---------------------------------------------------------------------------
# Local deterministic embedder
# ---------------------------------------------------------------------------
class HashingEmbedder:
    """Hashing bag-of-ngrams embedder with L2 normalisation.

    Deterministic across runs and platforms (no random projection matrix is
    persisted), so an eval run can be reproduced exactly. Semantic power comes
    from char-bigram + word overlap, not from a learned space - documented as a
    known limitation rather than hidden behind a vendor API.
    """

    def __init__(self, dim: int = 512):
        self.dim = dim

    def _ngrams(self, text: str) -> list[str]:
        toks = tokenize(text)
        out = list(toks)
        for a, b in zip(toks, toks[1:]):
            out.append(a + "_" + b)
        return out

    def embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        for g in self._ngrams(text):
            h = hash_stable(g)
            sign = 1.0 if (h >> 31) & 1 else -1.0
            vec[h % self.dim] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def embed_many(self, texts: Iterable[str]) -> list[list[float]]:
        return [self.embed(t) for t in texts]


def hash_stable(s: str) -> int:
    """FNV-1a 32-bit; stable across processes (unlike builtin hash())."""
    h = 0x811C9DC5
    for b in s.encode("utf-8"):
        h ^= b
        h = (h * 0x01000193) & 0xFFFFFFFF
    return h


_SINGULAR = {"orders": "order", "customers": "customer", "products": "product",
             "payments": "payment", "refunds": "refund", "shipments": "shipment",
             "categories": "category", "brands": "brand", "suppliers": "supplier",
             "campaigns": "campaign", "coupons": "coupon", "regions": "region",
             "provinces": "province", "cities": "city", "districts": "district",
             "warehouses": "warehouse", "stores": "store", "employees": "employee",
             "carriers": "carrier", "reviews": "review"}


_ASCII_IDENT = "A-Za-z0-9_"


def _contains_identifier(haystack: str, needle: str) -> bool:
    """True iff `needle` occurs as a whole ASCII identifier inside `haystack`.

    `\b` cannot be used here: in Python's `re`, CJK characters are word
    characters, so in `"（order_date）"` or `"用order_date过滤"` there is NO word
    boundary before `o`/after `e`, and a `\b`-anchored pattern never matches.
    The lookarounds below only forbid *ASCII identifier* characters on either
    side, so:
        "（order_date）"        -> match
        "用order_date过滤"     -> match
        "orders.order_date"    -> match (the '.' is not an identifier char)
        "order_date_backup"    -> NO match (underscore is an identifier char)
    """
    if not needle:
        return False
    return re.search(
        rf"(?<![{_ASCII_IDENT}]){re.escape(needle)}(?![{_ASCII_IDENT}])",
        haystack,
    ) is not None


_TIME_EXPR = re.compile(
    r"(\d{4}\s*[-/年]\s*\d{1,2})"          # 2025-01 / 2025/1 / 2025年1月
    r"|(\b\d{4}\b\s*年)"                    # 2025 年
    r"|(\b(?:19|20)\d{2}\b)"                # a bare 4-digit year
    r"|(本月|上月|去年|今年|同期|同比|环比|季度|月度|每日|每日|日期)"
)


def _has_time_expression(question: str) -> bool:
    """True when the question imposes a time constraint in any form."""
    return _TIME_EXPR.search(question) is not None


def _mentions_column(question_lower: str, cand: Candidate) -> bool:
    """True when the column (or its Chinese business name) appears verbatim."""
    name = cand.ref.split(".")[-1].lower()
    if _contains_identifier(question_lower, name):
        return True
    node = cand.node
    biz = getattr(node, "business_name", "") or ""
    if biz and biz in question_lower:
        return True
    return False


def _mentions_table(question_lower: str, table: str) -> bool:
    """Detect an explicit table reference, incl. singular forms and camel/snake."""
    if table in question_lower:
        return True
    sing = _SINGULAR.get(table)
    if sing and re.search(rf"\b{re.escape(sing)}\b", question_lower):
        return True
    # "order_items" also matches "orderitem"/"order item"
    parts = table.split("_")
    if len(parts) > 1 and all(p in question_lower for p in parts):
        return True
    return False


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


# ---------------------------------------------------------------------------
# Retrieval documents
# ---------------------------------------------------------------------------
@dataclass
class Candidate:
    kind: str                 # table | column
    ref: str                  # "orders" or "orders.order_total"
    table: str
    text: str
    node: TableNode | ColumnNode
    role: str = ""
    score: float = 0.0
    sources: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "ref": self.ref, "table": self.table,
            "role": self.role, "score": round(self.score, 6),
            "sources": {k: round(v, 6) for k, v in self.sources.items()},
        }


class SchemaRetriever:
    """Builds the retrieval corpus once, then answers per-question queries."""

    def __init__(self, index: SchemaIndex, dim: int = 512):
        self.index = index
        self.embedder = HashingEmbedder(dim)
        self.candidates: list[Candidate] = []
        for t in index.tables.values():
            self.candidates.append(Candidate(
                kind="table", ref=t.name, table=t.name, text=t.document(),
                node=t, role="table",
            ))
            for c in t.columns:
                self.candidates.append(Candidate(
                    kind="column", ref=c.ref, table=t.name,
                    text=c.document(), node=c, role=c.role,
                ))
        self.corpus_tokens = [tokenize(c.text) for c in self.candidates]
        self.bm25 = BM25Okapi(self.corpus_tokens)
        self.vectors = self.embedder.embed_many(c.text for c in self.candidates)
        self._adj = index.adjacency()

    # ---- individual stages --------------------------------------------
    def bm25_search(self, question: str, k: int) -> list[tuple[int, float]]:
        return self.bm25.top_k(tokenize(question), k)

    def vector_search(self, question: str, k: int) -> list[tuple[int, float]]:
        q = self.embedder.embed(question)
        scored = [(i, cosine(q, v)) for i, v in enumerate(self.vectors)]
        scored = [(i, s) for i, s in scored if s > 1e-9]
        scored.sort(key=lambda x: -x[1])
        return scored[:k]

    @staticmethod
    def rrf(rankings: list[list[tuple[int, float]]], k: int = 60) -> list[tuple[int, float]]:
        """Reciprocal Rank Fusion: score = Σ 1/(k + rank)."""
        fused: dict[int, float] = defaultdict(float)
        for ranking in rankings:
            for rank, (idx, _s) in enumerate(ranking, start=1):
                fused[idx] += 1.0 / (k + rank)
        return sorted(fused.items(), key=lambda x: -x[1])

    def rerank(self, question: str, fused: list[tuple[int, float]],
               top_n: int, cfg_honor: bool = True) -> list[tuple[int, float]]:
        """Feature-based cross-encoder substitute over (question, candidate)."""
        qtok = set(tokenize(question))
        qlow = question.lower()
        scored: list[tuple[int, float]] = []
        for idx, base in fused:
            cand = self.candidates[idx]
            text_tok = tokenize(cand.text)
            overlap = len(qtok & set(text_tok)) / (len(qtok) or 1)
            name_hit = 1.0 if cand.ref.split(".")[-1].lower() in qlow else 0.0
            table_hit = 1.0 if cand.table.lower() in qlow else 0.0
            # role agreement: questions asking "how many/total" prefer measures
            wants_measure = any(w in qlow for w in ("sum", "total", "how many",
                                                   "总和", "合计", "多少", "平均"))
            role_bonus = 0.15 if (wants_measure and cand.role == "measure") else 0.0
            # tables are more useful than single columns for JOIN questions
            kind_bonus = 0.25 if (cand.kind == "table" and "join" in qlow) else 0.0
            # explicit table mention is the strongest single signal in practice
            if cand.kind == "table" and _mentions_table(qlow, cand.table):
                kind_bonus += 0.30
            # A column named verbatim in the question (e.g. "order_date") is a
            # hard requirement: dropping it makes the query unanswerable. The
            # earlier reranker did exactly that because overlap was diluted by
            # the long document text.
            if (cfg_honor and cand.kind == "column"
                    and _mentions_column(qlow, cand)):
                kind_bonus += 0.60
            score = (0.45 * base / (max(b for _, b in fused) or 1.0)
                     + 0.30 * overlap + 0.10 * name_hit + 0.05 * table_hit
                     + role_bonus + kind_bonus)
            scored.append((idx, score))
        scored.sort(key=lambda x: -x[1])
        return scored[:top_n]

    def columns_named_in(self, question: str, allowed: set[int] | None = None
                         ) -> list[int]:
        """Indices of column candidates whose name appears verbatim in the text."""
        ql = question.lower()
        out = []
        for i, cand in enumerate(self.candidates):
            if cand.kind != "column":
                continue
            if allowed is not None and i not in allowed:
                continue
            if _mentions_column(ql, cand):
                out.append(i)
        return out

    # ---- graph expansion ----------------------------------------------
    def expand_graph(self, seed_tables: Sequence[str], max_hops: int = 2,
                     bridge_limit: int = 6) -> list[dict[str, Any]]:
        """Multi-hop JOIN path search; returns *new* bridge tables and paths.

        A bridge is an intermediate table that is (a) not already selected and
        (b) lies on a shortest path between two selected tables, so adding it
        makes a required JOIN expressible without widening the context blindly.
        """
        seeds = sorted({t for t in seed_tables if t in self._adj})
        if len(seeds) < 2:
            return []
        bridges: dict[str, int] = Counter()
        for src, dst in self._pairs(seeds):
            found = self._bfs(src, dst, max_hops)
            if not found:
                continue
            for n in found[1:-1]:
                if n not in seed_tables:
                    bridges[n] += 1
        out = []
        for name, cnt in bridges.most_common(bridge_limit):
            out.append({"kind": "bridge_table", "table": name, "paths": cnt,
                        "reason": f"连接 {cnt} 条候选 JOIN 路径"})
        return out

    @staticmethod
    def _pairs(items: Sequence[str]) -> list[tuple[str, str]]:
        return [(a, b) for i, a in enumerate(items) for b in items[i + 1:]]

    def _bfs(self, src: str, dst: str, max_hops: int) -> list[str] | None:
        if src == dst:
            return [src]
        seen = {src}
        queue: list[list[str]] = [[src]]
        while queue:
            path = queue.pop(0)
            if len(path) - 1 >= max_hops:
                continue
            for nxt, _e in self._adj.get(path[-1], []):
                if nxt in seen:
                    continue
                new = path + [nxt]
                if nxt == dst:
                    return new
                seen.add(nxt)
                queue.append(new)
        return None

    def _path_edges(self, nodes: list[str]) -> list[dict[str, str]]:
        edges = []
        for a, b in zip(nodes, nodes[1:]):
            edge = next((e for n, e in self._adj[a] if n == b), None)
            if edge:
                edges.append({
                    "left": f"{edge.left_table}.{edge.left_column}",
                    "right": f"{edge.right_table}.{edge.right_column}",
                    "kind": edge.kind,
                })
        return edges

    def join_paths_between(self, tables: Sequence[str]) -> list[list[str]]:
        """All shortest paths connecting the requested tables (for coverage)."""
        uniq = sorted(set(tables))
        out = []
        for a, b in zip(uniq, uniq[1:]):
            p = self._bfs(a, b, 3)
            if p:
                out.append(p)
        return out


# ---------------------------------------------------------------------------
# Selection config -> final schema context
# ---------------------------------------------------------------------------
@dataclass
class RetrievalConfig:
    """One row of the V1.1 ablation table."""
    name: str
    use_bm25: bool = False
    use_vector: bool = False
    use_rrf: bool = False
    use_reranker: bool = False
    use_graph: bool = False
    top_k: int = 12
    column_k: int = 60
    # when False, no column-name bonus is applied (used for the true baseline A)
    honor_explicit_columns: bool = True

    @property
    def label(self) -> str:
        parts = [p for p, on in (
            ("BM25", self.use_bm25), ("Vec", self.use_vector),
            ("RRF", self.use_rrf), ("Rerank", self.use_reranker),
            ("Graph", self.use_graph)) if on]
        return "+".join(parts) or "FULL_SCHEMA"


ABLATIONS = [
    RetrievalConfig("A_full_schema", honor_explicit_columns=False),
    RetrievalConfig("B_bm25", use_bm25=True),
    RetrievalConfig("C_vector", use_vector=True),
    RetrievalConfig("D_rrf", use_bm25=True, use_vector=True, use_rrf=True),
    RetrievalConfig("E_rerank", use_bm25=True, use_vector=True, use_rrf=True,
                    use_reranker=True),
    RetrievalConfig("F_graph", use_bm25=True, use_vector=True, use_rrf=True,
                    use_reranker=True, use_graph=True),
]


@dataclass
class RetrievalResult:
    config: str
    tables: list[str]
    columns: dict[str, list[str]]
    bridges: list[dict[str, Any]]
    paths: list[dict[str, Any]]
    context_text: str
    context_tokens: int
    retrieval_ms: float
    # "full" = the whole schema was dumped (baseline A); "selected" = retrieved
    dump_mode: str = "selected"
    debug: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"config": self.config, "tables": self.tables,
                "columns": self.columns, "bridges": self.bridges,
                "paths": self.paths, "context_tokens": self.context_tokens,
                "retrieval_ms": round(self.retrieval_ms, 2),
                "debug": self.debug}


def render_full_schema(index: SchemaIndex, max_chars: int | None = None) -> str:
    """Baseline A: dump every table and column.

    `max_chars=None` means NO truncation. This is the honest baseline: a 50-table
    / 551-column schema renders to ~20,142 chars (~6k tokens), which fits
    comfortably in a 1M-token context window, so truncating it would cripple the
    baseline artificially.

    This matters: the previous default (6000 chars) cut the dump to 30% and
    silently dropped `orders` and `order_items` - the two most important tables.
    Baseline A then scored 88.5% *without* its core tables, which understated
    the baseline and would have biased the whole ablation in favour of
    retrieval. Truncation is now opt-in and reported when it happens.
    """
    lines = []
    for name in sorted(index.tables):
        t = index.tables[name]
        lines.append(f"TABLE {name} -- {t.business_name} {t.description}")
        for c in t.columns:
            lines.append(f"  {c.name} {c.pg_type}"
                         + (f" -- {c.business_name or c.comment}" if (c.business_name or c.comment) else ""))
    text = "\n".join(lines)
    if max_chars is not None and len(text) > max_chars:
        text = text[:max_chars] + f"\n... [schema truncated at {max_chars} chars]"
    return text


def render_selected(index: SchemaIndex, tables: Sequence[str],
                    columns: dict[str, list[str]],
                    bridges: Sequence[dict[str, Any]]) -> str:
    lines = []
    for name in tables:
        t = index.tables.get(name)
        if t is None:
            continue
        lines.append(f"TABLE {name} -- {t.business_name} {t.description}")
        want = columns.get(name)
        for c in t.columns:
            if want and c.name not in want:
                continue
            note = c.business_name or c.comment
            enum = (" [" + "/".join(c.enum_values) + "]") if c.enum_values else ""
            lines.append(f"  {c.name} {c.pg_type}"
                         + (f" -- {note}" if note else "") + enum)
    for b in bridges:
        lines.append(f"TABLE {b['table']} -- 中间关联表（{b['reason']}）")
        t = index.tables.get(b["table"])
        if t:
            for c in t.columns:
                if c.role == "key" or c.role == "time":
                    lines.append(f"  {c.name} {c.pg_type}")
    return "\n".join(lines)


def count_tokens_approx(text: str) -> int:
    """Cheap, model-agnostic token estimate: ASCII words + CJK chars.

    Used only for pre-flight budget planning; actual prompt tokens are always
    taken from the API response in every experiment.
    """
    return len(_WORD.findall(text)) + len(_CJK.findall(text))


def retrieve(index: SchemaIndex, retriever: SchemaRetriever, question: str,
             cfg: RetrievalConfig, authorized_tables: set[str] | None = None
             ) -> RetrievalResult:
    import time
    t0 = time.perf_counter()

    if not (cfg.use_bm25 or cfg.use_vector):
        text = render_full_schema(index)
        return RetrievalResult(
            config=cfg.name, tables=sorted(index.tables),
            columns={t: [c.name for c in index.tables[t].columns] for t in index.tables},
            bridges=[], paths=[], context_text=text,
            context_tokens=count_tokens_approx(text),
            retrieval_ms=(time.perf_counter() - t0) * 1000,
            dump_mode="full",
        )

    allowed: set[int] = set()
    for i, cand in enumerate(retriever.candidates):
        if authorized_tables is None or cand.table in authorized_tables:
            allowed.add(i)

    rankings: list[list[tuple[int, float]]] = []
    if cfg.use_bm25:
        rankings.append([(i, s) for i, s in retriever.bm25_search(question, 200) if i in allowed])
    if cfg.use_vector:
        rankings.append([(i, s) for i, s in retriever.vector_search(question, 200) if i in allowed])

    if cfg.use_rrf and len(rankings) > 1:
        fused = retriever.rrf(rankings)
    else:
        merged: dict[int, float] = defaultdict(float)
        for r in rankings:
            top = r[0][1] if r else 1.0
            for i, s in r:
                merged[i] += s / (top or 1.0)
        fused = sorted(merged.items(), key=lambda x: -x[1])

    if not fused:
        text = render_full_schema(index)
        return RetrievalResult(
            config=cfg.name, tables=sorted(index.tables), columns={}, bridges=[],
            paths=[], context_text=text,
            context_tokens=count_tokens_approx(text),
            retrieval_ms=(time.perf_counter() - t0) * 1000,
            debug={"warning": "no retrieval hit; fell back to full schema"},
        )

    pool = (retriever.rerank(question, fused, top_n=80,
                             cfg_honor=cfg.honor_explicit_columns)
            if cfg.use_reranker else fused)

    # Hard constraint: any column named verbatim in the question (or matched by
    # its Chinese business name) must be available to the model. Lexical
    # ranking alone can push a required column out of the top-N pool, which
    # makes the item unanswerable no matter how good the prompt is.
    named = retriever.columns_named_in(question, allowed)
    named = sorted(set(named))
    have = {i for i, _ in pool}
    for idx in named:
        if idx not in have:
            pool = [(idx, 0.0)] + pool

    # split into tables and their columns
    table_scores: dict[str, float] = defaultdict(float)
    col_scores: dict[str, float] = defaultdict(float)
    for i, s in pool:
        c = retriever.candidates[i]
        if c.kind == "table":
            table_scores[c.table] = max(table_scores[c.table], s)
        else:
            col_scores[c.table] = max(col_scores[c.table], s)
    combined = {t: max(table_scores.get(t, 0), col_scores.get(t, 0))
                for t in set(table_scores) | set(col_scores)}
    ranked_tables = sorted(combined.items(), key=lambda x: -x[1])[: cfg.top_k]
    tables = [t for t, _ in ranked_tables]

    bridges: list[dict[str, Any]] = []
    paths: list[dict[str, Any]] = []
    if cfg.use_graph:
        bridges = retriever.expand_graph(tables)
        tables = tables + [b["table"] for b in bridges if b["table"] not in tables]
        paths = retriever.join_paths_between(tables)

    # Column selection uses a GLOBAL budget, not per-table. A per-table cap of 60
    # meant a weakly-ranked table contributed dozens of irrelevant columns while
    # a genuinely needed column in another table was dropped - and inflated the
    # context (483 tokens instead of the ~230 actually required here).
    columns: dict[str, list[str]] = {t: [] for t in tables}
    picked: dict[str, int] = {t: 0 for t in tables}
    per_table_cap = max(6, cfg.column_k // max(1, len(tables) // 2))
    budget = cfg.column_k
    for i, sc in pool:
        if budget <= 0:
            break
        cand = retriever.candidates[i]
        if cand.kind != "column" or cand.table not in columns:
            continue
        if picked[cand.table] >= per_table_cap:
            continue
        cname = cand.ref.split(".")[-1]
        if cname in columns[cand.table]:
            continue
        columns[cand.table].append(cname)
        picked[cand.table] += 1
        budget -= 1
    # columns named verbatim in the question are always kept.
    # NOTE: `\b` is wrong here - CJK characters are word characters in Python's
    # `re`, so "（order_date）" has no boundary. Use the shared ASCII-identifier
    # helper (same fix already applied in _mentions_column).
    qlow = question.lower()
    for t in tables:
        tcols = {c.name: c for c in index.tables[t].columns}
        for cname, node in tcols.items():
            if _contains_identifier(qlow, cname) and cname not in columns[t]:
                columns[t].insert(0, cname)

    # A time constraint may be stated without naming the column ("2025-01 月份",
    # "今年", "同比"). Without a time column the model physically cannot write
    # the filter, and it silently returns a full-table answer instead
    # (measured: 145,621 rows vs the correct 2,020 for Q0201 on C_vector).
    if _has_time_expression(question):
        for t in tables:
            for node in index.tables[t].columns:
                pg_type = (getattr(node, "pg_type", "") or "").lower()
                if ("date" in pg_type or "timestamp" in pg_type) \
                        and node.name not in columns[t]:
                    columns[t].insert(0, node.name)

    text = render_selected(index, tables, columns, bridges)
    return RetrievalResult(
        config=cfg.name, tables=tables, columns=columns, bridges=bridges,
        paths=paths, context_text=text,
        context_tokens=count_tokens_approx(text),
        retrieval_ms=(time.perf_counter() - t0) * 1000,
        debug={"pool_size": len(pool), "rankings": [len(r) for r in rankings]},
    )


# ---------------------------------------------------------------------------
# Retrieval metrics (Recall@K / Precision@K on tables and columns, JOIN coverage)
# ---------------------------------------------------------------------------
def recall_at_k(retrieved: Sequence[str], required: set[str], k: int) -> float:
    if not required:
        return 1.0
    got = set(retrieved[:k])
    return len(got & required) / len(required)


def precision_at_k(retrieved: Sequence[str], required: set[str], k: int) -> float:
    top = retrieved[:k]
    if not top:
        return 0.0
    return len(set(top) & required) / len(top)


def join_coverage(index: SchemaIndex, retriever: SchemaRetriever,
                  tables: Sequence[str], required_joins: Sequence[tuple[str, str]]
                  ) -> float:
    """Fraction of required (left_table, right_table) pairs reachable inside
    the selected table set using index edges only."""
    if not required_joins:
        return 1.0
    sel = set(tables)
    ok = 0
    for a, b in required_joins:
        if a not in sel or b not in sel:
            continue
        path = retriever._bfs(a, b, 2)
        if path and set(path) <= sel:
            ok += 1
    return ok / len(required_joins)
