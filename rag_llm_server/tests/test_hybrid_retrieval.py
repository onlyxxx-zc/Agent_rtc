import asyncio
import json

import httpx
import pytest

from database import LocalKnowledge
from services.hybrid_retrieval import ArkHybridRetrieval


class FakeVectorStore:
    def __init__(self):
        self.vectors = {}
        self.ready_namespaces = set()

    async def start(self):
        pass

    async def hashes(self, namespace):
        return {doc_id: digest for doc_id, (digest, _) in self.vectors.items()}

    async def upsert(self, namespace, vectors):
        self.vectors.update(vectors)
        self.ready_namespaces.add(namespace)

    async def delete(self, namespace, ids):
        for doc_id in ids:
            self.vectors.pop(doc_id, None)

    async def query(self, vector, keys, limit):
        eligible = {key.rsplit(":", 2)[1] for key in keys}
        hits = [
            (doc_id, sum(a * b for a, b in zip(vector, stored)))
            for doc_id, (_, stored) in self.vectors.items()
            if doc_id in eligible
        ]
        return sorted(hits, key=lambda hit: hit[1], reverse=True)[:limit]


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_vector_only_candidate_and_keyword_timeout_fallback(tmp_path, anyio_backend):
    knowledge = LocalKnowledge(tmp_path / "knowledge.sqlite3", corpus_path=None, seed_extended_catalog=False)
    calls = []

    async def ark(request):
        payload = json.loads(request.content)
        text = payload["input"][0]["text"]
        calls.append(text)
        if text == "发货要多久？":
            await asyncio.sleep(0.05)
        vector = [1, 0] if ("电器不工作" in text or "全国联保与破损错发" in text) else [0, 1]
        return httpx.Response(200, json={"data": {"embedding": vector}})

    store = FakeVectorStore()
    model = ArkHybridRetrieval(
        "test-model", "https://ark.example", "test-key", score_floor=0.4, store=store,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(ark)) as client:
        assert await model.build(knowledge, client) == 21
        initial_calls = len(calls)
        assert await model.build(knowledge, client) == 21
        assert len(calls) == initial_calls
        dense = await model.search(knowledge, "用了几个月电器不工作了，还管吗？", client, budget=0.1)
        assert dense.lexical == ()
        assert dense.mode == "hybrid"
        assert [hit.document_id for hit in dense.evidence] == ["mall-aftersale-warranty"]
        fallback = await model.search(knowledge, "发货要多久？", client, budget=0.01)
        assert fallback.mode == "keyword_fallback"
        assert fallback.evidence[0].document_id == "mall-order-logistics"
