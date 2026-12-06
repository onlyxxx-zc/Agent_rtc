import asyncio
from array import array
from dataclasses import dataclass
from hashlib import sha256
import logging
from math import isfinite, sqrt
from pathlib import Path
import sqlite3
from contextlib import closing
import asyncpg
import httpx

from database import LocalKnowledge
from knowledge_catalog import Evidence
from services.pgvector_store import PgvectorStore

log = logging.getLogger(__name__)
CANDIDATE_LIMIT = 8


@dataclass(frozen=True)
class SearchResult:
    evidence: list[Evidence]
    lexical: tuple[str, ...] = ()
    semantic: tuple[tuple[str, float], ...] = ()
    mode: str = "keyword"

    def render(self) -> str:
        return "\n\n".join(item.render() for item in self.evidence)


def document_text(title: str, body: str) -> str:
    return f"{title}\n{body}"


def fingerprint(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def vector_namespace(path: Path, model: str) -> str:
    return fingerprint(f"{path.resolve()}|{model}")


def rrf(lexical: list[str], semantic: list[str]) -> list[str]:
    scores: dict[str, float] = {}
    for weight, results in ((1.2, lexical), (1.0, semantic)):
        for rank, document_id in enumerate(results, 1):
            scores[document_id] = scores.get(document_id, 0.0) + weight / (60 + rank)
    return sorted(scores, key=scores.__getitem__, reverse=True)


class ArkHybridRetrieval:
    def __init__(
        self, model: str, base_url: str, api_key: str, *,
        score_floor: float, store: PgvectorStore,
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.score_floor = score_floor
        self.store = store
        self._inflight = asyncio.Semaphore(4)

    async def embed(self, client: httpx.AsyncClient, text: str) -> array:
        response = await client.post(
            f"{self.base_url}/embeddings/multimodal",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={"model": self.model, "input": [{"type": "text", "text": text[:2500]}]},
            timeout=8.0,
        )
        response.raise_for_status()
        values = response.json()["data"]["embedding"]
        norm = sqrt(sum(value * value for value in values))
        if not values or not norm or not isfinite(norm):
            raise ValueError("Invalid Ark embedding")
        return array("f", (value / norm for value in values))

    def _read_legacy_vectors(self, path: Path) -> dict[str, tuple[str, array]]:
        with closing(sqlite3.connect(path)) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_embeddings'",
            ).fetchone():
                return {}
            return {
                document_id: (digest, array("f", vector))
                for document_id, digest, vector in db.execute(
                    "SELECT document_id, content_hash, vector FROM knowledge_embeddings WHERE model=?",
                    (self.model,),
                )
            }

    async def build(self, knowledge: LocalKnowledge, client: httpx.AsyncClient) -> int:
        await self.store.start()
        namespace = vector_namespace(knowledge.path, self.model)
        existing = await self.store.hashes(namespace)
        documents = await asyncio.to_thread(knowledge.documents)
        pending = []
        active_ids = set()
        for doc_id, title, _, body in documents:
            active_ids.add(doc_id)
            content = document_text(title, body)
            digest = fingerprint(content)
            if existing.get(doc_id) != digest:
                pending.append((doc_id, digest, content))
        legacy = await asyncio.to_thread(self._read_legacy_vectors, knowledge.path) if pending else {}
        updated = {}
        needs_embedding = []
        for doc_id, digest, content in pending:
            old = legacy.get(doc_id)
            if old and old[0] == digest:
                updated[doc_id] = (digest, old[1])
            else:
                needs_embedding.append((doc_id, digest, content))

        async def index_one(doc_id, digest, content):
            async with self._inflight:
                vector = await self.embed(client, content)
                return doc_id, (digest, vector)

        indexed = len(documents) - len(pending)
        for start in range(0, len(needs_embedding), 4):
            batch = await asyncio.gather(
                *(index_one(*item) for item in needs_embedding[start:start + 4]), return_exceptions=True,
            )
            for result in batch:
                if isinstance(result, Exception):
                    log.warning("Ark document embedding failed: %s", type(result).__name__)
                else:
                    doc_id, vector = result
                    updated[doc_id] = vector
            if len(updated) >= 24:
                await self.store.upsert(namespace, updated)
                indexed += len(updated)
                updated = {}
        if updated:
            await self.store.upsert(namespace, updated)
            indexed += len(updated)
        await self.store.delete(namespace, set(existing) - active_ids)
        return indexed

    async def search(
        self, knowledge: LocalKnowledge, query: str, client: httpx.AsyncClient, *,
        budget: float, limit: int = 3,
    ) -> SearchResult:
        candidates = await asyncio.to_thread(knowledge.keyword_candidates, query)
        return await self.search_candidates(
            vector_namespace(knowledge.path, self.model), candidates, client, budget=budget, limit=limit,
        )

    async def search_candidates(
        self, namespace: str, candidates, client: httpx.AsyncClient, *, budget: float, limit: int = 3,
    ) -> SearchResult:
        eligible, keywords, topics, semantic_query = candidates
        keywords = keywords[:CANDIDATE_LIMIT]

        def result(ordered, *, semantic=(), mode="keyword"):
            ranked = [eligible[doc_id] for doc_id in ordered]
            return SearchResult(LocalKnowledge.select_evidence(ranked, topics, limit), tuple(keywords), semantic, mode)

        if not semantic_query:
            return result(keywords)
        if not eligible or namespace not in self.store.ready_namespaces or self._inflight.locked():
            return result(keywords, mode="keyword_fallback")
        try:
            async with asyncio.timeout(budget):
                async with self._inflight:
                    vector = await self.embed(client, semantic_query)
                    keys = [
                        f"{namespace}:{doc_id}:{fingerprint(document_text(item.title, item.content))}"
                        for doc_id, item in eligible.items()
                    ]
                    scores = await self.store.query(vector, keys, CANDIDATE_LIMIT)
        except (TimeoutError, httpx.HTTPError, asyncpg.PostgresError, asyncpg.InterfaceError,
                OSError, KeyError, ValueError, TypeError) as exc:
            log.info("Semantic retrieval fallback: %s", type(exc).__name__)
            return result(keywords, mode="keyword_fallback")
        semantic = tuple(item for item in scores if item[1] >= self.score_floor)
        if not semantic:
            return result(keywords, mode="hybrid")
        ordered = rrf(keywords, [doc_id for doc_id, _ in semantic])
        return result(ordered, semantic=semantic, mode="hybrid")
