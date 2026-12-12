"""Search the Л.Е.С. collection in Qdrant from Flying RAG.

`search_documents(use_les_db=True)` sends the query here instead of LanceDB.
The section that turns it on, in config.yaml:

    les_integration:
      enabled: true
      qdrant_url: http://127.0.0.1:6333
      collection_name: les_rag

The query is embedded by Flying RAG's own embedder, so the collection has to
hold vectors of the same model and dimension.
"""
from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_URL = "http://127.0.0.1:6333"
DEFAULT_COLLECTION = "les_rag"


class LesBridgeError(RuntimeError):
    """Qdrant could not answer the query; the reason is in the message."""


def _les_config(config_path: str | None) -> dict:
    if config_path:
        import yaml

        with open(config_path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    else:
        from config_loader import load_config

        cfg = load_config() or {}
    section = cfg.get("les_integration") if isinstance(cfg, dict) else None
    return section if isinstance(section, dict) else {}


class LesQdrantBridge:
    def __init__(self, config_path: str | None = None, client=None):
        """Read les_integration from the runtime config.

        With no config_path this is the same file the server uses
        (FLYING_RAG_CONFIG / FLYING_RAG_HOME), not a config.yaml next to
        the code.
        """
        self.url = DEFAULT_URL
        self.collection_name = DEFAULT_COLLECTION
        self.enabled = False
        self.config_error = ""

        try:
            section = _les_config(config_path)
        except Exception as e:  # a broken config must not look like "disabled"
            self.config_error = f"{type(e).__name__}: {e}"
            logger.warning("Failed to load config for Qdrant bridge: %s", e)
            section = {}
        self.enabled = section.get("enabled") is True
        self.url = section.get("qdrant_url") or self.url
        self.collection_name = section.get("collection_name") or self.collection_name

        self.client = client
        if self.enabled and self.client is None:
            from qdrant_client import QdrantClient

            # Qdrant is reached directly. trust_env=False keeps this one client
            # off the system proxy; the bridge used to delete HTTP(S)_PROXY for
            # the whole server, which also cut Gemini and OpenRouter off the
            # proxy they need.
            self.client = QdrantClient(
                url=self.url, timeout=10.0, check_compatibility=False, trust_env=False
            )

    def _query(self, vector, query_filter, top_k):
        return self.client.query_points(
            collection_name=self.collection_name,
            query=vector,
            query_filter=query_filter,
            limit=top_k,
            with_payload=True,
        ).points

    def search(
        self,
        query_embedding: list[float],
        top_k: int = 5,
        folder_filter: Optional[str] = None,
        dataset: Optional[str] = None,
    ) -> list[dict]:
        """Hits from the collection. Raises LesBridgeError when Qdrant fails.

        It used to return [] on any error, which read as "nothing found".
        """
        if not self.enabled or not self.client:
            raise LesBridgeError("les_integration is not enabled")

        from qdrant_client.http import models

        must = []
        if dataset:
            # In Л.Е.С. the dataset is stored as dataset_id.
            must.append(models.FieldCondition(key="dataset_id", match=models.MatchValue(value=dataset)))
        if folder_filter:
            # Л.Е.С. stores only the file name, not the path.
            must.append(models.FieldCondition(key="file_name", match=models.MatchText(text=folder_filter)))
        query_filter = models.Filter(must=must) if must else None

        try:
            results = self._query(query_embedding, query_filter, top_k)
        except Exception as e:
            if "vector name" in str(e).lower() or "not found" in str(e).lower():
                # The collection may keep its vector under the name "text".
                try:
                    results = self._query(("text", query_embedding), query_filter, top_k)
                except Exception as inner_e:
                    raise LesBridgeError(f"{type(inner_e).__name__}: {inner_e}") from inner_e
            else:
                raise LesBridgeError(f"{type(e).__name__}: {e}") from e

        formatted_results = []
        for p in results:
            payload = p.payload or {}
            text = payload.get("text", "")
            file_name = payload.get("file_name", "")
            chunk_id = str(p.id)
            formatted_results.append({
                "chunk_id": chunk_id,
                "parent_id": chunk_id,  # Л.Е.С. has no parent chunks
                "doc_id": payload.get("doc_id", ""),
                "text": text,
                "child_text": text,
                "context_source": "les_qdrant",
                "context_chars": len(text),
                "source_path": file_name,  # only the file name is known
                "file_name": file_name,
                "section": payload.get("dataset_id", ""),
                "score": round(p.score, 4),
            })
        return formatted_results
