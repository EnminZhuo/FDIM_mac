"""Local deterministic Embedder, Reranker, and seed thoracic guideline corpus loader."""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

from fdim.core.config import PROJECT_ROOT
from fdim.core.schemas.workflow import M6EvidenceChunk

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")


def tokenize_medical_text(text: str) -> list[str]:
    """Tokenize mixed Chinese/English medical text into unigrams + Chinese bigrams."""
    lowered = text.lower()
    units = _TOKEN_RE.findall(lowered)
    tokens: list[str] = list(units)
    # Add character bigrams for adjacent Chinese characters to boost phrase precision
    for i in range(len(units) - 1):
        if len(units[i]) == 1 and len(units[i + 1]) == 1:
            tokens.append(units[i] + units[i + 1])
    return tokens


def load_seed_guideline_chunks(path: Path | None = None) -> list[M6EvidenceChunk]:
    """Load and validate open thoracic surgery guideline seed chunks."""
    corpus_path = path or (
        PROJECT_ROOT / "data" / "seed" / "guidelines" / "thoracic_guidelines.json"
    )
    raw_items = json.loads(corpus_path.read_text(encoding="utf-8"))
    return [M6EvidenceChunk.model_validate(item) for item in raw_items]


class LocalHashEmbedder:
    """Deterministic zero-dependency Embedder implementing core.protocols.Embedder."""

    def __init__(self, dim: int = 128) -> None:
        self._dim = dim

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self._dim
            tokens = tokenize_medical_text(text)
            for tok in tokens:
                digest = hashlib.sha256(tok.encode("utf-8")).digest()
                idx = int.from_bytes(digest[:4], "little") % self._dim
                sign = 1.0 if (digest[4] & 1) == 0 else -1.0
                vec[idx] += sign
            norm = math.sqrt(sum(v * v for v in vec))
            if norm > 0.0:
                vec = [v / norm for v in vec]
            vectors.append(vec)
        return vectors


class LocalLexicalReranker:
    """Deterministic lexical + bigram overlap reranker implementing core.protocols.Reranker."""

    def rerank(
        self,
        query: str,
        documents: list[str],
        top_k: int,
    ) -> list[tuple[int, float]]:
        q_tokens = set(tokenize_medical_text(query))
        if not q_tokens:
            return [(i, 0.0) for i in range(min(top_k, len(documents)))]

        scored: list[tuple[int, float]] = []
        for idx, doc in enumerate(documents):
            d_tokens = set(tokenize_medical_text(doc))
            overlap = q_tokens & d_tokens
            # Weight multi-char tokens (Chinese bigrams / English medical terms) higher
            weighted_hits = sum(2.0 if len(tok) >= 2 else 1.0 for tok in overlap)
            denom = sum(2.0 if len(tok) >= 2 else 1.0 for tok in q_tokens)
            score = weighted_hits / denom if denom > 0 else 0.0
            scored.append((idx, round(score, 6)))

        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        return scored[:top_k]
