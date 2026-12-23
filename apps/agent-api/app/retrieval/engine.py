import asyncio

from app.config.settings import Settings, settings_from_env
from app.domain.incidents import Evidence
from app.retrieval.local import local_search
from app.retrieval.postgres import hybrid_search, index


async def search(settings: Settings, query: str, provider=None) -> list[Evidence]:
    if settings.rag == "local":
        return local_search(query)
    return await hybrid_search(settings, query, provider)


if __name__ == "__main__":
    print(f"Indexed {asyncio.run(index(settings_from_env()))} documents.")
