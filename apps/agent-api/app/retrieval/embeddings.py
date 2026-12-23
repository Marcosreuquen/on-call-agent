import asyncio
from functools import lru_cache
from pathlib import Path
from typing import Protocol

from langchain_openai import OpenAIEmbeddings

from app.domain.incidents import Blocked


class EmbeddingProvider(Protocol):
    async def aembed_documents(self, texts: list[str]) -> list[list[float]]: ...
    async def aembed_query(self, text: str) -> list[float]: ...


@lru_cache(maxsize=4)
def _fastembed(name: str, cache: Path, local_only: bool):
    try:
        from fastembed import TextEmbedding
    except ImportError:
        raise Blocked("Install requirements-embeddings.txt for the local FastEmbed provider.") from None
    try:
        return TextEmbedding(model_name=name, cache_dir=str(cache), threads=2, local_files_only=local_only)
    except Exception:
        raise Blocked("FastEmbed model initialization failed. Verify the model name and preloaded cache.") from None


class FastEmbedProvider:
    def __init__(self, settings, local_only: bool):
        self.name = settings.embedding_name
        self.cache = settings.embedding_cache
        self.local_only = local_only

    def _embed(self, texts: list[str], query: bool):
        model = _fastembed(self.name, self.cache, self.local_only)
        vectors = model.query_embed(texts) if query else model.passage_embed(texts)
        return [vector.tolist() for vector in vectors]

    async def aembed_documents(self, texts):
        return await asyncio.to_thread(self._embed, texts, False)

    async def aembed_query(self, text):
        return (await asyncio.to_thread(self._embed, [text], True))[0]


def embeddings(settings, *, indexing=False) -> EmbeddingProvider:
    if not settings.dsn:
        raise Blocked("PostgreSQL retrieval requires ONCALL_DSN.")
    if settings.embedding_provider == "fastembed":
        return FastEmbedProvider(settings, local_only=not indexing)
    if not settings.openai_api_key:
        raise Blocked("OpenAI embeddings require OPENAI_API_KEY; choose FastEmbed or local lexical retrieval.")
    return OpenAIEmbeddings(model=settings.embedding_name, api_key=settings.openai_api_key,
                            dimensions=settings.embedding_size, request_timeout=10, max_retries=0)
