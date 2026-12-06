"""Persistent HNSW index for the mall knowledge vectors."""

import asyncio
from array import array

import asyncpg


DIMENSIONS = 2048


def vector_argument(vector: array) -> str:
    if len(vector) != DIMENSIONS:
        raise ValueError(f"Expected a {DIMENSIONS}-dimensional embedding, got {len(vector)}")
    return "[" + ",".join(map(str, vector)) + "]"


DDL = """
CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;
CREATE SCHEMA IF NOT EXISTS rag;
CREATE TABLE IF NOT EXISTS rag.knowledge_vectors (
    namespace text NOT NULL,
    document_id text NOT NULL,
    content_hash text NOT NULL,
    content_key text NOT NULL,
    embedding public.halfvec(2048) NOT NULL,
    PRIMARY KEY (namespace, document_id)
);
CREATE INDEX IF NOT EXISTS knowledge_vectors_hnsw
    ON rag.knowledge_vectors USING hnsw (embedding public.halfvec_cosine_ops)
    WITH (m = 16, ef_construction = 100);
"""

UPSERT = """
INSERT INTO rag.knowledge_vectors(namespace, document_id, content_hash, content_key, embedding)
VALUES ($1, $2, $3, $4, $5::text::public.halfvec)
ON CONFLICT (namespace, document_id) DO UPDATE SET
    content_hash = EXCLUDED.content_hash,
    content_key = EXCLUDED.content_key,
    embedding = EXCLUDED.embedding
WHERE knowledge_vectors.content_hash IS DISTINCT FROM EXCLUDED.content_hash
"""

QUERY = """
SELECT document_id, 1 - (embedding OPERATOR(public.<=>) $1::text::public.halfvec) AS score
FROM rag.knowledge_vectors
WHERE content_key = ANY($2::text[])
ORDER BY embedding OPERATOR(public.<=>) $1::text::public.halfvec
LIMIT $3
"""


class PgvectorStore:
    def __init__(self, dsn: str):
        self.dsn = dsn
        self._pool: asyncpg.Pool | None = None
        self._start_lock = asyncio.Lock()
        self.ready_namespaces: set[str] = set()

    async def start(self) -> None:
        async with self._start_lock:
            if self._pool is not None:
                return
            pool = await asyncpg.create_pool(
                self.dsn, min_size=1, max_size=4,
                timeout=5, command_timeout=15,
                server_settings={
                    "enable_seqscan": "off",
                    "hnsw.ef_search": "48",
                    "hnsw.iterative_scan": "strict_order",
                },
            )
            try:
                async with pool.acquire() as conn, conn.transaction():
                    await conn.execute("SELECT pg_advisory_xact_lock(57402581)")
                    await conn.execute(DDL)
            except BaseException:
                pool.terminate()
                raise
            self._pool = pool

    async def close(self) -> None:
        if self._pool is not None:
            pool, self._pool = self._pool, None
            self.ready_namespaces.clear()
            await pool.close()

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("PostgreSQL vector store is not initialized")
        return self._pool

    async def hashes(self, namespace: str) -> dict[str, str]:
        rows = await self._pool.fetch(
            "SELECT document_id, content_hash FROM rag.knowledge_vectors WHERE namespace = $1",
            namespace,
        )
        if rows:
            self.ready_namespaces.add(namespace)
        return {row["document_id"]: row["content_hash"] for row in rows}

    async def upsert(self, namespace: str, vectors: dict[str, tuple[str, array]]) -> None:
        if not vectors:
            return
        records = [
            (namespace, doc_id, digest, f"{namespace}:{doc_id}:{digest}", vector_argument(vector))
            for doc_id, (digest, vector) in vectors.items()
        ]
        await self._pool.executemany(UPSERT, records)
        self.ready_namespaces.add(namespace)

    async def delete(self, namespace: str, document_ids: set[str]) -> None:
        if document_ids:
            await self._pool.execute(
                "DELETE FROM rag.knowledge_vectors WHERE namespace = $1 AND document_id = ANY($2::text[])",
                namespace, sorted(document_ids),
            )

    async def query(
        self, vector: array, keys: list[str], limit: int,
    ) -> list[tuple[str, float]]:
        argument = vector_argument(vector)
        rows = await self._pool.fetch(QUERY, argument, keys, limit)
        return [(row["document_id"], row["score"]) for row in rows]
