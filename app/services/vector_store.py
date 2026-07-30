from __future__ import annotations

import hashlib
import importlib.util
import logging
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import httpx

from app.core.config import Settings
from app.models.entities import KnowledgeChunk
from app.services.local_rag_models import LocalRagModels


PRIMARY_RETRIEVAL_LABEL = "OpenAI embedding + Chroma vector + BM25 hybrid"
FALLBACK_RETRIEVAL_LABEL = "local FastEmbed embedding + Chroma vector + BM25 hybrid"
DEGRADED_RETRIEVAL_LABEL = "BM25 fused order without rule-based rerank"

logger = logging.getLogger(__name__)


class VectorStoreUnavailable(RuntimeError):
    pass


@dataclass
class VectorSearchHit:
    chunk_id: int | None
    source: str
    source_index: int
    content: str
    score: float


class ChromaKnowledgeStore:
    """Chroma store with OpenAI embeddings and a local FastEmbed fallback."""

    def __init__(self, settings: Settings, local_models: LocalRagModels | None = None):
        self.settings = settings
        self.local_models = local_models or LocalRagModels(settings)
        self.can_embed = False
        self.error = ""
        self.embedding_provider = "openai" if settings.openai_api_key else "local"

        if not settings.knowledge_vector_enabled:
            self.error = "Chroma 向量库未启用"
            return
        if not settings.openai_api_key and not settings.local_embedding_enabled:
            message = "缺少 OPENAI_API_KEY，且本地 embedding 兜底未启用"
            if settings.knowledge_vector_required:
                raise VectorStoreUnavailable(message)
            self.error = message
            return
        if (
            not settings.openai_api_key
            and settings.local_embedding_enabled
            and importlib.util.find_spec("fastembed") is None
        ):
            message = "缺少 fastembed 依赖，无法加载本地 embedding 兜底"
            if settings.knowledge_vector_required:
                raise VectorStoreUnavailable(message)
            self.error = message
            return
        try:
            import chromadb
        except ImportError as exc:
            if settings.knowledge_vector_required:
                raise VectorStoreUnavailable("缺少 chromadb 依赖，无法启用向量检索") from exc
            self.error = "缺少 chromadb 依赖，向量检索不可用"
            return

        persist_dir = self._resolve_path(settings.chroma_persist_dir)
        persist_dir.mkdir(parents=True, exist_ok=True)
        self.persist_dir = persist_dir
        self.client = chromadb.PersistentClient(path=str(persist_dir))
        self.collection = self._get_collection()
        self.can_embed = True

    @property
    def embedding_identity(self) -> str:
        if self.embedding_provider == "local":
            return f"fastembed:{self.settings.local_embedding_model}"
        return f"openai:{self.settings.openai_base_url}:{self.settings.openai_embedding_model}"

    @property
    def embedding_model(self) -> str:
        if self.embedding_provider == "local":
            return self.settings.local_embedding_model
        return self.settings.openai_embedding_model

    def upsert_chunks(self, chunks: list[KnowledgeChunk], embeddings: list[list[float]]) -> int:
        rows = [chunk for chunk in chunks if chunk.id is not None and chunk.content.strip()]
        if not rows:
            return 0
        ids = [self._id(int(chunk.id)) for chunk in rows]
        documents = [chunk.content for chunk in rows]
        metadatas = [
            {"db_id": int(chunk.id), "source": chunk.source, "source_index": int(chunk.source_index)}
            for chunk in rows
        ]
        self.collection.upsert(ids=ids, documents=documents, metadatas=metadatas, embeddings=embeddings)
        self.snapshot()
        return len(rows)

    def sync_chunks(self, chunks: list[KnowledgeChunk], embeddings: list[list[float]]) -> int:
        valid_ids = {self._id(int(chunk.id)) for chunk in chunks if chunk.id is not None}
        current_ids = set(self.collection.get().get("ids", []))
        stale_ids = sorted(current_ids - valid_ids)
        if stale_ids:
            self.collection.delete(ids=stale_ids)
        return self.upsert_chunks(chunks, embeddings)

    def has_exact_chunk_ids(self, chunks: list[KnowledgeChunk]) -> bool:
        valid_ids = {self._id(int(chunk.id)) for chunk in chunks if chunk.id is not None}
        current_ids = set(self.collection.get().get("ids", []))
        return current_ids == valid_ids

    def delete_source(self, source: str) -> None:
        if self.can_embed:
            self.collection.delete(where={"source": source})

    def query(self, query_embedding: list[float], top_k: int) -> list[VectorSearchHit]:
        result = self.collection.query(
            query_embeddings=[query_embedding],
            n_results=top_k,
            include=["documents", "metadatas", "distances"],
        )
        documents = (result.get("documents") or [[]])[0]
        metadatas = (result.get("metadatas") or [[]])[0]
        distances = (result.get("distances") or [[]])[0]
        hits = []
        for index, document in enumerate(documents):
            metadata = metadatas[index] if index < len(metadatas) else {}
            distance = float(distances[index]) if index < len(distances) else 1.0
            hits.append(
                VectorSearchHit(
                    chunk_id=int(metadata["db_id"]) if metadata.get("db_id") is not None else None,
                    source=str(metadata.get("source", "")),
                    source_index=int(metadata.get("source_index", 0)),
                    content=document or "",
                    score=1.0 / (1.0 + max(0.0, distance)),
                )
            )
        return hits

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not self.can_embed:
            raise VectorStoreUnavailable(self.error or "向量检索不可用")
        return self._embed_with_fallback(texts, query=False)

    def embed_query(self, query: str) -> list[float]:
        if not self.can_embed:
            raise VectorStoreUnavailable(self.error or "向量检索不可用")
        return self._embed_with_fallback([query], query=True)[0]

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Compatibility alias for existing callers that embed documents."""
        return self.embed_documents(texts)

    def snapshot(self) -> str | None:
        if not self.can_embed or not self.persist_dir.exists():
            return None
        snapshot_root = self._resolve_path(self.settings.chroma_snapshot_dir)
        snapshot_root.mkdir(parents=True, exist_ok=True)
        destination = snapshot_root / datetime.utcnow().strftime("%Y%m%d-%H%M%S-%f")
        shutil.copytree(self.persist_dir, destination)
        self._prune_snapshots(snapshot_root)
        return str(destination)

    def count(self) -> int:
        if not self.can_embed:
            return 0
        return int(self.collection.count())

    def _embed_with_fallback(self, texts: list[str], query: bool) -> list[list[float]]:
        if self.embedding_provider == "local":
            return self._embed_local(texts, query)
        try:
            return self._embed_openai(texts)
        except Exception as remote_exc:
            if not self.settings.local_embedding_enabled:
                raise
            logger.warning(
                "OpenAI embedding failed; switching to local model %s: %s",
                self.settings.local_embedding_model,
                remote_exc,
            )
            self._activate_provider("local")
            try:
                return self._embed_local(texts, query)
            except Exception as local_exc:
                raise VectorStoreUnavailable(
                    f"OpenAI embedding 失败 ({remote_exc})，本地 embedding 兜底也失败 ({local_exc})"
                ) from local_exc

    def _embed_local(self, texts: list[str], query: bool) -> list[list[float]]:
        if query:
            return self.local_models.embed_queries(texts)
        return self.local_models.embed_documents(texts)

    def _embed_openai(self, texts: list[str]) -> list[list[float]]:
        payload = {
            "model": self.settings.openai_embedding_model,
            "input": [text if text.strip() else " " for text in texts],
        }
        headers = {"Authorization": f"Bearer {self.settings.openai_api_key}"}
        response = httpx.post(
            f"{self.settings.openai_base_url}/embeddings",
            headers=headers,
            json=payload,
            timeout=self.settings.embedding_timeout_seconds,
        )
        response.raise_for_status()
        rows = sorted(response.json().get("data", []), key=lambda item: item.get("index", 0))
        embeddings = [row.get("embedding") for row in rows]
        if len(embeddings) != len(texts) or any(not embedding for embedding in embeddings):
            raise VectorStoreUnavailable("OpenAI embeddings 接口返回向量数量不匹配")
        return [[float(value) for value in embedding] for embedding in embeddings]

    def _get_collection(self):
        identity = self.embedding_identity
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:10]
        base = self.settings.chroma_collection_name[:52].rstrip("-_")
        collection_name = f"{base}-{digest}"
        return self.client.get_or_create_collection(
            name=collection_name,
            embedding_function=None,
            metadata={"hnsw:space": "cosine", "embedding_identity": identity},
        )

    def _activate_provider(self, provider: str) -> None:
        if provider == self.embedding_provider:
            return
        self.embedding_provider = provider
        self.collection = self._get_collection()

    def _resolve_path(self, value: str) -> Path:
        path = Path(value)
        return path if path.is_absolute() else self.settings.project_root / path

    def _prune_snapshots(self, snapshot_root: Path) -> None:
        keep = max(1, self.settings.chroma_snapshot_keep)
        snapshots = sorted([path for path in snapshot_root.iterdir() if path.is_dir()], reverse=True)
        for stale in snapshots[keep:]:
            shutil.rmtree(stale, ignore_errors=True)

    def _id(self, chunk_id: int) -> str:
        return f"knowledge-chunk-{chunk_id}"


ChromaKnowledgeVectorStore = ChromaKnowledgeStore
