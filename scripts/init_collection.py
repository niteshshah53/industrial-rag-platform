"""
Create the Qdrant collection without starting the API.

The API does the same at startup, so this is only useful for preparing or
checking a database by itself. Existing data is never changed or deleted.

Usage:
    docker compose exec app python -m scripts.init_collection
"""

import sys

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.logging import configure_logging
from app.db.qdrant_client import get_qdrant_client
from app.db.qdrant_repository import QdrantRepository


def main() -> int:
    settings = get_settings()
    configure_logging(settings)
    repo = QdrantRepository(
        client=get_qdrant_client(settings),
        collection_name=settings.qdrant_collection_name,
        vector_size=settings.embedding_dimensions,
    )
    try:
        repo.ensure_collection_exists()
    except AppError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    print(f"Collection '{settings.qdrant_collection_name}' is ready.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
