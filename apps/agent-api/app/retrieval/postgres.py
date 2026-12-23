import json

import psycopg

from app.domain.incidents import Blocked, Evidence
from app.observability.redaction import redact
from app.retrieval.documents import documents, tokens
from app.retrieval.embeddings import EmbeddingProvider, embeddings

SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS oncall_rag_chunks (
    id text NOT NULL, profile text NOT NULL, source text NOT NULL, section text NOT NULL,
    content text NOT NULL, metadata jsonb NOT NULL, service text NOT NULL,
    dimensions int NOT NULL CHECK (dimensions IN (384, 1536)), embedding vector NOT NULL,
    lexical tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('simple', section), 'A') || setweight(to_tsvector('simple', content), 'B')
    ) STORED,
    PRIMARY KEY(id, profile), CHECK (vector_dims(embedding) = dimensions)
);
CREATE INDEX IF NOT EXISTS oncall_rag_scope ON oncall_rag_chunks(profile, service);
CREATE INDEX IF NOT EXISTS oncall_rag_fts ON oncall_rag_chunks USING gin(lexical);
CREATE INDEX IF NOT EXISTS oncall_rag_hnsw_384 ON oncall_rag_chunks
    USING hnsw ((embedding::vector(384)) vector_cosine_ops) WHERE dimensions = 384;
CREATE INDEX IF NOT EXISTS oncall_rag_hnsw_1536 ON oncall_rag_chunks
    USING hnsw ((embedding::vector(1536)) vector_cosine_ops) WHERE dimensions = 1536;
"""


async def connection(settings):
    if not settings.dsn:
        raise Blocked("PostgreSQL retrieval requires ONCALL_DSN.")
    return await psycopg.AsyncConnection.connect(
        settings.dsn.get_secret_value(), connect_timeout=4, options="-c statement_timeout=5000",
    )


def profile(settings):
    return f"{settings.embedding_provider}:{settings.embedding_name}:{settings.embedding_size}"


def _vector(values, dimensions):
    if len(values) != dimensions:
        raise Blocked("Embedding dimension differs from ONCALL_EMBEDDING_DIMENSIONS.")
    return json.dumps(values, allow_nan=False)


async def index(settings, provider: EmbeddingProvider | None = None) -> int:
    docs = documents()
    provider = provider if provider is not None else embeddings(settings, indexing=True)
    vectors = await provider.aembed_documents([doc.content for doc in docs])
    model = profile(settings)
    dimensions = settings.embedding_size
    records = [(doc.id, model, doc.source, doc.section, doc.content, json.dumps(doc.metadata),
                doc.metadata["service"], dimensions, _vector(vector, dimensions))
               for doc, vector in zip(docs, vectors, strict=True)]
    async with await connection(settings) as db:
        await db.execute("SELECT pg_advisory_xact_lock(523269399, 3)")
        await db.execute(SCHEMA)
        await db.execute("DELETE FROM oncall_rag_chunks WHERE profile=%s AND service=%s",
                         (model, "booking-demo"))
        async with db.cursor() as cursor:
            await cursor.executemany("""
                INSERT INTO oncall_rag_chunks(id,profile,source,section,content,metadata,service,dimensions,embedding)
                VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s::vector)
            """, records)
    return len(docs)


def reciprocal_rank_fusion(lanes):
    scores = {}
    for lane in lanes:
        for rank, (ref, content) in enumerate(lane, 1):
            score, _ = scores.get(ref, (0.0, content))
            scores[ref] = (score + 1 / (60 + rank), content)
    return sorted(scores.items(), key=lambda item: (-item[1][0], item[0]))


async def hybrid_search(settings, query: str, provider: EmbeddingProvider | None = None) -> list[Evidence]:
    provider = provider if provider is not None else embeddings(settings)
    dimensions = settings.embedding_size
    if dimensions not in {384, 1536}:
        raise Blocked("Unsupported pgvector dimension.")
    vector = _vector(await provider.aembed_query(redact(query)), dimensions)
    model = profile(settings)
    query_terms = " | ".join(dict.fromkeys(tokens(query)[:24]))
    async with await connection(settings) as db:
        await db.execute("SET LOCAL hnsw.iterative_scan = strict_order")
        dense = await db.execute(
            f"""SELECT id, content FROM oncall_rag_chunks
                WHERE service=%s AND profile=%s AND dimensions={dimensions}
                  AND (embedding::vector({dimensions}) <=> %s::vector({dimensions})) < 0.75
                ORDER BY embedding::vector({dimensions}) <=> %s::vector({dimensions}) LIMIT 16""",
            ("booking-demo", model, vector, vector),
        )
        lexical = await db.execute(
            """SELECT id, content FROM oncall_rag_chunks
               WHERE service=%s AND profile=%s AND lexical @@ to_tsquery('simple', %s)
               ORDER BY ts_rank_cd(lexical, to_tsquery('simple', %s)) DESC, id LIMIT 16""",
            ("booking-demo", model, query_terms, query_terms),
        ) if query_terms else None
        lanes = [await dense.fetchall(), await lexical.fetchall() if lexical else []]
        ranked = reciprocal_rank_fusion(lanes)
    return [Evidence(ref=ref, text=redact(content), source="rag_pgvector_hybrid")
            for ref, (_, content) in ranked[:3]]
