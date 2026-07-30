from __future__ import annotations

from pathlib import Path
from threading import RLock

from app.core.config import Settings


class LocalRagModelUnavailable(RuntimeError):
    pass


class LocalRagModels:
    """Lazy, CPU-friendly ONNX models used when remote RAG models are unavailable."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._embedding_model = None
        self._reranker_model = None
        self._embedding_lock = RLock()
        self._reranker_lock = RLock()
        self.embedding_error = ""
        self.reranker_error = ""

    @property
    def cache_dir(self) -> Path:
        value = Path(self.settings.local_rag_model_cache_dir)
        return value if value.is_absolute() else self.settings.project_root / value

    @property
    def embedding_loaded(self) -> bool:
        return self._embedding_model is not None

    @property
    def reranker_loaded(self) -> bool:
        return self._reranker_model is not None

    @property
    def cache_present(self) -> bool:
        return self._cache_size_bytes() > 0

    @property
    def cache_size_bytes(self) -> int:
        return self._cache_size_bytes()

    def _cache_size_bytes(self) -> int:
        if not self.cache_dir.exists():
            return 0
        total = 0
        seen: set[tuple[int, int]] = set()
        for path in self.cache_dir.rglob("*"):
            if not path.is_file():
                continue
            stat = path.stat()
            identity = (stat.st_dev, stat.st_ino)
            if identity in seen:
                continue
            seen.add(identity)
            total += stat.st_size
        return total

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        model = self._get_embedding_model()
        values = model.passage_embed(
            [text if text.strip() else " " for text in texts],
            batch_size=max(1, self.settings.local_embedding_batch_size),
        )
        return [[float(value) for value in vector] for vector in values]

    def embed_queries(self, texts: list[str]) -> list[list[float]]:
        model = self._get_embedding_model()
        values = model.query_embed(
            [text if text.strip() else " " for text in texts],
            batch_size=max(1, self.settings.local_embedding_batch_size),
        )
        return [[float(value) for value in vector] for vector in values]

    def rerank(self, query: str, documents: list[str]) -> list[float]:
        if not documents:
            return []
        model = self._get_reranker_model()
        scores = model.rerank(
            query,
            documents,
            batch_size=max(1, self.settings.local_reranker_batch_size),
        )
        return [float(score) for score in scores]

    def _get_embedding_model(self):
        if not self.settings.local_embedding_enabled:
            raise LocalRagModelUnavailable("本地 embedding 兜底未启用")
        if self._embedding_model is not None:
            return self._embedding_model
        with self._embedding_lock:
            if self._embedding_model is not None:
                return self._embedding_model
            try:
                from fastembed import TextEmbedding

                self.cache_dir.mkdir(parents=True, exist_ok=True)
                self._embedding_model = TextEmbedding(
                    model_name=self.settings.local_embedding_model,
                    cache_dir=str(self.cache_dir),
                    threads=self._threads(),
                    local_files_only=not self.settings.local_rag_allow_download,
                )
                self.embedding_error = ""
                return self._embedding_model
            except Exception as exc:
                self.embedding_error = f"{type(exc).__name__}: {exc}"
                raise LocalRagModelUnavailable(
                    f"本地 embedding 模型 {self.settings.local_embedding_model} 加载失败: {exc}"
                ) from exc

    def _get_reranker_model(self):
        if not self.settings.local_reranker_enabled:
            raise LocalRagModelUnavailable("本地 reranker 未启用")
        if self._reranker_model is not None:
            return self._reranker_model
        with self._reranker_lock:
            if self._reranker_model is not None:
                return self._reranker_model
            try:
                from fastembed.rerank.cross_encoder import TextCrossEncoder

                self.cache_dir.mkdir(parents=True, exist_ok=True)
                self._reranker_model = TextCrossEncoder(
                    model_name=self.settings.local_reranker_model,
                    cache_dir=str(self.cache_dir),
                    threads=self._threads(),
                    local_files_only=not self.settings.local_rag_allow_download,
                )
                self.reranker_error = ""
                return self._reranker_model
            except Exception as exc:
                self.reranker_error = f"{type(exc).__name__}: {exc}"
                raise LocalRagModelUnavailable(
                    f"本地 reranker 模型 {self.settings.local_reranker_model} 加载失败: {exc}"
                ) from exc

    def _threads(self) -> int | None:
        return self.settings.local_rag_threads if self.settings.local_rag_threads > 0 else None
