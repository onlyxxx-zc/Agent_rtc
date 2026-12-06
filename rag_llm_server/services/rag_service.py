import asyncio
from contextlib import suppress
from functools import lru_cache
import logging
import os
from pathlib import Path
import re
import sqlite3
import asyncpg
import httpx
from config import settings
from services.utils import Signer
from services.hybrid_retrieval import ArkHybridRetrieval, SearchResult, vector_namespace
from services.knowledge_publication import KnowledgePublication
from services.pgvector_store import PgvectorStore
from database import DEFAULT_KNOWLEDGE_DB, LocalKnowledge
import json

log = logging.getLogger(__name__)

_VOICE_POLICIES = (
    (re.compile(r"(?:现货|一般|正常|通常)?(?:发货要多久|发货多久|多久发货|什么时候发货)"),
     {"mall-order-logistics"}, "现货订单"),
    (re.compile(r"(?:退货|寄回)(?:的)?(?:运费|邮费|快递费)(?:由)?谁(?:出|付|承担)"),
     {"mall-return-postage-v1", "mall-return-postage-v2"}, ""),
    (re.compile(r"(?:公司|企业)抬头(?:的)?(?:电子)?(?:发票怎么开|怎么开票|能开吗|可以开吗)"),
     {"mall-payment-invoice"}, "订单签收后"),
)


@lru_cache(maxsize=4)
def local_knowledge(path: Path) -> LocalKnowledge:
    return LocalKnowledge(path)


class RagService:
    def __init__(self):
        # 1. 加载基础鉴权配置
        self.ak = settings.VOLC_AK
        self.sk = settings.VOLC_SK

        # 2. 知识库配置（统一从 config.settings / .env 读取）
        self.collection_name = settings.KB_COLLECTION_NAME
        self.project_name = settings.KB_PROJECT_NAME
        self.account_id = settings.VOLC_ACCOUNT_ID

        # 知识库服务连接配置
        self.host = settings.KB_HOST
        self.region = settings.KB_REGION
        self.service = settings.KB_SERVICE
        self._http_client: httpx.AsyncClient | None = None
        self._http_loop_id: int | None = None
        model = os.getenv("CHAT_HYBRID_EMBEDDING_MODEL", "").strip()
        self.publication: KnowledgePublication | None = None
        self._publish_task: asyncio.Task | None = None
        self._hybrid = (
            ArkHybridRetrieval(
                model, settings.ARK_BASE_URL, settings.ARK_API_KEY,
                score_floor=float(os.getenv("CHAT_HYBRID_MIN_SIMILARITY", "0.40")),
                store=PgvectorStore(os.getenv("CHAT_VECTOR_POSTGRES_DSN") or settings.build_postgres_dsn()),
            )
            if model and settings.ARK_API_KEY else None
        )
        self._index_task: asyncio.Task | None = None

    def _get_http_client(self) -> httpx.AsyncClient:
        loop_id = id(asyncio.get_running_loop())
        if self._http_client is not None and (
            self._http_client.is_closed or self._http_loop_id != loop_id
        ):
            self._http_client = None
            self._http_loop_id = None
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=10.0)
            self._http_loop_id = loop_id
        return self._http_client

    async def close(self):
        if self._publish_task is not None:
            self._publish_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._publish_task
            self._publish_task = None
            self.publication = None
        if self._index_task is not None:
            self._index_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._index_task
            self._index_task = None
        if self._hybrid is not None:
            await self._hybrid.store.close()
        if self._http_client is not None:
            client = self._http_client
            loop_id = self._http_loop_id
            self._http_client = None
            self._http_loop_id = None
            if not client.is_closed and loop_id == id(asyncio.get_running_loop()):
                await client.aclose()

    async def warm_up(self):
        source = os.getenv("CHAT_KNOWLEDGE_SOURCE", "volcengine")
        if source in {"local", "postgres"}:
            path = Path(os.getenv("CHAT_KNOWLEDGE_DB", str(DEFAULT_KNOWLEDGE_DB)))
            if source == "postgres":
                if self._hybrid is None:
                    raise RuntimeError("PostgreSQL knowledge requires CHAT_HYBRID_EMBEDDING_MODEL and an Ark API key")
                publication = KnowledgePublication(self._hybrid, vector_namespace(path, self._hybrid.model))
                await publication.start(lambda: local_knowledge(path))
                self.publication = publication
                self._publish_task = asyncio.create_task(publication.run(self._get_http_client()))
            else:
                knowledge = await asyncio.to_thread(local_knowledge, path)
                if self._hybrid is not None:
                    self._index_task = asyncio.create_task(self._build_local_index(knowledge))

    async def _build_local_index(self, knowledge: LocalKnowledge):
        try:
            count = await self._hybrid.build(knowledge, self._get_http_client())
            log.info("pgvector HNSW indexed documents=%s", count)
        except (OSError, TimeoutError, sqlite3.Error, asyncpg.PostgresError, asyncpg.InterfaceError, ValueError) as exc:
            log.warning("pgvector HNSW index unavailable: %s", type(exc).__name__)

    async def retrieve_local(self, path: Path, query: str, *, channel: str = "text") -> SearchResult:
        knowledge = await asyncio.to_thread(local_knowledge, path)
        if self._hybrid is None:
            evidence = await asyncio.to_thread(knowledge.search_evidence, query)
            return SearchResult(evidence)
        return await self._hybrid.search(
            knowledge, query, self._get_http_client(), budget=self._semantic_budget(channel),
        )

    @staticmethod
    def _semantic_budget(channel: str) -> float:
        return float(os.getenv(
            "CHAT_HYBRID_VOICE_TIMEOUT_SECONDS" if channel == "voice" else "CHAT_HYBRID_TEXT_TIMEOUT_SECONDS",
            "0.22" if channel == "voice" else "1.2",
        ))

    async def retrieve_published(self, query: str, *, channel: str = "text") -> SearchResult:
        publication = self.publication
        if publication is None:
            raise RuntimeError("PostgreSQL knowledge catalog is not initialized")
        candidates = await publication.candidates(query)
        return await publication.retriever.search_candidates(
            publication.namespace, candidates, self._get_http_client(),
            budget=self._semantic_budget(channel),
        )

    async def voice_policy_answer(self, question: str) -> str | None:
        source = os.getenv("CHAT_KNOWLEDGE_SOURCE", "volcengine")
        if source not in {"local", "postgres"}:
            return None
        query = question.strip().rstrip("？?。！!").strip()
        query = re.sub(r"^请问[，, ]*", "", query)
        rule = next((item for item in _VOICE_POLICIES if item[0].fullmatch(query)), None)
        if rule is None:
            return None
        _, document_ids, lead = rule
        try:
            if source == "postgres":
                if self.publication is None:
                    return None
                async with asyncio.timeout(0.12):
                    eligible, ranked, _, _ = await self.publication.candidates(query)
                evidence = [eligible[document_id] for document_id in ranked]
            else:
                path = Path(os.getenv("CHAT_KNOWLEDGE_DB", str(DEFAULT_KNOWLEDGE_DB)))
                evidence = await asyncio.to_thread(lambda: local_knowledge(path).search_evidence(query))
        except (OSError, TimeoutError, sqlite3.Error, asyncpg.PostgresError, asyncpg.InterfaceError):
            return None
        for item in evidence:
            if item.document_id in document_ids:
                if not lead:
                    return item.content
                for clause in item.content.split("；"):
                    position = clause.find(lead)
                    if position >= 0:
                        return clause[position:].rstrip("。") + "。"
        return None

    async def retrieve(self, query: str, *, strict: bool = False, channel: str = "text") -> str:
        """
        根据用户问题检索知识库
        :param query: 用户查询语句
        :return: 整合后的上下文文本
        """
        source = os.getenv("CHAT_KNOWLEDGE_SOURCE", "volcengine")
        if source == "postgres":
            try:
                result = await self.retrieve_published(query, channel=channel)
                return result.render()
            except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
                if strict:
                    raise
                return ""
        if source == "shop":
            from shop_client import shop_context

            shared = await shop_context(query)
            if shared is None:
                if strict:
                    raise RuntimeError("共享知识库没有配置")
                return ""
            return shared
        if source == "local":
            path = Path(os.getenv("CHAT_KNOWLEDGE_DB", str(DEFAULT_KNOWLEDGE_DB)))
            try:
                result = await self.retrieve_local(path, query, channel=channel)
                local = result.render()
                log.info(
                    "Local knowledge mode=%s lexical=%d semantic=%d evidence=%d", result.mode,
                    len(result.lexical), len(result.semantic), len(result.evidence),
                )
            except (OSError, sqlite3.Error):
                if strict:
                    raise
                return ""
            if os.getenv("SHOP_READ_MODE") == "dual" and os.getenv("SHOP_PLATFORM_URL"):
                from shop_client import shop_context

                shared = await shop_context(query)
                if shared is not None and shared != local:
                    print("共享知识和本地知识不一致，这一轮仍用本地结果")
            return local
        if source != "volcengine":
            if strict:
                raise ValueError("Unsupported knowledge source")
            return ""
        # 基础校验
        if not self.ak or not self.sk or not self.account_id:
            if strict:
                raise RuntimeError('Knowledge base is not configured')
            print(f"⚠️ [RagService] 配置缺失: 请检查 VOLC_AK, VOLC_SK, VOLC_ACCOUNT_ID(当前: {self.account_id})")
            return ""

        path = "/api/knowledge/collection/search_knowledge"
        
        # 3. 构造请求体 (参考官方示例)
        body = {
            "project": self.project_name,
            "name": self.collection_name,
            "query": query,
            "limit": 3, # 获取相关度最高的前3条
            "pre_processing": {
                "need_instruction": True,
                "return_token_usage": True,
                "messages": [{"role": "user", "content": query}]
            },
            "post_processing": {
                "get_attachment_link": True
            }
        }

        # 4. 构造 Header
        # 注意：V-Account-Id 是知识库接口必须的
        headers = {
            "Host": self.host,
            "Content-Type": "application/json",
            "V-Account-Id": self.account_id 
        }

        # 构造待签名的请求数据
        request_data = {
            "method": "POST",
            "path": path,
            "headers": headers,
            "body": body,
            "params": {}
        }



        try:
            # 5. 计算签名 (复用 utils.py 中的 Signer)
            # 知识库使用的是 air / cn-north-1
            signer = Signer(request_data, service=self.service, region=self.region)
            signer.add_authorization({
                "accessKeyId": self.ak,
                "secretKey": self.sk
            })
            
            # 6. 发送异步请求（复用长连接客户端，减少重复 TLS 握手）
            scheme = "https" if strict else "http"
            url = f"{scheme}://{self.host}{path}"

            client = self._get_http_client()
            # request_data['headers'] 已经被 signer 修改，包含了 Authorization 字段
            resp = await client.post(
                url,
                headers=request_data["headers"],
                **({"content": json.dumps(body).encode("utf-8")} if strict else {"json": body}),
                timeout=10.0,
            )

            # 6. 解析响应内容
            if resp.status_code != 200:
                if strict:
                    resp.raise_for_status()
                    raise RuntimeError('Unexpected knowledge response')
                print(f"❌ [RagService] 请求失败: {resp.status_code}, {resp.text}")
                return ""

            data = resp.json()
            if strict and (data.get('code', 0) != 0 or not isinstance(data.get('data'), dict)):
                raise RuntimeError('Knowledge base rejected the request')
            
            # --- 核心提取逻辑 ---
            # 1. 按照层级定位到 result_list
            # 使用 .get() 级联获取，防止中间某个 Key 缺失导致报错
            result_list = data.get("data", {}).get("result_list", [])
            
            # 2. 提取所有 item 中的 content
            # 兼容多条数据：遍历列表，只取 content 字段不为空的部分
            contents = [item.get("content", "") for item in result_list if item.get("content")]
            
            
            if not contents:
                print(f"⚠️ [RagService] 未检索到匹配的知识内容")
                return ""

            # 3. 将多条 content 拼接成一个完整的字符串返回
            # 使用双换行符分隔不同的知识块，方便 LLM 区分
            context_text = "\n\n".join(contents)
            
            print(f"✅ [RagService] 成功提取 {len(contents)} 条知识内容")
            if not strict:
                print(f"【传给LLM的,上下文内容】:\n{context_text}")
            return context_text


        except Exception as e:
            if strict:
                raise
            print(f"❌ [RagService] 异常: {e}")
            return ""

# 实例化单例
rag_service = RagService()
