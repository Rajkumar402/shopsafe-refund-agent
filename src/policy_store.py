"""ChromaDB policy store (RAG) with deterministic local vector embeddings.

Uses a local hashed-token + bigram embedding passed explicitly via `embeddings=`
and `query_embeddings=` so real cosine vector storage works offline across
ChromaDB 0.5.x and 1.x with zero external model downloads or registry conflicts.
"""

from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path
from typing import Any

import chromadb

from src.config import DEFAULT_CHROMA_PATH, POLICY_FILE_PATH

COLLECTION_NAME = "refund_policy_chunks"
EMBEDDING_DIM = 384

STOP_WORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "are", "was", "were",
    "have", "has", "had", "will", "would", "can", "could", "should", "may",
    "not", "all", "any", "into", "about", "our", "your", "their", "they",
    "you", "its", "been", "only", "more", "than", "when", "where", "which",
    "what", "who", "also", "want", "need", "please", "order", "item",
})


def _tokenize(text: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9_]+", text.lower())
    filtered = [t for t in tokens if len(t) > 1 and t not in STOP_WORDS]
    bigrams = [f"{filtered[i]}_{filtered[i + 1]}" for i in range(len(filtered) - 1)]
    return filtered + bigrams


def embed_texts(texts: list[str], dim: int = EMBEDDING_DIM) -> list[list[float]]:
    """Deterministic, offline-safe hashed-token + bigram embeddings."""
    vectors: list[list[float]] = []
    for text in texts:
        vec = [0.0] * dim
        tokens = _tokenize(text)
        if tokens:
            for tok in tokens:
                digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
                idx = int.from_bytes(digest[:4], "little") % dim
                sign = 1.0 if (digest[4] & 1) == 0 else -1.0
                vec[idx] += sign
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            vec = [v / norm for v in vec]
        vectors.append(vec)
    return vectors


def load_policy_sections(policy_path: Path | str | None = None) -> list[dict[str, str]]:
    """Split markdown policy document into section-level chunks."""
    path = Path(policy_path) if policy_path else POLICY_FILE_PATH
    text = path.read_text(encoding="utf-8")
    sections: list[dict[str, str]] = []
    current_title = "Overview"
    current_lines: list[str] = []

    for line in text.splitlines():
        if line.startswith("## "):
            body = "\n".join(current_lines).strip()
            if body and current_title != "Overview":
                sections.append({
                    "id": re.sub(r"[^a-z0-9]+", "_", current_title.lower()).strip("_"),
                    "title": current_title,
                    "content": f"{current_title}\n{body}",
                })
            current_title = line[3:].strip()
            current_lines = []
        else:
            current_lines.append(line)

    body = "\n".join(current_lines).strip()
    if body and current_title != "Overview":
        sections.append({
            "id": re.sub(r"[^a-z0-9]+", "_", current_title.lower()).strip("_"),
            "title": current_title,
            "content": f"{current_title}\n{body}",
        })
    return sections


def _get_collection(
    chroma_path: Path | str | None = None,
    *,
    rebuild: bool = False,
    policy_path: Path | str | None = None,
):
    path = Path(chroma_path) if chroma_path else DEFAULT_CHROMA_PATH
    path.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(path=str(path))

    if rebuild:
        try:
            client.delete_collection(COLLECTION_NAME)
        except Exception:
            pass

    collection = client.get_or_create_collection(
        name=COLLECTION_NAME,
        metadata={"hnsw:space": "cosine"},
    )

    if collection.count() == 0:
        sections = load_policy_sections(policy_path)
        docs = [s["content"] for s in sections]
        collection.upsert(
            ids=[s["id"] for s in sections],
            documents=docs,
            embeddings=embed_texts(docs),
            metadatas=[{"title": s["title"]} for s in sections],
        )
    return collection


def index_policy(
    chroma_path: Path | str | None = None,
    policy_path: Path | str | None = None,
) -> int:
    """Rebuild the ChromaDB refund policy index and return chunk count."""
    col = _get_collection(chroma_path=chroma_path, rebuild=True, policy_path=policy_path)
    return col.count()


def query_policy(
    query: str,
    *,
    top_k: int = 3,
    chroma_path: Path | str | None = None,
    policy_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Retrieve the top-k relevant policy sections from ChromaDB."""
    col = _get_collection(chroma_path=chroma_path, policy_path=policy_path)
    count = col.count()
    if count == 0:
        return []
    n_results = max(1, min(top_k, count))
    res = col.query(query_embeddings=embed_texts([query]), n_results=n_results)

    ids = (res.get("ids") or [[]])[0]
    docs = (res.get("documents") or [[]])[0]
    metas = (res.get("metadatas") or [[]])[0]
    distances = (res.get("distances") or [[]])[0]

    matches: list[dict[str, Any]] = []
    for i, doc_id in enumerate(ids):
        dist = float(distances[i]) if i < len(distances) else 1.0
        # Chroma cosine distance is in [0, 2]; convert to intuitive similarity score
        score = round(max(0.0, 1.0 - dist), 3)
        matches.append({
            "id": doc_id,
            "title": str((metas[i] or {}).get("title", doc_id)) if i < len(metas) else doc_id,
            "content": docs[i] if i < len(docs) else "",
            "score": score,
        })
    return matches
