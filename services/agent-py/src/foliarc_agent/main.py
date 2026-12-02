import hmac
import platform
import re
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError

from foliarc_agent.agent.guardrails import GuardrailEngine
from foliarc_agent.agent.sandbox import create_sandbox_provider
from foliarc_agent.config import get_settings
from foliarc_agent.evals import NovelEvalHarness
from foliarc_agent.rag.distiller import ChapterDistiller
from foliarc_agent.rag.embeddings import EmbeddingProvider, RerankProvider
from foliarc_agent.rag.memory_extractor import StructuredMemoryExtractor
from foliarc_agent.rag.retriever import HybridRagRetriever
from foliarc_agent.rag.ripple_engine import RippleEngine
from foliarc_agent.rag.summarizer import HierarchicalSummarizer
from foliarc_agent.rag.vector_store import MilvusSummaryVectorStore, MilvusVectorStore
from foliarc_agent.rag.worker import RagIngestionWorker
from foliarc_agent.streaming.protocol import (
    RunControlRequest,
    RunResumeRequest,
    RunStartRequest,
)
from foliarc_agent.streaming.runner import RunManager

APP_VERSION = "0.6.0"
_SAFE_TRACE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_TRACEPARENT_RE = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}$", re.IGNORECASE)


def extract_or_generate_trace_id(request: Request) -> str:
    raw = (request.headers.get("X-Trace-Id") or "").strip()
    if raw and _SAFE_TRACE_RE.match(raw):
        return raw
    tp = (request.headers.get("traceparent") or "").strip()
    if tp:
        m = _TRACEPARENT_RE.match(tp)
        if m and m.group(1) != "0" * 32:
            return m.group(1).lower()
    return uuid4().hex


class InternalRagSearchRequest(BaseModel):
    owner_id: str = Field(..., min_length=1)
    book_id: str = Field(..., min_length=1)
    query: str = Field(..., min_length=1, max_length=1000)
    top_k: int = Field(default=5, ge=1, le=20)
    max_chapter_no: int | None = Field(default=None, ge=0)
    max_narrative_order: int | None = Field(default=None, ge=0)
    precision_mode: str = "AUTO"
    doc_type: str | None = None
    rewrite_query: bool = False
    chapter_context: str = ""
    user_doc_ids: list[str] | None = None
    assigned_doc_ids: list[str] | None = None
    global_doc_ids: list[str] | None = None


class InternalSandboxExecRequest(BaseModel):
    run_id: str = "manual-check"
    code: str = Field(..., min_length=1, max_length=10000)
    timeout_seconds: float = Field(default=6.0, ge=1.0, le=20.0)


_DEFAULT_DEV_INTERNAL_TOKEN = "foliarc-internal-dev-token-change-me"


def validate_runtime_security(settings: Any) -> None:
    """Reject placeholder internal service tokens outside local development/test environments."""
    env_name = str(getattr(settings, "app_env", "dev")).strip().lower()
    if env_name in {"dev", "development", "local", "test"}:
        return
    token = str(getattr(settings, "internal_service_token", "")).strip()
    if not token or token == _DEFAULT_DEV_INTERNAL_TOKEN or len(token) < 16:
        raise RuntimeError(
            "Refusing to start agent-py in non-dev environment with placeholder or weak INTERNAL_SERVICE_TOKEN."
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    validate_runtime_security(settings)
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    embedder = EmbeddingProvider(settings)
    reranker = RerankProvider(settings)
    vector_store = MilvusVectorStore(settings)
    summary_store = MilvusSummaryVectorStore(settings)
    rag_retriever = HybridRagRetriever(
        settings=settings,
        vector_store=vector_store,
        embedder=embedder,
        reranker=reranker,
        summary_store=summary_store,
    )
    memory_extractor = StructuredMemoryExtractor(settings)
    summarizer = HierarchicalSummarizer(settings)
    distiller = ChapterDistiller(settings)
    ripple_engine = RippleEngine(settings)
    rag_worker = RagIngestionWorker(
        settings=settings,
        vector_store=vector_store,
        embedder=embedder,
        memory_extractor=memory_extractor,
        summarizer=summarizer,
        distiller=distiller,
        summary_store=summary_store,
        ripple_engine=ripple_engine,
    )
    guardrails = GuardrailEngine(settings)
    sandbox = create_sandbox_provider(settings)

    app.state.redis = redis
    app.state.embedder = embedder
    app.state.reranker = reranker
    app.state.vector_store = vector_store
    app.state.rag_retriever = rag_retriever
    app.state.rag_worker = rag_worker
    app.state.guardrails = guardrails
    app.state.sandbox = sandbox
    app.state.run_manager = RunManager(
        settings=settings,
        redis=redis,
        rag_retriever=rag_retriever,
        embedder=embedder,
        sandbox_provider=sandbox,
        guardrails=guardrails,
    )
    rag_worker.start()
    await sandbox.start()
    try:
        yield
    finally:
        await sandbox.shutdown()
        await rag_worker.stop()
        await app.state.run_manager.shutdown()
        await redis.aclose()


app = FastAPI(
    title="FoliarcStudio Agent Engine",
    version=APP_VERSION,
    description="Python Agent Loop, Tool/Skill/MCP, Multi-Agent, Milvus Hybrid RAG, Guardrails & Hardened Docker Sandbox",
    lifespan=lifespan,
)


@app.middleware("http")
async def trace_id_middleware(request: Request, call_next):
    trace_id = extract_or_generate_trace_id(request)
    request.state.trace_id = trace_id
    response = await call_next(request)
    response.headers["X-Trace-Id"] = trace_id
    return response


def verify_internal_token(x_internal_token: str | None = Header(default=None)) -> None:
    expected = get_settings().internal_service_token
    if not x_internal_token or not hmac.compare_digest(x_internal_token, expected):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid internal service token",
        )


@app.get("/health")
async def health() -> dict[str, Any]:
    settings = get_settings()
    return {
        "status": "ok",
        "service": "agent-py",
        "version": APP_VERSION,
        "env": settings.app_env,
        "python": platform.python_version(),
        "llm_configured": settings.llm_configured,
        "embedding_mode": app.state.embedder.mode if hasattr(app.state, "embedder") else "local_fallback",
        "embedding_model": settings.llm_model_embed,
        "rerank_mode": app.state.reranker.mode if hasattr(app.state, "reranker") else "local_fallback",
        "sandbox_provider": app.state.sandbox.provider_name if hasattr(app.state, "sandbox") else "stub",
    }


@app.get("/health/ready")
async def readiness(response: Response) -> dict[str, Any]:
    redis_status = "down"
    try:
        if await app.state.redis.ping():
            redis_status = "up"
    except (RedisError, OSError):
        redis_status = "down"

    milvus_up = await app.state.vector_store.health_check() if hasattr(app.state, "vector_store") else False
    mq_connected = bool(app.state.rag_worker.connected) if hasattr(app.state, "rag_worker") else False
    sandbox_up = await app.state.sandbox.health_check() if hasattr(app.state, "sandbox") else False

    ready = redis_status == "up"
    if not ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return {
        "status": "ready" if ready else "degraded",
        "service": "agent-py",
        "dependencies": {
            "redis": redis_status,
            "milvus": "up" if milvus_up else "offline",
            "rabbitmq_worker": "connected" if mq_connected else "offline",
            "docker_sandbox": "up" if sandbox_up else "stub",
        },
    }


@app.get("/api/v1/meta")
async def meta() -> dict[str, Any]:
    settings = get_settings()
    return {
        "service": "agent-py",
        "version": APP_VERSION,
        "llm_base_url": settings.llm_base_url,
        "llm_configured": settings.llm_configured,
        "rag": {
            "milvus_collection": settings.milvus_collection,
            "milvus_summary_collection": settings.milvus_summary_collection,
            "embedding_mode": app.state.embedder.mode,
            "embedding_model": settings.llm_model_embed,
            "embedding_send_dimensions": settings.embedding_send_dimensions,
            "rerank_mode": app.state.reranker.mode,
            "embedding_dim": settings.embedding_dim,
            "rabbitmq_worker_connected": app.state.rag_worker.connected,
        },
        "multi_agent": {
            "nodes": ["ROUTER", "DIRECTOR", "LOREKEEPER", "WRITER", "CRITIC"],
            "hitl_interrupt": "OUTLINE_APPROVAL",
            "max_revisions": 2,
        },
        "sandbox": app.state.sandbox.stats(),
        "guardrails_enabled": settings.guardrails_enabled,
        "skills": app.state.run_manager.skill_registry.list_catalog(),
        "model_aliases": {
            "writer-main": settings.llm_model_writer_main,
            "critic-reasoner": settings.llm_model_critic_reasoner,
            "fast-router": settings.llm_model_fast_router,
            "embed": settings.llm_model_embed,
            "rerank": settings.llm_model_rerank,
        },
    }


@app.post(
    "/internal/v1/sandbox/exec",
    dependencies=[Depends(verify_internal_token)],
)
async def internal_sandbox_exec(req: InternalSandboxExecRequest) -> dict[str, Any]:
    res = await app.state.sandbox.exec_python(
        run_id=req.run_id,
        code=req.code,
        timeout_seconds=req.timeout_seconds,
    )
    return {
        "success": res.success,
        "exit_code": res.exit_code,
        "stdout": res.stdout,
        "stderr": res.stderr,
        "duration_ms": res.duration_ms,
        "provider": res.provider,
        "container_id": res.container_id,
        "from_warm_pool": res.from_warm_pool,
        "timed_out": res.timed_out,
    }


@app.post(
    "/internal/v1/rag/search",
    dependencies=[Depends(verify_internal_token)],
)
async def internal_rag_search(req: InternalRagSearchRequest) -> dict[str, Any]:
    return await app.state.rag_retriever.search(
        owner_id=req.owner_id,
        book_id=req.book_id,
        query=req.query,
        top_k=req.top_k,
        max_chapter_no=req.max_chapter_no,
        max_narrative_order=req.max_narrative_order,
        precision_mode=req.precision_mode,
        doc_type=req.doc_type,
        rewrite_query=req.rewrite_query,
        chapter_context=req.chapter_context,
        user_doc_ids=req.user_doc_ids,
        assigned_doc_ids=req.assigned_doc_ids,
        global_doc_ids=req.global_doc_ids,
    )


@app.post(
    "/internal/v1/evals/run",
    dependencies=[Depends(verify_internal_token)],
)
async def internal_run_evals() -> dict[str, Any]:
    harness = NovelEvalHarness(get_settings())
    report = await harness.run_all()
    return report.to_dict()


@app.post(
    "/internal/v1/runs/start",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(verify_internal_token)],
)
async def start_run(request: Request, req: RunStartRequest) -> dict[str, Any]:
    if not (req.trace_id or "").strip():
        req = req.model_copy(update={"trace_id": getattr(request.state, "trace_id", "")})
    await app.state.run_manager.start_run(req)
    return {"accepted": True, "run_id": req.run_id, "trace_id": req.trace_id}


@app.post(
    "/internal/v1/runs/{run_id}/resume",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(verify_internal_token)],
)
async def resume_run(request: Request, run_id: str, req: RunResumeRequest) -> dict[str, Any]:
    if req.run_id != run_id:
        raise HTTPException(status_code=400, detail="run_id mismatch")
    if not (req.trace_id or "").strip():
        req = req.model_copy(update={"trace_id": getattr(request.state, "trace_id", "")})
    await app.state.run_manager.resume_run(req)
    return {"accepted": True, "run_id": run_id, "trace_id": req.trace_id}


@app.post(
    "/internal/v1/runs/{run_id}/control",
    dependencies=[Depends(verify_internal_token)],
)
async def control_run(run_id: str, req: RunControlRequest) -> dict[str, Any]:
    signaled = await app.state.run_manager.send_control(run_id, req.signal)
    return {"run_id": run_id, "signal": req.signal, "active_signaled": signaled}
