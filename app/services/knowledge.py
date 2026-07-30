from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, replace as dataclass_replace
from typing import Hashable

from pypdf import PdfReader
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models.entities import KnowledgeChunk
from app.services.local_rag_models import LocalRagModels
from app.services.vector_store import (
    DEGRADED_RETRIEVAL_LABEL,
    FALLBACK_RETRIEVAL_LABEL,
    PRIMARY_RETRIEVAL_LABEL,
    ChromaKnowledgeStore,
)


# 负责知识库业务：
# 文档切块
# 知识入库
# BM25 检索
# 向量检索
# 分数融合
# 本地重排
# 最佳 Chunk 邻居扩展
# PDF 解析



logger = logging.getLogger(__name__)


@dataclass
class SearchResult:
    chunk_id: int | None
    source: str
    content: str
    score: float
    vector_score_raw: float | None = None
    bm25_score_raw: float | None = None
    vector_score_normalized: float | None = None
    bm25_score_normalized: float | None = None
    fused_score: float | None = None
    rerank_score: float | None = None
    embedding_provider: str | None = None
    embedding_model: str | None = None
    reranker_model: str | None = None


@dataclass
class RetrievalCandidate:
    result: SearchResult
    vector_score: float = 0.0
    bm25_score: float = 0.0

#核心
class KnowledgeService:
    def __init__(self, db: Session, settings: Settings):
        self.db = db
        self.settings = settings
        self.local_models = LocalRagModels(settings)
        self.vector_store = ChromaKnowledgeStore(settings, self.local_models)

    def count(self) -> int:
        return self.db.query(KnowledgeChunk).count()

    def ensure_source(self, source: str, content: str) -> int:
        chunks = chunk_text(content, self.settings.knowledge_chunk_size, self.settings.knowledge_chunk_overlap)
        existing = [
            chunk.content
            for chunk in self.db.query(KnowledgeChunk)
            .filter(KnowledgeChunk.source == source)
            .order_by(KnowledgeChunk.source_index.asc())
            .all()
        ]
        if existing == chunks:
            return len(existing)
        return self.ingest(source, content)

    def status(self) -> dict:
        vector_chunks = None
        vector_error = getattr(self.vector_store, "error", "")
        if self.vector_store.can_embed:
            try:
                vector_chunks = self.vector_store.count()
            except Exception as exc:
                vector_error = f"{type(exc).__name__}: {exc}"
        return {
            "retrievalOrder": [
                PRIMARY_RETRIEVAL_LABEL,
                f"{FALLBACK_RETRIEVAL_LABEL} when OPENAI embedding is unavailable",
                f"{DEGRADED_RETRIEVAL_LABEL} when vector models are unavailable",
            ],
            "primaryRetrieval": PRIMARY_RETRIEVAL_LABEL,
            "fallbackRetrieval": FALLBACK_RETRIEVAL_LABEL,
            "degradedRetrieval": DEGRADED_RETRIEVAL_LABEL,
            "databaseChunks": self.count(),
            "vectorEnabled": self.settings.knowledge_vector_enabled,
            "vectorAvailable": self.vector_store.can_embed,
            "vectorRequired": self.settings.knowledge_vector_required,
            "embeddingProvider": self.vector_store.embedding_provider,
            "embeddingModel": self.vector_store.embedding_model,
            "openaiEmbeddingModel": self.settings.openai_embedding_model,
            "localEmbeddingEnabled": self.settings.local_embedding_enabled,
            "localEmbeddingModel": self.settings.local_embedding_model,
            "localEmbeddingLoaded": self.local_models.embedding_loaded,
            "vectorChunks": vector_chunks,
            "chromaPersistDir": self.settings.chroma_persist_dir,
            "chromaCollectionName": self.settings.chroma_collection_name,
            "chromaSnapshotDir": self.settings.chroma_snapshot_dir,
            "candidateK": self.settings.knowledge_candidate_k,
            "hybridVectorWeight": self.settings.knowledge_hybrid_vector_weight,
            "hybridBm25Weight": self.settings.knowledge_hybrid_bm25_weight,
            "rerankEnabled": self.settings.knowledge_rerank_enabled,
            "rerankRequired": self.settings.knowledge_rerank_required,
            "reranker": "local FastEmbed CrossEncoder",
            "localRerankerEnabled": self.settings.local_reranker_enabled,
            "localRerankerModel": self.settings.local_reranker_model,
            "localRerankerLoaded": self.local_models.reranker_loaded,
            "localModelCacheDir": str(self.local_models.cache_dir),
            "localModelCachePresent": self.local_models.cache_present,
            "localModelCacheSizeBytes": self.local_models.cache_size_bytes,
            "localEmbeddingError": self.local_models.embedding_error,
            "localRerankerError": self.local_models.reranker_error,
            "vectorError": vector_error,
        }

    def rebuild_vector_index(self) -> int:
        if not self.vector_store.can_embed:
            raise RuntimeError(getattr(self.vector_store, "error", "") or "Chroma 向量库不可用")
        rows = self.db.query(KnowledgeChunk).order_by(KnowledgeChunk.source.asc(), KnowledgeChunk.source_index.asc()).all()
        self._sync_vector_chunks(rows)
        self.db.commit()
        return len(rows)

    def backup_vector_index(self) -> str:
        if not self.vector_store.can_embed:
            raise RuntimeError(getattr(self.vector_store, "error", "") or "Chroma 向量库不可用")
        snapshot = self.vector_store.snapshot()
        if snapshot is None:
            raise RuntimeError("Chroma 持久化目录不存在，无法生成快照")
        return snapshot

    def ingest(self, source: str, content: str) -> int:
        chunks = chunk_text(content, self.settings.knowledge_chunk_size, self.settings.knowledge_chunk_overlap)
        self._delete_vector_source(source)
        self.db.query(KnowledgeChunk).filter(KnowledgeChunk.source == source).delete()
        rows = []
        for index, chunk in enumerate(chunks):
            row = KnowledgeChunk(source=source, source_index=index, content=chunk)
            self.db.add(row)
            rows.append(row)
        self.db.flush()
        self._index_vector_chunks(rows)
        self.db.commit()
        return len(chunks)

    def ingest_file(self, filename: str, data: bytes) -> int:
        lower = filename.lower()
        if lower.endswith(".pdf"):
            text = extract_pdf(data)
        else:
            text = data.decode("utf-8", errors="ignore")
        return self.ingest(filename, text)


# Chroma Vector
# +
# BM25
# → 分数归一化
# → 0.65/0.35 融合
# → 本地 rerank
# → Top-K
# → 最佳 Chunk 前后邻居扩展



    def retrieve(self, query: str, top_k: int | None = None) -> list[SearchResult]:
        top_k = top_k or self.settings.knowledge_top_k
        candidate_k = self._candidate_k(top_k)
        chunks = self.db.query(KnowledgeChunk).all()
        # Primary retrieval now uses hybrid recall: semantic vector candidates
        # plus BM25 keyword candidates, followed by deterministic local rerank.
        vector_results = self._retrieve_vector(query, candidate_k)
        bm25_results = self._retrieve_bm25(query, candidate_k, chunks)
        ranked = self._fuse_and_rerank(query, vector_results, bm25_results, top_k)
        if ranked:
            return self._expand_best(ranked, top_k)
        return []

    def _retrieve_bm25(self, query: str, top_k: int, chunks: list[KnowledgeChunk] | None = None) -> list[SearchResult]:
        chunks = chunks if chunks is not None else self.db.query(KnowledgeChunk).all()
        scores = bm25_scores(query, chunks)
        ranked = [
            SearchResult(chunk.id, chunk.source, chunk.content, scores.get(chunk.id, 0.0))
            for chunk in chunks
            if chunk.id is not None and scores.get(chunk.id, 0.0) > 0
        ]
        ranked.sort(key=lambda item: item.score, reverse=True)
        return ranked[:top_k]

    def _fuse_and_rerank(
        self,
        query: str,
        vector_results: list[SearchResult],
        bm25_results: list[SearchResult],
        top_k: int,
    ) -> list[SearchResult]:
        candidates: dict[Hashable, RetrievalCandidate] = {}
        vector_scores = {result_key(item): item.score for item in vector_results if item.score > 0}
        bm25_scores_by_key = {result_key(item): item.score for item in bm25_results if item.score > 0}
        normalized_vector = normalize_scores(vector_scores)
        normalized_bm25 = normalize_scores(bm25_scores_by_key)

        for item in [*vector_results, *bm25_results]:
            key = result_key(item)
            candidate = candidates.get(key)
            if candidate is None:
                candidate = RetrievalCandidate(result=item)
                candidates[key] = candidate
            candidate.vector_score = max(candidate.vector_score, normalized_vector.get(key, 0.0))
            candidate.bm25_score = max(candidate.bm25_score, normalized_bm25.get(key, 0.0))

        if not candidates:
            return []

        vector_weight = max(0.0, self.settings.knowledge_hybrid_vector_weight) if vector_results else 0.0
        bm25_weight = max(0.0, self.settings.knowledge_hybrid_bm25_weight)
        if vector_weight == 0.0 and bm25_weight == 0.0:
            bm25_weight = 1.0
        total_weight = vector_weight + bm25_weight

        fused = []
        for candidate in candidates.values():
            key = result_key(candidate.result)
            score = (
                candidate.vector_score * vector_weight
                + candidate.bm25_score * bm25_weight
            ) / total_weight
            fused.append(
                replace_score(
                    candidate.result,
                    score,
                    vector_score_raw=vector_scores.get(key),
                    bm25_score_raw=bm25_scores_by_key.get(key),
                    vector_score_normalized=candidate.vector_score,
                    bm25_score_normalized=candidate.bm25_score,
                    fused_score=score,
                    embedding_provider=self.vector_store.embedding_provider if vector_results else None,
                    embedding_model=self.vector_store.embedding_model if vector_results else None,
                )
            )

        fused.sort(key=lambda item: item.score, reverse=True)
        fused = fused[:self._candidate_k(top_k)]
        return self._rerank(query, fused, top_k)

    def _rerank(self, query: str, candidates: list[SearchResult], top_k: int) -> list[SearchResult]:
        if not self.settings.knowledge_rerank_enabled:
            return candidates[:top_k]
        try:
            scores = self.local_models.rerank(query, [item.content for item in candidates])
            if len(scores) != len(candidates):
                raise ValueError("Local reranker response count did not match retrieval candidates.")
            if any(not math.isfinite(score) for score in scores):
                raise ValueError("Local reranker returned a non-finite score.")
        except Exception as exc:
            if self.settings.knowledge_rerank_required:
                raise
            logger.warning(
                "Local reranker %s failed; keeping fused retrieval order without rule-based rerank: %s",
                self.settings.local_reranker_model,
                exc,
            )
            return candidates[:top_k]
        reranked = [
            (
                replace_score(
                    item,
                    score,
                    rerank_score=score,
                    reranker_model=self.settings.local_reranker_model,
                ),
                item.score,
            )
            for item, score in zip(candidates, scores)
        ]
        reranked.sort(key=lambda pair: (pair[0].score, pair[1]), reverse=True)
        reranked_results = [item for item, _ in reranked]
        return reranked_results[:top_k]

    def _candidate_k(self, top_k: int) -> int:
        return max(top_k, self.settings.knowledge_candidate_k)

    def _retrieve_vector(self, query: str, top_k: int) -> list[SearchResult]:
        if not self.vector_store.can_embed:
            return []
        try:
            query_embedding = self.vector_store.embed_query(query)
            embedding_identity = self.vector_store.embedding_identity
            self._ensure_vector_index()
            if self.vector_store.embedding_identity != embedding_identity:
                query_embedding = self.vector_store.embed_query(query)
            hits = self.vector_store.query(query_embedding, top_k)
        except Exception as exc:
            self._handle_vector_error("retrieve", exc)
            return []
        results = []
        for hit in hits:
            chunk = self.db.get(KnowledgeChunk, hit.chunk_id) if hit.chunk_id is not None else None
            results.append(
                SearchResult(
                    chunk.id if chunk is not None else hit.chunk_id,
                    chunk.source if chunk is not None else hit.source,
                    chunk.content if chunk is not None else hit.content,
                    hit.score,
                )
            )
        return results

    def _ensure_vector_index(self) -> None:
        rows = self.db.query(KnowledgeChunk).order_by(KnowledgeChunk.source.asc(), KnowledgeChunk.source_index.asc()).all()
        if not rows:
            return
        if (
            self.vector_store.count() == len(rows)
            and all(
                parse_embedding(row.embedding_json, self.vector_store.embedding_identity) is not None
                for row in rows
            )
            and self.vector_store.has_exact_chunk_ids(rows)
        ):
            return
        self._sync_vector_chunks(rows)
        self.db.commit()

    def _delete_vector_source(self, source: str) -> None:
        if not self.vector_store.can_embed:
            return
        try:
            self.vector_store.delete_source(source)
        except Exception as exc:
            self._handle_vector_error("delete_source", exc)

    def _index_vector_chunks(self, chunks: list[KnowledgeChunk]) -> None:
        if not chunks or not self.vector_store.can_embed:
            return
        try:
            embeddings = self._embeddings_for_chunks(chunks)
            for chunk, embedding in zip(chunks, embeddings):
                chunk.embedding_json = serialize_embedding(self.vector_store.embedding_identity, embedding)
            self.vector_store.upsert_chunks(chunks, embeddings)
        except Exception as exc:
            self._handle_vector_error("index", exc)

    def _sync_vector_chunks(self, chunks: list[KnowledgeChunk]) -> None:
        if not chunks or not self.vector_store.can_embed:
            return
        try:
            embeddings = self._embeddings_for_chunks(chunks)
            for chunk, embedding in zip(chunks, embeddings):
                chunk.embedding_json = serialize_embedding(self.vector_store.embedding_identity, embedding)
            self.vector_store.sync_chunks(chunks, embeddings)
        except Exception as exc:
            self._handle_vector_error("sync", exc)

    def _embeddings_for_chunks(self, chunks: list[KnowledgeChunk]) -> list[list[float]]:
        starting_identity = self.vector_store.embedding_identity
        embeddings: list[list[float] | None] = []
        missing_indexes = []
        missing_texts = []
        for index, chunk in enumerate(chunks):
            embedding = parse_embedding(chunk.embedding_json, starting_identity)
            embeddings.append(embedding)
            if embedding is None:
                missing_indexes.append(index)
                missing_texts.append(chunk.content)
        if missing_texts:
            new_embeddings = self.vector_store.embed_documents(missing_texts)
            if self.vector_store.embedding_identity != starting_identity:
                return self.vector_store.embed_documents([chunk.content for chunk in chunks])
            for index, embedding in zip(missing_indexes, new_embeddings):
                embeddings[index] = embedding
        resolved = [embedding for embedding in embeddings if embedding is not None]
        if len(resolved) != len(chunks):
            raise ValueError("Embedding response count did not match knowledge chunks.")
        return resolved

    def _handle_vector_error(self, action: str, exc: Exception) -> None:
        if self.settings.knowledge_vector_required:
            raise exc
        logger.warning(
            "%s %s failed; falling back to %s: %s",
            PRIMARY_RETRIEVAL_LABEL,
            action,
            DEGRADED_RETRIEVAL_LABEL,
            exc,
        )

    def _expand_best(self, ranked: list[SearchResult], top_k: int) -> list[SearchResult]:
        if not ranked:
            return []
        best = ranked[0]
        expanded = self._expand(best)
        results = [expanded]
        for item in ranked[1:]:
            if item.chunk_id != expanded.chunk_id and len(results) < top_k:
                results.append(item)
        return results

    def _expand(self, result: SearchResult) -> SearchResult:
        if result.chunk_id is None:
            return result
        chunk = self.db.get(KnowledgeChunk, result.chunk_id)
        if chunk is None:
            return result
        neighbors = (
            self.db.query(KnowledgeChunk)
            .filter(KnowledgeChunk.source == chunk.source)
            .filter(KnowledgeChunk.source_index >= max(0, chunk.source_index - 1))
            .filter(KnowledgeChunk.source_index <= chunk.source_index + 1)
            .order_by(KnowledgeChunk.source_index.asc())
            .all()
        )
        return dataclass_replace(result, content="\n\n".join(item.content for item in neighbors))


def chunk_text(content: str, size: int, overlap: int) -> list[str]:
    text = re.sub(r"\s+", " ", content or "").strip()
    if not text:
        return []
    chunks = []
    start = 0
    step = max(1, size - overlap)
    while start < len(text):
        chunks.append(text[start:start + size])
        start += step
    return chunks


def bm25_scores(query: str, chunks: list[KnowledgeChunk]) -> dict[int, float]:
    query_terms = counts(tokenize(query))
    if not query_terms or not chunks:
        return {}

    documents = []
    doc_freqs: dict[str, int] = {}
    for chunk in chunks:
        if chunk.id is None:
            continue
        token_counts = counts(tokenize(chunk.content))
        documents.append((chunk.id, token_counts, sum(token_counts.values())))
        for term in token_counts:
            doc_freqs[term] = doc_freqs.get(term, 0) + 1

    total_docs = len(documents)
    if total_docs == 0:
        return {}
    average_length = sum(length for _, _, length in documents) / total_docs or 1.0
    k1 = 1.5
    b = 0.75
    scores: dict[int, float] = {}

    for chunk_id, token_counts, doc_length in documents:
        score = 0.0
        length_norm = k1 * (1.0 - b + b * doc_length / average_length)
        for term, query_frequency in query_terms.items():
            term_frequency = token_counts.get(term, 0)
            if term_frequency == 0:
                continue
            doc_frequency = doc_freqs.get(term, 0)
            idf = math.log(1.0 + (total_docs - doc_frequency + 0.5) / (doc_frequency + 0.5))
            query_boost = 1.0 + math.log(query_frequency)
            score += idf * query_boost * (term_frequency * (k1 + 1.0)) / (term_frequency + length_norm)
        if score > 0:
            scores[chunk_id] = score
    return scores


def normalize_scores(scores: dict[Hashable, float]) -> dict[Hashable, float]:
    positives = [score for score in scores.values() if score > 0]
    if not positives:
        return {key: 0.0 for key in scores}
    lowest = min(positives)
    highest = max(positives)
    if math.isclose(lowest, highest):
        return {key: 1.0 if score > 0 else 0.0 for key, score in scores.items()}
    return {
        key: (score - lowest) / (highest - lowest) if score > 0 else 0.0
        for key, score in scores.items()
    }


def result_key(result: SearchResult) -> Hashable:
    return result.chunk_id if result.chunk_id is not None else (result.source, result.content)


def replace_score(result: SearchResult, score: float, **changes) -> SearchResult:
    return dataclass_replace(result, score=score, **changes)


def serialize_embedding(identity: str, embedding: list[float]) -> str:
    return json.dumps(
        {"identity": identity, "vector": embedding},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def parse_embedding(raw: str | None, identity: str | None = None) -> list[float] | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    if identity is not None and data.get("identity") != identity:
        return None
    vector = data.get("vector")
    if not isinstance(vector, list) or not vector:
        return None
    if not all(isinstance(item, (int, float)) for item in vector):
        return None
    return [float(item) for item in vector]


def tokenize(text: str) -> list[str]:
    words = re.findall(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]", text.lower())
    grams = words[:]
    compact = "".join(ch for ch in text.lower() if "\u4e00" <= ch <= "\u9fff")
    grams.extend(compact[i:i + 2] for i in range(max(0, len(compact) - 1)))
    return [item for item in grams if item.strip()]


def counts(values: list[str]) -> dict[str, int]:
    result: dict[str, int] = {}
    for value in values:
        result[value] = result.get(value, 0) + 1
    return result


def extract_pdf(data: bytes) -> str:
    from io import BytesIO

    reader = PdfReader(BytesIO(data))
    return "\n".join(page.extract_text() or "" for page in reader.pages)
