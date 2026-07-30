import unittest
from types import SimpleNamespace

from app.services.knowledge import (
    KnowledgeService,
    SearchResult,
    parse_embedding,
    serialize_embedding,
)
from app.services.vector_store import ChromaKnowledgeStore


class FakeLocalModels:
    def __init__(self, scores=None, error=None):
        self.scores = scores or []
        self.error = error

    def rerank(self, query, documents):
        if self.error:
            raise self.error
        return self.scores

    def embed_documents(self, texts):
        return [[0.1, 0.2] for _ in texts]

    def embed_queries(self, texts):
        return [[0.3, 0.4] for _ in texts]


class LocalRerankerTests(unittest.TestCase):
    def _service(self, models):
        service = KnowledgeService.__new__(KnowledgeService)
        service.settings = SimpleNamespace(
            knowledge_rerank_enabled=True,
            knowledge_rerank_required=False,
            local_reranker_model="BAAI/bge-reranker-base",
        )
        service.local_models = models
        return service

    def test_cross_encoder_scores_replace_rule_based_order(self):
        service = self._service(FakeLocalModels(scores=[-2.0, 4.0]))
        candidates = [
            SearchResult(1, "a", "first", 0.9),
            SearchResult(2, "b", "second", 0.1),
        ]

        ranked = service._rerank("query", candidates, 2)

        self.assertEqual([item.chunk_id for item in ranked], [2, 1])
        self.assertEqual([item.score for item in ranked], [4.0, -2.0])

    def test_model_failure_keeps_fused_order_without_rule_rerank(self):
        service = self._service(FakeLocalModels(error=RuntimeError("model unavailable")))
        candidates = [
            SearchResult(1, "a", "first", 0.9),
            SearchResult(2, "b", "second", 0.1),
        ]

        ranked = service._rerank("query", candidates, 2)

        self.assertEqual(ranked, candidates)


class EmbeddingFallbackTests(unittest.TestCase):
    def test_embedding_cache_is_scoped_to_model_identity(self):
        raw = serialize_embedding("fastembed:model-a", [0.1, 0.2])

        self.assertEqual(parse_embedding(raw, "fastembed:model-a"), [0.1, 0.2])
        self.assertIsNone(parse_embedding(raw, "fastembed:model-b"))
        self.assertIsNone(parse_embedding("[0.1, 0.2]", "fastembed:model-a"))

    def test_remote_failure_switches_to_local_embedding(self):
        store = ChromaKnowledgeStore.__new__(ChromaKnowledgeStore)
        store.settings = SimpleNamespace(
            local_embedding_enabled=True,
            local_embedding_model="BAAI/bge-small-zh-v1.5",
        )
        store.local_models = FakeLocalModels()
        store.embedding_provider = "openai"
        store._embed_openai = lambda texts: (_ for _ in ()).throw(RuntimeError("remote down"))
        store._activate_provider = lambda provider: setattr(store, "embedding_provider", provider)

        result = store._embed_with_fallback(["测试"], query=False)

        self.assertEqual(store.embedding_provider, "local")
        self.assertEqual(result, [[0.1, 0.2]])


if __name__ == "__main__":
    unittest.main()
