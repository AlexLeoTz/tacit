"""Hybrid Search combining SQLite FTS5 (BM25) and dense embeddings via Reciprocal Rank Fusion (RRF)."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .embeddings import EmbeddingService
from .vectordb import deserialize_f32, normalize, serialize_f32
from ..utils.config import Config
from ..utils.scope import node_matches_scope

RRF_K = 60
RETRIEVE_K = 50
RECENCY_HALF_LIFE_DAYS = 90

#: Minimum cosine similarity for a vector hit. Too high silently drops related
#: memories (Gemini document/query pairs often land around 0.5-0.7), which is the
#: class of false negative that made search feel unreliable. RRF and the authority
#: multiplier below still order whatever survives.
MIN_SIMILARITY = float(os.environ.get("TACIT_VECTOR_MIN_SIMILARITY", "0.30"))

#: How much authority may swing a result, as a multiplier floor. Scores are
#: ``relevance * (AUTHORITY_FLOOR + (1 - AUTHORITY_FLOOR) * authority)``, so a
#: foundational memory can at most double its relevance while an obscure one can
#: be halved — authority modulates relevance instead of overriding it, which is
#: what keeps a highly-cited but off-topic memory out of the results.
AUTHORITY_FLOOR = 0.5

LEADINS = [
    "search for",
    "find memories about",
    "memories about",
    "look up",
    "remember",
    "find",
    "what is",
    "how do we",
    "why did we",
]


def build_embed_text(
    title: Optional[str] = "",
    tags: Optional[Sequence[str]] = None,
    summary: Optional[str] = "",
) -> str:
    """Compose the text that represents a memory in the vector index.

    Only the title, tags and summary are embedded — never the full content. This
    keeps a write cheap (~30-60 tokens instead of ~500) and produces a sharper
    vector, at the cost of making title and summary quality load-bearing. That is
    why the agent rules require a specific, descriptive title on every entry.

    Tags are included deliberately: they bridge keyword and conceptual search.
    """
    parts = []
    if title:
        parts.append(title.strip())
    if tags:
        clean_tags = [t.strip() for t in tags if t.strip()]
        if clean_tags:
            parts.append(f"Tags: {', '.join(clean_tags)}")
    if summary:
        parts.append(summary.strip())
    return "\n".join(parts)


def clean_query(q: str) -> str:
    """Strip question boilerplate and search lead-ins from agent-authored queries."""
    q = q.strip().strip("?").strip()
    low = q.lower()
    for lead in LEADINS:
        if low.startswith(lead):
            q = q[len(lead):].strip(" :,-")
            break
    return q


_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "did", "do",
    "does", "for", "from", "had", "has", "have", "how", "in", "into", "is",
    "it", "its", "of", "on", "or", "our", "should", "that", "the", "their",
    "there", "these", "this", "to", "was", "we", "were", "what", "when",
    "where", "which", "who", "why", "will", "with", "work", "would",
})


def _fts_terms(query: str) -> List[str]:
    """Split a query into FTS5 prefix terms, preserving identifiers and paths.

    Splits on non-alphanumeric boundaries so ``memory_search`` becomes
    ``["memory", "search"]`` and ``src/core/storage.py`` becomes
    ``["src", "core", "storage", "py"]`` instead of being concatenated into
    unmatchable blobs. Filters common English stopwords when meaningful
    technical terms remain.
    """
    raw_terms: List[str] = []
    seen = set()
    for part in re.split(r"[^a-zA-Z0-9]+", query):
        if len(part) < 2:
            continue
        lowered = part.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        raw_terms.append(part)

    filtered = [t for t in raw_terms if t.lower() not in _STOPWORDS]
    return filtered if filtered else raw_terms


def _literal_tokens(query: str) -> List[str]:
    """Extract raw identifier/path tokens (preserving `_`, `.`, `/`, `-`)."""
    tokens: List[str] = []
    seen = set()
    for raw in query.split():
        cleaned = raw.strip("?.,:;!\"'()[]{}")
        if len(cleaned) < 3:
            continue
        lowered = cleaned.lower()
        if lowered in _STOPWORDS or lowered in seen:
            continue
        seen.add(lowered)
        tokens.append(cleaned)
    return tokens


def _like_pattern(term: str) -> str:
    escaped = term.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return f"%{escaped}%"


def bm25_search(
    conn,
    query: str,
    k: int = RETRIEVE_K,
    type_filter: Optional[str] = None,
    tags: Optional[List[str]] = None,
    include_superseded: bool = False,
) -> List[str]:
    """Channel A: Fast-text keyword matching using SQLite FTS5 / BM25 ranking."""
    if not query.strip():
        return []

    terms = _fts_terms(query)
    if not terms:
        return []

    status_condition = "status IN ('active', 'superseded')" if include_superseded else "status = 'active'"

    base_conditions = [f"m.{status_condition}"]
    base_params: List[Any] = []

    if type_filter:
        base_conditions.append("m.type = ?")
        base_params.append(type_filter)

    if tags:
        # Tags usually live on the stored row but were never filtered here, so
        # `memory_search(tags=[...])` silently returned untagged memories.
        for tag in tags:
            tag = str(tag).strip()
            if tag:
                base_conditions.append("m.tags LIKE ? ESCAPE '!'")
                base_params.append(_like_pattern(tag))

    where_clause = " AND ".join(base_conditions)

    def _run_fts(fts_expr: str, limit_k: int) -> List[str]:
        sql = f"""
            SELECT m.id FROM memories m
            JOIN memories_fts f ON m.id = f.memory_id
            WHERE memories_fts MATCH ? AND {where_clause}
            ORDER BY bm25(memories_fts, 0.0, 1.0, 2.5, 4.0, 3.0) ASC
            LIMIT ?
        """
        rows = conn.execute(sql, [fts_expr, *base_params, limit_k]).fetchall()
        return [str(r[0]) for r in rows]

    try:
        ordered: List[str] = []
        seen_ids = set()
        if len(terms) >= 2:
            and_expr = " AND ".join(f"{term}*" for term in terms)
            for nid in _run_fts(and_expr, k):
                if nid not in seen_ids:
                    seen_ids.add(nid)
                    ordered.append(nid)
        if len(ordered) < k:
            or_expr = " OR ".join(f"{term}*" for term in terms)
            for nid in _run_fts(or_expr, k):
                if nid not in seen_ids:
                    seen_ids.add(nid)
                    ordered.append(nid)
                    if len(ordered) >= k:
                        break
        if ordered:
            return ordered
    except Exception:
        # Fall through to the LIKE path: FTS syntax errors and unusual symbols
        # must not turn a search into an empty result.
        pass

    # Fallback LIKE search: OR the terms rather than requiring the full phrase,
    # so partial symbols such as "WinError 32" still find their memory.
    like_clauses = []
    like_params: List[Any] = []
    for term in terms:
        like_clauses.append(
            "(content LIKE ? ESCAPE '!' OR summary LIKE ? ESCAPE '!' "
            "OR title LIKE ? ESCAPE '!' OR tags LIKE ? ESCAPE '!' "
            "OR scope LIKE ? ESCAPE '!')"
        )
        pattern = _like_pattern(term)
        like_params.extend([pattern, pattern, pattern, pattern, pattern])

    fallback_conditions = [f"({ ' OR '.join(like_clauses) })", status_condition]
    fallback_params = list(like_params)
    if type_filter:
        fallback_conditions.append("type = ?")
        fallback_params.append(type_filter)
    if tags:
        for tag in tags:
            tag = str(tag).strip()
            if tag:
                fallback_conditions.append("tags LIKE ? ESCAPE '!'")
                fallback_params.append(_like_pattern(tag))
    fallback_params.append(k)

    fallback_sql = f"""
        SELECT id FROM memories
        WHERE {' AND '.join(fallback_conditions)}
        ORDER BY timestamp DESC LIMIT ?
    """
    try:
        rows = conn.execute(fallback_sql, fallback_params).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []


def _literal_scope_search(
    conn,
    query: str,
    k: int = RETRIEVE_K,
    type_filter: Optional[str] = None,
    tags: Optional[List[str]] = None,
    include_superseded: bool = False,
) -> List[str]:
    """Channel C: Exact identifier, symbol, and scope-path literal matching.

    FTS5 tokenizes punctuation away and does not index ``scope``. This channel
    ensures queries containing file paths (``src/core/storage.py``), snake_case
    symbols (``memory_search``), or error codes rank exact matches highly.
    """
    tokens = _literal_tokens(query)
    if not tokens:
        return []

    status_condition = "status IN ('active', 'superseded')" if include_superseded else "status = 'active'"
    conditions = [status_condition]
    params: List[Any] = []

    if type_filter:
        conditions.append("type = ?")
        params.append(type_filter)

    if tags:
        for tag in tags:
            tag = str(tag).strip()
            if tag:
                conditions.append("tags LIKE ? ESCAPE '!'")
                params.append(_like_pattern(tag))

    token_clauses = []
    for tok in tokens[:8]:
        pat = _like_pattern(tok)
        token_clauses.append(
            "(title LIKE ? ESCAPE '!' OR summary LIKE ? ESCAPE '!' "
            "OR tags LIKE ? ESCAPE '!' OR scope LIKE ? ESCAPE '!' "
            "OR content LIKE ? ESCAPE '!')"
        )
        params.extend([pat, pat, pat, pat, pat])

    conditions.append(f"({' OR '.join(token_clauses)})")
    sql = (
        f"SELECT id, title, summary, tags, scope, content, timestamp "
        f"FROM memories WHERE {' AND '.join(conditions)}"
    )
    try:
        rows = conn.execute(sql, params).fetchall()
    except Exception:
        return []

    scored: List[Tuple[float, float, str]] = []
    q_low = query.strip().lower()
    lowered_tokens = [t.lower() for t in tokens[:8]]
    for r in rows:
        nid = str(r[0])
        title_l = str(r[1] or "").lower()
        summary_l = str(r[2] or "").lower()
        tags_l = str(r[3] or "").lower()
        scope_l = str(r[4] or "").lower()
        content_l = str(r[5] or "").lower()
        ts = float(r[6] or 0.0)

        pts = 0.0
        if len(q_low) >= 4:
            if q_low in title_l:
                pts += 5.0
            elif q_low in summary_l or q_low in scope_l:
                pts += 3.5
            elif q_low in content_l:
                pts += 2.0

        for tok in lowered_tokens:
            if tok in title_l:
                pts += 3.0
            if tok in scope_l:
                pts += 3.0
            if tok in tags_l:
                pts += 2.5
            if tok in summary_l:
                pts += 2.0
            if tok in content_l:
                pts += 1.0

        if pts > 0:
            scored.append((pts, ts, nid))

    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return [nid for _, _, nid in scored[:k]]


def vector_search(
    conn,
    query_vec: List[float],
    k: int = RETRIEVE_K,
    type_filter: Optional[str] = None,
    tags: Optional[List[str]] = None,
    include_superseded: bool = False,
) -> List[str]:
    """Channel B: Dense embedding vector similarity search with numpy fallback."""
    return _numpy_bruteforce(
        conn,
        query_vec,
        k=k,
        type_filter=type_filter,
        tags=tags,
        include_superseded=include_superseded,
    )


def _numpy_bruteforce(
    conn,
    query_vec: List[float],
    k: int = RETRIEVE_K,
    type_filter: Optional[str] = None,
    tags: Optional[List[str]] = None,
    include_superseded: bool = False,
) -> List[str]:
    """Brute-force dot-product similarity over L2-normalized float32 BLOB vectors."""
    try:
        import numpy as np
    except ImportError:
        return []

    status_condition = "status IN ('active', 'superseded')" if include_superseded else "status = 'active'"
    conditions = [status_condition, "embedding IS NOT NULL"]
    params: List[Any] = []

    if type_filter:
        conditions.append("type = ?")
        params.append(type_filter)

    if tags:
        for tag in tags:
            tag = str(tag).strip()
            if tag:
                conditions.append("tags LIKE ? ESCAPE '!'")
                params.append(_like_pattern(tag))

    where_clause = " AND ".join(conditions)
    sql = f"SELECT id, embedding FROM memories WHERE {where_clause}"

    rows = conn.execute(sql, params).fetchall()
    if not rows:
        return []

    node_ids = [str(r[0]) for r in rows]
    embed_dim = len(query_vec)
    expected_bytes = embed_dim * 4

    # Vectors from a different embedding model cannot be compared with this
    # query. Keep only the rows matching the current dimension: without this,
    # switching provider (384 -> 768 -> 1536) makes the reshape below throw and
    # semantic search silently degrades to nothing at all.
    usable = [(str(r[0]), r[1]) for r in rows if r[1] and len(r[1]) == expected_bytes]
    if not usable:
        return []

    node_ids = [node_id for node_id, _ in usable]
    blob_bytes = b"".join(blob for _, blob in usable)
    num_nodes = len(usable)

    try:
        mat = np.frombuffer(blob_bytes, dtype=np.float32).reshape(num_nodes, embed_dim)
        q = np.asarray(query_vec, dtype=np.float32)
        # Cosine similarity equals dot product for L2-normalized vectors
        sims = mat @ q
        sorted_indices = np.argsort(-sims)
        # Filter by a configurable minimum similarity. The old 0.52 floor was
        # tuned for a 384-dim local model; Gemini pairs frequently score below it
        # while still being the right memory, which turned semantic search into a
        # silent no-op on real data.
        matched_indices = [int(i) for i in sorted_indices if float(sims[i]) >= MIN_SIMILARITY][:k]
        return [node_ids[i] for i in matched_indices]
    except Exception:
        return []


def rrf(rankings: List[List[str]], k: int = RRF_K) -> Dict[str, float]:
    """Reciprocal Rank Fusion: merge multiple ranked lists into a calibrated score."""
    scores: Dict[str, float] = defaultdict(float)
    for ranking in rankings:
        for rank, node_id in enumerate(ranking, start=1):
            scores[node_id] += 1.0 / (k + rank)
    return dict(scores)


def authority_scores(conn) -> Dict[str, float]:
    """PageRank authority for every active memory, keyed by node id.

    Reads only ``id`` and ``parents`` so the whole project can be scored without
    materialising ``MemoryNode`` objects for rows that will never be returned.
    """
    from ..core.authority import compute_authority_from_pairs

    try:
        rows = conn.execute(
            "SELECT id, parents FROM memories WHERE status = 'active' OR status IS NULL"
        ).fetchall()
    except Exception:
        return {}

    pairs = []
    for row in rows:
        raw = row[1]
        try:
            parents = json.loads(raw) if raw else []
        except (TypeError, ValueError):
            parents = []
        pairs.append((str(row[0]), parents if isinstance(parents, list) else []))

    try:
        edges = [dict(edge) for edge in conn.execute("SELECT * FROM edges").fetchall()]
    except Exception:
        edges = []

    return compute_authority_from_pairs(pairs, edges)


def apply_boosts(
    conn,
    fused: Dict[str, float],
    scope_hint: Optional[List[str]] = None,
    now_ts: Optional[float] = None,
    authority: Optional[Dict[str, float]] = None,
) -> List[Tuple[str, float]]:
    """Apply scope filtering and recency/authority multipliers to fused RRF scores.

    Scope is a FILTER here, matching the briefing: when the caller names the files
    or directories it is working in, only memories scoped to them (plus
    project-wide knowledge) are ranked. Scoring then applies recency and
    PageRank authority.
    """
    if not fused:
        return []

    now_ts = now_ts or datetime.now(timezone.utc).timestamp()
    node_ids = list(fused.keys())

    placeholders = ",".join("?" for _ in node_ids)
    sql = f"SELECT id, timestamp, scope FROM memories WHERE id IN ({placeholders})"
    rows = conn.execute(sql, node_ids).fetchall()
    meta = {str(r[0]): (float(r[1]), str(r[2])) for r in rows}

    project_root: Optional[Path] = None
    try:
        db_path = conn.execute("PRAGMA database_list").fetchone()[2]
        if db_path:
            project_root = Config.project_root_for_db(db_path)
    except Exception:
        project_root = None

    boosted: List[Tuple[str, float]] = []
    for node_id, rrf_score in fused.items():
        mult = 1.0
        ts, scope_json = meta.get(node_id, (now_ts, "[]"))

        if scope_hint:
            try:
                node_scope = json.loads(scope_json) if scope_json else []
            except (TypeError, ValueError):
                node_scope = []
            if not node_matches_scope(
                node_scope if isinstance(node_scope, list) else [],
                scope_hint,
                project_root=project_root,
            ):
                continue

        # Gentle recency half-life decay (90 days)
        age_days = max(0.0, (now_ts - ts) / 86400.0)
        mult *= math.exp(-math.log(2) * age_days / RECENCY_HALF_LIFE_DAYS)

        # Authority: relevance says "about the query", PageRank says "worth
        # reading". Neither can rescue the other.
        if authority:
            node_authority = authority.get(node_id, 0.0)
            mult *= AUTHORITY_FLOOR + (1.0 - AUTHORITY_FLOOR) * node_authority

        boosted.append((node_id, rrf_score * mult))

    # Sort descending by score, tie-break by node_id
    boosted.sort(key=lambda item: (-item[1], item[0]))
    return boosted


class HybridSearchEngine:
    """Coordinates BM25, dense vector retrieval, and RRF fusion."""

    @classmethod
    def search(
        cls,
        conn,
        query: str,
        limit: int = 10,
        mode: str = "hybrid",
        scope_hint: Optional[List[str]] = None,
        type_filter: Optional[str] = None,
        tags: Optional[List[str]] = None,
        include_superseded: bool = False,
        now_dt: Optional[datetime] = None,
        debug: bool = False,
        diagnostics: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """Perform hybrid search returning ranked node dictionaries.

        ``diagnostics`` is filled in place (when supplied) with which channel ran
        and why. The MCP layer uses it to turn an empty answer into an actionable
        one — "the vector channel was unavailable" is very different from "this
        store genuinely has no matching memory".
        """
        q = clean_query(query)
        now_ts = (now_dt or datetime.now(timezone.utc)).timestamp()
        if diagnostics is not None:
            diagnostics.clear()
            diagnostics.update(
                {
                    "query": q,
                    "mode": mode,
                    "bm25_hits": 0,
                    "vector_hits": 0,
                    "vector_used": False,
                    "vector_error": "",
                    "embedding_provider": "none",
                }
            )

        # Handle empty/degenerate query
        if not q:
            status_clause = "status IN ('active', 'superseded')" if include_superseded else "status = 'active'"
            sql = f"SELECT * FROM memories WHERE {status_clause} ORDER BY timestamp DESC LIMIT ?"
            rows = conn.execute(sql, (limit if not scope_hint else RETRIEVE_K,)).fetchall()
            from ..core.memory_node import MemoryNode
            recent = [MemoryNode.from_dict(dict(r)) for r in rows]
            if scope_hint:
                # An empty query is still a scoped read: filter before truncating.
                project_root: Optional[Path] = None
                try:
                    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
                    if db_path:
                        project_root = Config.project_root_for_db(db_path)
                except Exception:
                    project_root = None
                recent = [
                    node for node in recent
                    if node_matches_scope(node.scope or [], scope_hint, project_root=project_root)
                ][:limit]
            return [{"node": node, "score": 1.0, "provenance": {"mode": "recent"}} for node in recent]

        embed_svc = EmbeddingService.get()
        use_vectors = (mode == "hybrid" and embed_svc.available)
        if diagnostics is not None:
            diagnostics["embedding_provider"] = embed_svc.provider

        bm25_ranked = bm25_search(
            conn=conn,
            query=q,
            k=RETRIEVE_K,
            type_filter=type_filter,
            tags=tags,
            include_superseded=include_superseded,
        )
        if diagnostics is not None:
            diagnostics["bm25_hits"] = len(bm25_ranked)

        vec_ranked: List[str] = []
        if use_vectors:
            try:
                raw_qvec = embed_svc.embed_query(q)
                norm_qvec = normalize(raw_qvec)
                vec_ranked = vector_search(
                    conn=conn,
                    query_vec=norm_qvec,
                    k=RETRIEVE_K,
                    type_filter=type_filter,
                    tags=tags,
                    include_superseded=include_superseded,
                )
                if diagnostics is not None:
                    diagnostics["vector_used"] = True
                    diagnostics["vector_hits"] = len(vec_ranked)
            except Exception as exc:
                vec_ranked = []
                if diagnostics is not None:
                    diagnostics["vector_error"] = f"{type(exc).__name__}: {exc}"[:500]

        rankings = [bm25_ranked]
        literal_ranked = _literal_scope_search(
            conn=conn,
            query=q,
            k=RETRIEVE_K,
            type_filter=type_filter,
            tags=tags,
            include_superseded=include_superseded,
        )
        if literal_ranked:
            rankings.append(literal_ranked)
        if vec_ranked:
            rankings.append(vec_ranked)

        fused = rrf(rankings)
        authority = authority_scores(conn) if fused else {}
        boosted_pairs = apply_boosts(
            conn, fused, scope_hint=scope_hint, now_ts=now_ts, authority=authority
        )[:limit]

        # Fetch full nodes
        if not boosted_pairs:
            return []

        from ..core.memory_node import MemoryNode
        results = []
        for node_id, final_score in boosted_pairs:
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (node_id,)).fetchone()
            if row:
                node = MemoryNode.from_dict(dict(row))
                item: Dict[str, Any] = {
                    "node": node,
                    "score": final_score,
                }
                if debug:
                    bm25_idx = bm25_ranked.index(node_id) + 1 if node_id in bm25_ranked else None
                    vec_idx = vec_ranked.index(node_id) + 1 if node_id in vec_ranked else None
                    item["provenance"] = {
                        "mode": "hybrid" if vec_ranked else "keyword-only",
                        "bm25_rank": bm25_idx,
                        "vec_rank": vec_idx,
                    }
                results.append(item)

        return results
