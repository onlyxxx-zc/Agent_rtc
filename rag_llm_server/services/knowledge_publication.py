"""PostgreSQL knowledge revisions and durable vector publication jobs."""

import asyncio
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
import json
import logging
from typing import Annotated, Callable, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from database import DOCUMENT_METADATA, LocalKnowledge
from knowledge_catalog import KnowledgeMetadata
from services.hybrid_retrieval import ArkHybridRetrieval, document_text, fingerprint
from services.pgvector_store import UPSERT, vector_argument

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 5

DDL = """
CREATE TABLE IF NOT EXISTS rag.knowledge_documents (
    document_id text PRIMARY KEY,
    latest_revision integer NOT NULL DEFAULT 0,
    active_revision integer
);
CREATE TABLE IF NOT EXISTS rag.knowledge_revisions (
    document_id text NOT NULL REFERENCES rag.knowledge_documents,
    revision integer NOT NULL,
    title text NOT NULL,
    keywords text NOT NULL,
    body text NOT NULL,
    metadata jsonb NOT NULL,
    content_hash text NOT NULL,
    PRIMARY KEY (document_id, revision)
);
CREATE TABLE IF NOT EXISTS rag.knowledge_publish_jobs (
    document_id text NOT NULL,
    revision integer NOT NULL,
    status text NOT NULL DEFAULT 'queued'
      CHECK (status IN ('queued', 'running', 'published', 'failed', 'superseded')),
    not_before date,
    run_after timestamptz NOT NULL DEFAULT now(),
    attempts integer NOT NULL DEFAULT 0,
    lease_token uuid,
    lease_until timestamptz,
    last_error text,
    PRIMARY KEY (document_id, revision),
    FOREIGN KEY (document_id, revision) REFERENCES rag.knowledge_revisions
);
CREATE INDEX IF NOT EXISTS knowledge_publish_jobs_due
    ON rag.knowledge_publish_jobs (run_after)
    WHERE status IN ('queued', 'running');
CREATE TABLE IF NOT EXISTS rag.knowledge_catalog_imports (source text PRIMARY KEY);
"""

INSERT_REVISION = """
INSERT INTO rag.knowledge_revisions
    (document_id, revision, title, keywords, body, metadata, content_hash)
VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7)
"""

DocumentId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}$")]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)]
Body = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2300)]
Topic = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,39}$")]


def knowledge_today() -> date:
    return datetime.now(timezone(timedelta(hours=8))).date()


class PublishKnowledge(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    title: Title
    body: Body
    keywords: str = Field(default="", max_length=3000, description="同义词用 | 分隔")
    kind: Literal["商品知识", "政策规则", "审核FAQ"]
    topics: list[Topic] = Field(default_factory=list, max_length=12)
    category: str = Field(default="全部", min_length=1, max_length=40)
    source: str = Field(min_length=1, max_length=180)
    valid_from: date | None = None
    valid_until: date | None = None
    sku: str = Field(default="", max_length=60)
    scope: str = Field(default="", max_length=60)
    expected_revision: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_dates(self):
        if self.valid_until and self.valid_until <= max(self.valid_from or date.min, knowledge_today()):
            raise ValueError("截止日期必须晚于生效日期和当前日期")
        self.sku = self.sku.upper()
        return self

    def metadata(self, revision: int) -> dict:
        return {
            **self.model_dump(
                mode="json",
                include={"kind", "topics", "category", "source", "valid_from", "valid_until", "sku", "scope"},
            ),
            "version": str(revision),
        }


class RevisionConflict(Exception):
    pass


def load_metadata(payload: str) -> KnowledgeMetadata:
    values = json.loads(payload)
    values["topics"] = tuple(values["topics"])
    for field in ("valid_from", "valid_until"):
        if values.get(field):
            values[field] = date.fromisoformat(values[field])
    return KnowledgeMetadata(**values)


class KnowledgePublication:
    def __init__(self, retriever: ArkHybridRetrieval, namespace: str):
        self.retriever = retriever
        self.vectors = retriever.store
        self.namespace = namespace
        self.changed = asyncio.Event()

    async def start(self, seed: Callable[[], LocalKnowledge]) -> None:
        await self.vectors.start()
        async with self.vectors.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(57402582)")
            await conn.execute(DDL)
            seeded = await conn.fetchval(
                "SELECT 1 FROM rag.knowledge_catalog_imports WHERE source = 'sqlite-v1'",
            )
            if not seeded:
                docs = await asyncio.to_thread(lambda: seed().documents())
                await conn.executemany(
                    "INSERT INTO rag.knowledge_documents VALUES ($1, 1, 1)", [(row[0],) for row in docs],
                )
                revisions = [
                    (doc_id, 1, title, keywords, body,
                     json.dumps(asdict(DOCUMENT_METADATA.get(
                         doc_id, KnowledgeMetadata("商品知识", (), source="SQLite 导入"),
                     )), default=str),
                     fingerprint(document_text(title, body)))
                    for doc_id, title, keywords, body in docs
                ]
                await conn.executemany(INSERT_REVISION, revisions)
                await conn.execute("INSERT INTO rag.knowledge_catalog_imports VALUES ('sqlite-v1')")
            # Existing vectors with matching hashes are reused, even after a restart.
            await conn.execute("""
                INSERT INTO rag.knowledge_publish_jobs(document_id, revision)
                SELECT r.document_id, r.revision
                FROM rag.knowledge_documents d
                JOIN rag.knowledge_revisions r ON (r.document_id, r.revision) = (d.document_id, d.active_revision)
                LEFT JOIN rag.knowledge_vectors v
                    ON v.namespace = $1 AND v.document_id = r.document_id AND v.content_hash = r.content_hash
                WHERE v.document_id IS NULL AND d.latest_revision = d.active_revision
                ON CONFLICT DO NOTHING
            """, self.namespace)
        await self.vectors.hashes(self.namespace)

    async def candidates(self, query: str):
        rows = await self.vectors.pool.fetch("""
            SELECT r.document_id, r.title, r.keywords, r.body, r.metadata
            FROM rag.knowledge_documents d
            JOIN rag.knowledge_revisions r ON (r.document_id, r.revision) = (d.document_id, d.active_revision)
            ORDER BY r.document_id
        """)
        records = [(r["document_id"], r["title"], r["keywords"], r["body"]) for r in rows]
        metadata = {r["document_id"]: load_metadata(r["metadata"]) for r in rows}
        return await asyncio.to_thread(LocalKnowledge.rank_candidates, query, records, metadata, as_of=knowledge_today())

    async def publish(self, document_id: str, body: PublishKnowledge) -> dict:
        async with self.vectors.pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO rag.knowledge_documents(document_id) VALUES ($1) ON CONFLICT DO NOTHING",
                document_id,
            )
            latest = await conn.fetchval(
                "SELECT latest_revision FROM rag.knowledge_documents WHERE document_id = $1 FOR UPDATE", document_id,
            )
            if body.expected_revision is not None and body.expected_revision != latest:
                raise RevisionConflict
            revision = latest + 1
            await conn.execute(
                INSERT_REVISION, document_id, revision, body.title, body.keywords, body.body,
                json.dumps(body.metadata(revision)), fingerprint(document_text(body.title, body.body)),
            )
            await self._supersede(conn, document_id)
            await conn.execute("""
                INSERT INTO rag.knowledge_publish_jobs(document_id, revision, not_before)
                VALUES ($1, $2, $3)
            """, document_id, revision, body.valid_from)
            await conn.execute(
                "UPDATE rag.knowledge_documents SET latest_revision = $2 WHERE document_id = $1", document_id, revision,
            )
        self.changed.set()
        return {"document_id": document_id, "revision": revision, "status": "queued"}

    async def _supersede(self, conn, document_id: str):
        await conn.execute("""
            UPDATE rag.knowledge_publish_jobs SET status = 'superseded', lease_token = NULL, lease_until = NULL
            WHERE document_id = $1 AND status IN ('queued', 'running', 'failed')
        """, document_id)

    async def withdraw(self, document_id: str) -> bool:
        async with self.vectors.pool.acquire() as conn, conn.transaction():
            updated = await conn.fetchval("""
                UPDATE rag.knowledge_documents SET active_revision = NULL
                WHERE document_id = $1 RETURNING document_id
            """, document_id)
            if updated:
                await self._supersede(conn, document_id)
        return bool(updated)

    async def status(self, document_id: str) -> dict | None:
        rows = await self.vectors.pool.fetch("""
            SELECT d.active_revision, d.latest_revision, r.revision, r.title, r.keywords, r.body, r.metadata,
                   COALESCE(j.status, 'imported') AS status, j.attempts, j.last_error
            FROM rag.knowledge_documents d
            JOIN rag.knowledge_revisions r USING (document_id)
            LEFT JOIN rag.knowledge_publish_jobs j USING (document_id, revision)
            WHERE d.document_id = $1
            ORDER BY r.revision DESC
        """, document_id)
        if not rows:
            return None
        revisions = []
        for row in rows:
            revision = dict(row)
            revision.pop("active_revision")
            revision.pop("latest_revision")
            revision["metadata"] = json.loads(revision["metadata"])
            revisions.append(revision)
        return {"document_id": document_id, "active_revision": rows[0]["active_revision"],
                "latest_revision": rows[0]["latest_revision"], "revisions": revisions}

    async def claim(self):
        return await self.vectors.pool.fetchrow("""
            WITH candidate AS (
                SELECT document_id, revision FROM rag.knowledge_publish_jobs
                WHERE (status = 'queued' AND run_after <= now()
                       OR status = 'running' AND lease_until <= now())
                  AND (not_before IS NULL OR not_before <= $2)
                ORDER BY run_after, document_id, revision
                LIMIT 1 FOR UPDATE SKIP LOCKED
            )
            UPDATE rag.knowledge_publish_jobs j
            SET status = 'running', lease_token = $1, lease_until = now() + interval '90 seconds',
                attempts = attempts + 1
            FROM candidate c, rag.knowledge_revisions r
            WHERE (j.document_id, j.revision) = (c.document_id, c.revision)
              AND (r.document_id, r.revision) = (c.document_id, c.revision)
            RETURNING j.document_id, j.revision, j.lease_token, j.attempts,
                      r.title, r.body, r.content_hash, (r.metadata->>'valid_until')::date AS valid_until
        """, uuid4(), knowledge_today())

    async def finish(self, job, vector: str | None) -> bool:
        document_id, revision, token = job["document_id"], job["revision"], job["lease_token"]
        async with self.vectors.pool.acquire() as conn, conn.transaction():
            latest = await conn.fetchval(
                "SELECT latest_revision FROM rag.knowledge_documents WHERE document_id = $1 FOR UPDATE", document_id,
            )
            if latest != revision:
                return False
            valid = await conn.fetchval("""
                SELECT 1 FROM rag.knowledge_publish_jobs
                WHERE document_id = $1 AND revision = $2 AND lease_token = $3
                  AND lease_until > now() AND status = 'running' FOR UPDATE
            """, document_id, revision, token)
            if not valid:
                return False
            if vector is not None:
                digest = job["content_hash"]
                await conn.execute(
                    UPSERT, self.namespace, document_id, digest,
                    f"{self.namespace}:{document_id}:{digest}", vector,
                )
            else:
                # The reuse check and the pointer update must agree inside this transaction.
                reused = await conn.fetchval("""
                    SELECT 1 FROM rag.knowledge_vectors
                    WHERE namespace = $1 AND document_id = $2 AND content_hash = $3
                """, self.namespace, document_id, job["content_hash"])
                if not reused:
                    raise RuntimeError("Existing embedding no longer matches the revision")
            await conn.execute(
                "UPDATE rag.knowledge_documents SET active_revision = $2 WHERE document_id = $1", document_id, revision,
            )
            await conn.execute("""
                UPDATE rag.knowledge_publish_jobs SET status = 'published', last_error = NULL,
                    lease_until = NULL, lease_token = NULL WHERE document_id = $1 AND revision = $2
            """, document_id, revision)
        self.vectors.ready_namespaces.add(self.namespace)
        return True

    async def fail(self, job, error: Exception, *, retry: bool = True) -> None:
        await self.vectors.pool.execute("""
            UPDATE rag.knowledge_publish_jobs SET status = $4, last_error = $5, lease_token = NULL,
                lease_until = NULL, run_after = now() + ($6::int * interval '1 second')
            WHERE document_id = $1 AND revision = $2 AND lease_token = $3 AND status = 'running'
        """, job["document_id"], job["revision"], job["lease_token"],
            "failed" if not retry or job["attempts"] >= MAX_ATTEMPTS else "queued",
            type(error).__name__, 2 ** min(job["attempts"], 5))

    async def run(self, client) -> None:
        while True:
            self.changed.clear()
            try:
                job = await self.claim()
            except Exception:
                log.exception("Could not claim knowledge publication job")
                await asyncio.sleep(2)
                continue
            if job is None:
                try:
                    await asyncio.wait_for(self.changed.wait(), timeout=1)
                except TimeoutError:
                    pass
                continue
            try:
                if job["valid_until"] and job["valid_until"] <= knowledge_today():
                    await self.fail(job, ValueError("revision expired before publication"), retry=False)
                    continue
                if job["attempts"] > MAX_ATTEMPTS:
                    await self.fail(job, TimeoutError())
                    continue
                has_vector = await self.vectors.pool.fetchval("""
                    SELECT 1 FROM rag.knowledge_vectors
                    WHERE namespace = $1 AND document_id = $2 AND content_hash = $3
                """, self.namespace, job["document_id"], job["content_hash"])
                vector = None
                if not has_vector:
                    content = document_text(job["title"], job["body"])
                    vector = vector_argument(await self.retriever.embed(client, content))
                await self.finish(job, vector)
            except Exception as exc:
                log.warning("Knowledge publication attempt failed: %s", type(exc).__name__)
                try:
                    await self.fail(job, exc)
                except Exception:
                    log.exception("Could not record knowledge publication failure")
