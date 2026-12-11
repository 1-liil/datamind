"""Schema retrieval for the agent: Full / BM25 / vector / RRF.

Ported from `scripts/v11_db/retrieval.py` so the online agent and the offline
evaluation use the same ranking maths. The eval version reads a static JSON
index; this one takes a `DatasetSchema` built for the current request, which is
already scoped to what the caller may read.

What is deliberately NOT ported: the reranker and the schema-graph expander.
The v1.2 measurements showed neither improved end-to-end accuracy (rerank MRR
0.719 vs RRF 0.866, and graph expansion only added tokens), so carrying that
complexity into the request path would add cost without evidence.

Default strategy is FULL, chosen from measurement, not preference:
full-schema scored highest on both dev (99.1%) and frozen (80.9%), while RRF was
lowest (70.7%). Truncated retrieval is available but not the default.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Sequence

from app.schema.model import DatasetSchema, TableInfo

# ---------------------------------------------------------------------------
# tokenisation (identical to the eval harness)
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
    text = text.lower()
    tokens = [w for w in _WORD.findall(text) if w not in STOP]
    cjk = list(_CJK.findall(text))
    tokens.extend(cjk)
    tokens.extend("".join(cjk[i:i + 2]) for i in range(len(cjk) - 1))
    return [t for t in tokens if t and t not in STOP]


# ---------------------------------------------------------------------------
# rankers
# ---------------------------------------------------------------------------
class BM25Okapi:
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
        self.idf = {t: math.log(1 + (self.n - c + 0.5) / (c + 0.5))
                    for t, c in df.items()}

    def score(self, query: Sequence[str], idx: int) -> float:
        f, dl = self.freqs[idx], self.doc_len[idx]
        s = 0.0
        for t in query:
            if t not in f:
                continue
            tf = f[t]
            denom = tf + self.k1 * (1 - self.b + self.b * dl / (self.avgdl or 1))
            s += self.idf.get(t, 0.0) * tf * (self.k1 + 1) / denom
        return s

    def top_k(self, query: Sequence[str], k: int) -> list[tuple[int, float]]:
        scored = [(i, self.score(query, i)) for i in range(self.n)]
        scored = [(i, s) for i, s in scored if s > 0]
        scored.sort(key=lambda x: -x[1])
        return scored[:k]


class HashingEmbedder:
    """Deterministic bag-of-ngram embedder (no external model, no API)."""

    def __init__(self, dim: int = 512):
        self.dim = dim

    def _grams(self, text: str) -> list[str]:
        toks = tokenize(text)
        out = list(toks)
        out.extend(a + "_" + b for a, b in zip(toks, toks[1:]))
        return out

    def embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        for g in self._grams(text):
            h = 0
            for ch in g:
                h = (h * 131 + ord(ch)) % 2147483647
            vec[h % self.dim] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


# ---------------------------------------------------------------------------
# strategies
# ---------------------------------------------------------------------------
STRATEGIES = ("full", "bm25", "vector", "rrf")
DEFAULT_STRATEGY = "full"


@dataclass
class RankedTable:
    name: str
    score: float


@dataclass
class RetrievalResult:
    strategy: str
    tables: list[str]
    relations: list[str]
    context: str
    context_tokens: int
    retrieval_ms: float
    ranked: list[RankedTable] = field(default_factory=list)
    note: str = ""

    def as_trace(self) -> dict:
        return {
            "strategy": self.strategy,
            "tables": list(self.tables),
            "n_relations": len(self.relations),
            "context_tokens": self.context_tokens,
            "retrieval_ms": round(self.retrieval_ms, 2),
            "top_ranked": [{"table": r.name, "score": round(r.score, 4)}
                           for r in self.ranked[:5]],
            "note": self.note,
        }


def count_tokens_approx(text: str) -> int:
    """Rough token count: CJK chars count 1 each, ASCII words count 1 each."""
    cjk = len(_CJK.findall(text))
    ascii_words = len(re.findall(r"[A-Za-z0-9_]+", text))
    return cjk + ascii_words


def _render_tables(schema: DatasetSchema, names: list[str]) -> str:
    parts = [schema.tables[n].ddl() for n in names if n in schema.tables]
    rels = [r for r in schema.relations
            if r.left_table in names and r.right_table in names]
    if rels:
        parts.append("RELATIONS (join on these):\n"
                     + "\n".join(f"  {r.document()}" for r in rels))
    return "\n".join(parts)


def retrieve(
    schema: DatasetSchema,
    question: str,
    *,
    strategy: str = DEFAULT_STRATEGY,
    k: int = 12,
) -> RetrievalResult:
    """Rank the schema's tables for `question` and render the planner context.

    `schema.tables` is already authorization-scoped, so no table outside the
    caller's permission can ever be returned - there is no post-filter step that
    could be forgotten.
    """
    import time
    t0 = time.perf_counter()
    all_names = schema.table_names()

    if strategy == "full" or len(all_names) <= 1:
        ctx = schema.full_ddl()
        return RetrievalResult(
            strategy="full" if strategy == "full" else "full_single_table",
            tables=all_names,
            relations=[r.document() for r in schema.relations],
            context=ctx,
            context_tokens=count_tokens_approx(ctx),
            retrieval_ms=(time.perf_counter() - t0) * 1000,
            note="" if strategy == "full" else "single table: retrieval would be a no-op",
        )

    docs = [schema.tables[n].document() for n in all_names]
    q_tokens = tokenize(question)

    bm25 = BM25Okapi([tokenize(d) for d in docs])
    bm25_rank = bm25.top_k(q_tokens, len(all_names))

    if strategy == "bm25":
        order = [all_names[i] for i, _ in bm25_rank]
        scores = {all_names[i]: s for i, s in bm25_rank}
        ranked = [RankedTable(n, scores.get(n, 0.0)) for n in order]
    elif strategy in ("vector", "rrf"):
        emb = HashingEmbedder()
        qv = emb.embed(question)
        vec_scores = [(i, _cosine(qv, emb.embed(d))) for i, d in enumerate(docs)]
        vec_scores.sort(key=lambda x: -x[1])
        if strategy == "vector":
            ranked = [RankedTable(all_names[i], s) for i, s in vec_scores]
        else:
            # reciprocal rank fusion
            fused: dict[int, float] = {}
            for rank, (i, _) in enumerate(bm25_rank):
                fused[i] = fused.get(i, 0.0) + 1.0 / (60 + rank + 1)
            for rank, (i, _) in enumerate(vec_scores):
                fused[i] = fused.get(i, 0.0) + 1.0 / (60 + rank + 1)
            ordered = sorted(fused.items(), key=lambda x: -x[1])
            ranked = [RankedTable(all_names[i], s) for i, s in ordered]
    else:
        raise ValueError(f"unknown strategy: {strategy}")

    top = [r.name for r in ranked[:k]]
    # keep the primary table even if it ranked low: dropping it guarantees a
    # wrong answer, and the cost of one extra table is small.
    for name in all_names:
        if name not in top and len(top) < k:
            top.append(name)
            break

    ctx = _render_tables(schema, top)
    return RetrievalResult(
        strategy=strategy,
        tables=top,
        relations=[r.document() for r in schema.relations
                   if r.left_table in top and r.right_table in top],
        context=ctx,
        context_tokens=count_tokens_approx(ctx),
        retrieval_ms=(time.perf_counter() - t0) * 1000,
        ranked=ranked,
        note=f"retrieved {len(top)}/{len(all_names)} tables",
    )
