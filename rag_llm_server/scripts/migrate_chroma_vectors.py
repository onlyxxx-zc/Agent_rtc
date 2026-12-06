"""Copy matching Chroma vectors without calling the embedding API."""

import asyncio
from array import array
import os
from pathlib import Path
from tempfile import gettempdir

import chromadb

from config import settings
from database import DEFAULT_KNOWLEDGE_DB, LocalKnowledge
from services.hybrid_retrieval import document_text, fingerprint, vector_namespace
from services.pgvector_store import DIMENSIONS, PgvectorStore


def read_source(knowledge: LocalKnowledge, namespace: str):
    override = os.getenv("CHAT_CHROMA_DATA_PATH", "").strip()
    path = Path(override) if override else knowledge.path.resolve().with_suffix(".chroma")
    if not override and os.name == "nt" and not str(path).isascii():
        root = Path(os.getenv("LOCALAPPDATA") or gettempdir())
        path = root / "BaolongRag" / "chroma" / fingerprint(str(knowledge.path.resolve()))[:20]
    if not (path / "chroma.sqlite3").is_file():
        raise FileNotFoundError(f"Chroma database missing at {path}")
    client = chromadb.PersistentClient(path=str(path))
    collection = client.get_collection(
        f"mall-knowledge-{namespace[:20]}", embedding_function=None,
    )
    return collection.get(include=["metadatas", "embeddings"])


async def main():
    model = os.environ["CHAT_HYBRID_EMBEDDING_MODEL"].strip()
    if not model:
        raise ValueError("Set CHAT_HYBRID_EMBEDDING_MODEL before migrating")
    path = Path(os.getenv("CHAT_KNOWLEDGE_DB", str(DEFAULT_KNOWLEDGE_DB)))
    knowledge = await asyncio.to_thread(LocalKnowledge, path)
    namespace = vector_namespace(path, model)
    source = await asyncio.to_thread(read_source, knowledge, namespace)
    hashes = {
        doc_id: fingerprint(document_text(title, body))
        for doc_id, title, _, body in knowledge.documents()
    }
    vectors = {}
    for doc_id, metadata, vector in zip(source["ids"], source["metadatas"], source["embeddings"]):
        digest = metadata.get("content_hash") if metadata else None
        if digest and hashes.get(doc_id) == digest and len(vector) == DIMENSIONS:
            vectors[doc_id] = (digest, array("f", vector))
    if not vectors:
        raise ValueError("Chroma and the local knowledge base have no matching vectors")
    store = PgvectorStore(os.getenv("CHAT_VECTOR_POSTGRES_DSN") or settings.build_postgres_dsn())
    try:
        await store.start()
        await store.upsert(namespace, vectors)
        installed = await store.hashes(namespace)
    finally:
        await store.close()
    if any(installed.get(doc_id) != digest for doc_id, (digest, _) in vectors.items()):
        raise RuntimeError("A migrated vector could not be verified")
    print(f"Migrated {len(vectors)} of {len(hashes)} documents to PostgreSQL")


if __name__ == "__main__":
    asyncio.run(main())
