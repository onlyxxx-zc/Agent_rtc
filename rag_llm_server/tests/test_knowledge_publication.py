"""Integration test. RAG_TEST_POSTGRES_DSN must point at an empty test database."""

from array import array
import asyncio
import os

import httpx
import pytest

from chat.app import create_chat_app
from config import settings
from database import LocalKnowledge
from services.hybrid_retrieval import ArkHybridRetrieval, document_text, fingerprint
from services.knowledge_publication import KnowledgePublication, MAX_ATTEMPTS
from services.pgvector_store import PgvectorStore, vector_argument
from services.rag_service import rag_service


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_newest_revision_wins_and_retrieval_uses_published_text(tmp_path, monkeypatch, anyio_backend):
    dsn = os.getenv("RAG_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("requires an isolated PostgreSQL test database with pgvector available")
    seed = LocalKnowledge(tmp_path / "knowledge.sqlite3", corpus_path=None, seed_extended_catalog=False)
    store = PgvectorStore(dsn)
    hybrid = ArkHybridRetrieval("test", "https://example.invalid", "test", score_floor=0.4, store=store)
    catalog = KnowledgePublication(hybrid, "test")
    vector = array("f", [1] + [0] * 2047)
    vector_text = vector_argument(vector)
    await store.start()
    try:
        await store.upsert("test", {
            doc_id: (fingerprint(document_text(title, body)), vector)
            for doc_id, title, _, body in seed.documents()
        })
        await catalog.start(lambda: seed)
        await catalog.start(lambda: pytest.fail("Imported knowledge must not get reseeded"))
        assert await catalog.claim() is None

        monkeypatch.setattr(settings, "AGENT_ACCESS_KEY", "test-only")
        monkeypatch.setenv("CHAT_KNOWLEDGE_SOURCE", "postgres")
        monkeypatch.setattr(rag_service, "publication", catalog)
        async def embed(*_args):
            return vector
        monkeypatch.setattr(hybrid, "embed", embed)
        async with httpx.AsyncClient() as engine:
            monkeypatch.setattr(rag_service, "_get_http_client", lambda: engine)
            app = create_chat_app(demo=True)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                route = "/api/agent/knowledge/mall-order-logistics"
                assert (await client.get(route)).status_code == 401
                login = await client.post("/api/agent/auth/login", json={"access_key": settings.AGENT_ACCESS_KEY})
                headers = {"Authorization": f"Bearer {login.json()['agent_token']}"}
                metadata = {"kind": "政策规则", "topics": ["shipping"], "source": "集成测试", "title": "发货规则"}

                async def submit(hours, expected=None):
                    payload = {**metadata, "body": f"现货订单通常 {hours} 小时内发出。", "expected_revision": expected}
                    return await client.post(route + "/publish", headers=headers, json=payload)

                assert (await submit(12, 1)).json()["revision"] == 2
                slow = await catalog.claim()
                assert slow["revision"] == 2
                assert "24 至 48" in await rag_service.voice_policy_answer("发货要多久")
                assert (await submit(6, 2)).json()["revision"] == 3
                assert (await submit(99, 2)).status_code == 409
                fast = await catalog.claim()
                assert fast["revision"] == 3
                assert await catalog.finish(fast, vector_text)
                assert not await catalog.finish(slow, vector_text)
                state = (await client.get(route, headers=headers)).json()
                assert state["active_revision"] == 3
                assert [row["status"] for row in state["revisions"][:2]] == ["published", "superseded"]
                response = await rag_service.retrieve_published("发货要多久")
                assert "6 小时" in response.render()
                assert "24 至 48" not in response.render()
                assert "6 小时" in await rag_service.voice_policy_answer("发货要多久")

                # A permanently failed job preserves the current live revision.
                assert (await submit(3, 3)).status_code == 202
                failed = dict(await catalog.claim())
                await catalog.fail({**failed, "attempts": MAX_ATTEMPTS}, TimeoutError())
                state = (await client.get(route, headers=headers)).json()
                assert state["active_revision"] == 3 and state["revisions"][0]["status"] == "failed"

                # Editing only metadata reuses the existing vector through the actual worker.
                assert (await submit(6, 4)).status_code == 202
                async def never_embed(*_args):
                    raise AssertionError("Unchanged document should reuse its vector")
                monkeypatch.setattr(hybrid, "embed", never_embed)
                worker = asyncio.create_task(catalog.run(engine))
                try:
                    async with asyncio.timeout(5):
                        while (await catalog.status("mall-order-logistics"))["active_revision"] != 5:
                            await asyncio.sleep(0.01)
                finally:
                    worker.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await worker

                assert (await submit(1, 5)).status_code == 202
                revoked = await catalog.claim()
                assert (await client.post(route + "/withdraw", headers=headers)).status_code == 204
                assert not await catalog.finish(revoked, vector_text)
                assert await rag_service.voice_policy_answer("发货要多久") is None
                eligible, *_ = await catalog.candidates("发货要多久")
                assert "mall-order-logistics" not in eligible
    finally:
        await store.close()
