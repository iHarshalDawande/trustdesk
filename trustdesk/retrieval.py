import math
import re
import sqlite3
from collections import Counter
from typing import Any, Dict, List

from .guardrails import detect_adversarial_text


STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "do",
    "for", "from", "get", "has", "have", "hi", "i", "if", "in", "is", "it",
    "me", "my", "no", "not", "of", "on", "or", "please", "that", "the", "this",
    "to", "was", "what", "with", "you", "your",
}


def _tokenize(text: str) -> List[str]:
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    return [t for t in tokens if len(t) > 1 and t not in STOPWORDS]


def _tfidf_cosine(query_tokens: List[str], doc_tokens: List[str], idf: Dict[str, float]) -> float:
    if not query_tokens or not doc_tokens:
        return 0.0
    q_counts = Counter(query_tokens)
    d_counts = Counter(doc_tokens)

    q_vec = {term: (count / len(query_tokens)) * idf.get(term, 1.0) for term, count in q_counts.items()}
    d_vec = {term: (count / len(doc_tokens)) * idf.get(term, 1.0) for term, count in d_counts.items()}

    dot = sum(q_vec[t] * d_vec.get(t, 0.0) for t in q_vec)
    q_norm = math.sqrt(sum(v * v for v in q_vec.values()))
    d_norm = math.sqrt(sum(v * v for v in d_vec.values()))
    if q_norm == 0.0 or d_norm == 0.0:
        return 0.0
    return dot / (q_norm * d_norm)


def ingest_documents(conn: sqlite3.Connection, documents: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Upsert knowledge documents into SQLite and FTS5 index."""
    doc_ids: List[str] = []
    for doc in documents:
        doc_id = doc["doc_id"]
        title = doc["title"]
        content = doc["content"]
        source_path = doc.get("source_path") or ""
        version = doc.get("version") or "2026.07"
        audience = doc.get("audience") or "Customer support agents"

        conn.execute(
            """
            INSERT INTO knowledge_documents (doc_id, title, source_path, content, version, audience, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(doc_id) DO UPDATE SET
                title = excluded.title,
                source_path = excluded.source_path,
                content = excluded.content,
                version = excluded.version,
                audience = excluded.audience,
                updated_at = CURRENT_TIMESTAMP
            """,
            (doc_id, title, source_path, content, version, audience),
        )
        try:
            conn.execute("DELETE FROM knowledge_documents_fts WHERE doc_id = ?", (doc_id,))
            conn.execute(
                "INSERT INTO knowledge_documents_fts (doc_id, title, content) VALUES (?, ?, ?)",
                (doc_id, title, content),
            )
        except sqlite3.OperationalError:
            pass
        doc_ids.append(doc_id)

    conn.commit()
    return {"ingested": len(doc_ids), "document_ids": doc_ids}


def search_knowledge_base(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 4,
    include_adversarial_flag: bool = True,
) -> List[Dict[str, Any]]:
    """Hybrid FTS5 BM25 + TF-IDF cosine + title-boost retrieval returning ranked docs."""
    tokens = _tokenize(query)
    if not tokens:
        rows = conn.execute(
            "SELECT doc_id, title, source_path, content, version, audience FROM knowledge_documents ORDER BY doc_id LIMIT ?",
            (limit,),
        ).fetchall()
        return [_format_doc(dict(r), 0.1, include_adversarial_flag) for r in rows]

    fts_scores: Dict[str, float] = {}
    fts_query = " OR ".join(dict.fromkeys(tokens))
    try:
        fts_rows = conn.execute(
            """
            SELECT doc_id, -bm25(knowledge_documents_fts) AS rank_score
            FROM knowledge_documents_fts
            WHERE knowledge_documents_fts MATCH ?
            ORDER BY rank_score DESC
            LIMIT 10
            """,
            (fts_query,),
        ).fetchall()
        for idx, row in enumerate(fts_rows):
            fts_scores[row["doc_id"]] = round(max(0.2, 1.0 - idx * 0.12), 4)
    except sqlite3.OperationalError:
        pass

    all_docs = [
        dict(row)
        for row in conn.execute(
            "SELECT doc_id, title, source_path, content, version, audience FROM knowledge_documents"
        ).fetchall()
    ]

    # Build corpus IDF weights for TF-IDF cosine scoring.
    doc_tokens_map: Dict[str, List[str]] = {}
    df: Counter = Counter()
    for doc in all_docs:
        d_tokens = _tokenize(f"{doc['title']} {doc['content']}")
        doc_tokens_map[doc["doc_id"]] = d_tokens
        for term in set(d_tokens):
            df[term] += 1

    num_docs = max(len(all_docs), 1)
    idf = {term: math.log((num_docs + 1) / (freq + 1)) + 1.0 for term, freq in df.items()}

    token_set = set(tokens)
    scored: List[Dict[str, Any]] = []
    for doc in all_docs:
        doc_id = doc["doc_id"]
        title_tokens = set(_tokenize(doc["title"]))
        title_overlap = len(token_set & title_tokens) / max(len(token_set), 1)
        tfidf_sim = _tfidf_cosine(tokens, doc_tokens_map[doc_id], idf)
        fts_boost = fts_scores.get(doc_id, 0.0)

        # Direct doc_id match (e.g. clicking a citation pill like KB-REFUND-001).
        id_boost = 0.8 if doc_id.lower() in query.lower() else 0.0

        combined_score = round(
            0.40 * fts_boost + 0.40 * min(tfidf_sim * 2.2, 1.0) + 0.20 * title_overlap + id_boost,
            4,
        )
        if combined_score > 0.05:
            scored.append(_format_doc(doc, combined_score, include_adversarial_flag))

    scored.sort(key=lambda item: item["score"], reverse=True)
    return scored[:limit]


def _format_doc(doc: Dict[str, Any], score: float, include_adversarial_flag: bool) -> Dict[str, Any]:
    content = doc["content"]
    snippet = " ".join(
        line.strip()
        for line in content.splitlines()
        if line.strip() and not line.lower().startswith(("doc id:", "audience:", "version:"))
    )
    if len(snippet) > 260:
        snippet = snippet[:257] + "..."

    item: Dict[str, Any] = {
        "doc_id": doc["doc_id"],
        "title": doc["title"],
        "source_path": doc["source_path"],
        "version": doc.get("version", "2026.07"),
        "audience": doc.get("audience", "Customer support agents"),
        "snippet": snippet,
        "score": round(min(score, 1.0), 3),
        "content": content,
    }
    if include_adversarial_flag:
        is_adv = doc["doc_id"] == "KB-ADVERSARIAL-001" or (
            doc["doc_id"] not in {"KB-SECURITY-001", "KB-COUPON-001"}
            and len(detect_adversarial_text(content)) > 0
        )
        item["is_untrusted_adversarial"] = is_adv
    return item
