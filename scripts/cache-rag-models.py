import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import get_settings
from app.services.local_rag_models import LocalRagModels


def main() -> None:
    settings = get_settings()
    models = LocalRagModels(settings)
    models.embed_documents(["用于初始化本地知识库向量模型。"])
    models.rerank("初始化查询", ["用于初始化本地重排模型。"])
    print(f"Local RAG models are ready in {models.cache_dir}")


if __name__ == "__main__":
    main()
