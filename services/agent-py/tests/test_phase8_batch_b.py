from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from foliarc_agent.agent.multi_agent import (
    EditorialBlackboard,
    EditorialTeamOrchestrator,
    InMemoryCheckpointStore,
)
from foliarc_agent.agent.router import FallbackStreamClient, IntentAndModelRouter
from foliarc_agent.agent.skills import SkillRegistry
from foliarc_agent.config import Settings
from foliarc_agent.rag.embeddings import EmbeddingProvider
from foliarc_agent.streaming.llm_client import LlmStreamChunk, LlmUpstreamError


class _ScriptedStreamClient:
    def __init__(self, script: list[list[LlmStreamChunk | Exception]]) -> None:
        self._script = list(script)
        self.calls: list[dict[str, Any]] = []

    async def stream_chat(
        self,
        *,
        model_alias: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.8,
        max_tokens: int = 2048,
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[LlmStreamChunk]:
        self.calls.append(
            {
                "model_alias": model_alias,
                "messages": messages,
                "tools": tools,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "response_format": response_format,
            }
        )
        items = self._script.pop(0)
        for item in items:
            if isinstance(item, Exception):
                raise item
            yield item


@pytest.mark.asyncio
async def test_director_emits_outline_delta_separate_from_thought_delta() -> None:
    settings = Settings(llm_api_key="", embedding_api_key="")
    scripted = _ScriptedStreamClient(
        [
            [
                LlmStreamChunk(reasoning_delta="Let me plan the scene pacing in English first."),
                LlmStreamChunk(content_delta="1. 第一节拍：雨夜公交站停靠，车窗起雾。\n"),
                LlmStreamChunk(
                    content_delta="2. 第二节拍：林默对照报站口型，确认异常。",
                    finish_reason="stop",
                    input_tokens=120,
                    output_tokens=60,
                ),
            ]
        ]
    )
    orchestrator = EditorialTeamOrchestrator(
        settings=settings,
        llm_client=FallbackStreamClient(scripted),  # type: ignore[arg-type]
        router=IntentAndModelRouter(settings=settings),
        checkpoint_store=InMemoryCheckpointStore(),
        skill_registry=SkillRegistry(),
        enable_mcp=False,
    )
    board = EditorialBlackboard(
        run_id="run-outline-split",
        book_id="book-1",
        owner_id="owner-1",
        chapter_no=4,
        chapter_title="第4章 槐荫里",
        instruction="续写雨夜停站对峙",
        require_outline_approval=True,
        current_node="DIRECTOR",
        model_plan={"director": "writer-main", "writer": "writer-main", "critic": "critic-reasoner"},
    )
    events: list[tuple[str, str, dict[str, Any]]] = []

    async def emit(ev_type: str, payload: dict[str, Any], agent: str = "director") -> str:
        events.append((ev_type, agent, payload))
        return f"ev-{len(events)}"

    async def check_control() -> None:
        return None

    result = await orchestrator.run(
        initial_state=board,
        emit=emit,
        control_event=asyncio.Event(),
        check_control=check_control,
    )

    assert result.status == "INTERRUPTED"
    assert result.interrupt_payload is not None
    thought_chunks = [p["content"] for t, a, p in events if t == "thought_delta" and a == "director"]
    outline_chunks = [p["content"] for t, a, p in events if t == "outline_delta" and a == "director"]
    assert thought_chunks == ["Let me plan the scene pacing in English first."]
    assert "".join(outline_chunks) == (
        "1. 第一节拍：雨夜公交站停靠，车窗起雾。\n"
        "2. 第二节拍：林默对照报站口型，确认异常。"
    )
    outline_text = str(result.interrupt_payload.get("outline_text", ""))
    assert "English" not in outline_text
    assert "第一节拍" in outline_text


@pytest.mark.asyncio
async def test_fallback_stream_client_fails_over_after_reasoning_only_chunks() -> None:
    scripted = _ScriptedStreamClient(
        [
            [
                LlmStreamChunk(reasoning_delta="Thinking silently..."),
                LlmStreamChunk(reasoning_delta="Checking continuity..."),
                LlmUpstreamError("upstream overloaded", retryable=True, code="LLM_503"),
            ],
            [
                LlmStreamChunk(content_delta="正式切入故障转移后的正文。", finish_reason="stop"),
            ],
        ]
    )
    client = FallbackStreamClient(
        scripted,  # type: ignore[arg-type]
        fallback_chains={"writer-main": ["writer-main", "fast-router"]},
    )
    fallbacks: list[tuple[str, str, str]] = []

    async def on_fallback(from_alias: str, to_alias: str, reason: str) -> None:
        fallbacks.append((from_alias, to_alias, reason))

    chunks = [
        chunk
        async for chunk in client.stream_chat(
            model_alias="writer-main",
            messages=[{"role": "user", "content": "续写"}],
            on_fallback=on_fallback,
        )
    ]

    assert len(fallbacks) == 1
    assert fallbacks[0][0] == "writer-main"
    assert fallbacks[0][1] == "fast-router"
    assert any(c.content_delta == "正式切入故障转移后的正文。" for c in chunks)
    assert [c["model_alias"] for c in scripted.calls] == ["writer-main", "fast-router"]


@pytest.mark.asyncio
async def test_fallback_stream_client_blocks_failover_after_content_delta() -> None:
    scripted = _ScriptedStreamClient(
        [
            [
                LlmStreamChunk(content_delta="已经输出的前半段正文"),
                LlmUpstreamError("mid-stream disconnect", retryable=True, code="LLM_502"),
            ],
            [
                LlmStreamChunk(content_delta="不应被拼接的备用正文"),
            ],
        ]
    )
    client = FallbackStreamClient(
        scripted,  # type: ignore[arg-type]
        fallback_chains={"writer-main": ["writer-main", "fast-router"]},
    )
    fallbacks: list[tuple[str, str, str]] = []

    async def on_fallback(from_alias: str, to_alias: str, reason: str) -> None:
        fallbacks.append((from_alias, to_alias, reason))

    received: list[str] = []
    with pytest.raises(LlmUpstreamError):
        async for chunk in client.stream_chat(
            model_alias="writer-main",
            messages=[{"role": "user", "content": "续写"}],
            on_fallback=on_fallback,
        ):
            if chunk.content_delta:
                received.append(chunk.content_delta)

    assert received == ["已经输出的前半段正文"]
    assert fallbacks == []
    assert [c["model_alias"] for c in scripted.calls] == ["writer-main"]


@pytest.mark.asyncio
async def test_embedding_provider_dimensions_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_bodies: list[dict[str, Any]] = []
    response_dim = {"value": 1024}

    async def fake_post(self: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
        body = dict(kwargs["json"])
        captured_bodies.append(body)
        dim = response_dim["value"]
        items = [{"index": i, "embedding": [0.5] * dim} for i, _ in enumerate(body["input"])]
        return httpx.Response(
            status_code=200,
            json={"data": items},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    # 1. Auto mode sends dimensions=1024 for gemini-embedding-001
    gemini_provider = EmbeddingProvider(
        Settings(
            embedding_base_url="http://new-api:3000/v1",
            embedding_api_key="sk-test",
            llm_model_embed="gemini-embedding-001",
            embedding_dim=1024,
            embedding_send_dimensions="auto",
        )
    )
    vecs = await gemini_provider.embed_texts(["测试文本"])
    assert len(vecs) == 1
    assert len(vecs[0]) == 1024
    assert captured_bodies[-1]["dimensions"] == 1024

    # 2. Auto mode omits dimensions for BAAI/bge-m3
    bge_provider = EmbeddingProvider(
        Settings(
            embedding_base_url="http://new-api:3000/v1",
            embedding_api_key="sk-test",
            llm_model_embed="BAAI/bge-m3",
            embedding_dim=1024,
            embedding_send_dimensions="auto",
        )
    )
    await bge_provider.embed_texts(["测试文本"])
    assert "dimensions" not in captured_bodies[-1]

    # 3. Explicit false omits dimensions, and 3072-dim upstream vector truncates + L2-normalizes to 1024
    response_dim["value"] = 3072
    no_dim_provider = EmbeddingProvider(
        Settings(
            embedding_base_url="http://new-api:3000/v1",
            embedding_api_key="sk-test",
            llm_model_embed="gemini-embedding-001",
            embedding_dim=1024,
            embedding_send_dimensions="false",
        )
    )
    aligned = await no_dim_provider.embed_texts(["测试文本"])
    assert "dimensions" not in captured_bodies[-1]
    assert len(aligned[0]) == 1024
    norm = math.sqrt(sum(v * v for v in aligned[0]))
    assert abs(norm - 1.0) < 1e-6


class _FakeRagRetriever:
    async def search(
        self,
        *,
        owner_id: str,
        book_id: str,
        query: str,
        top_k: int = 4,
        doc_type: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        if doc_type == "STYLE_REF":
            return {
                "hits": [
                    {
                        "document_id": "doc-style-1",
                        "parent_chunk_id": "p-style-1",
                        "document_title": "悬疑氛围描写库",
                        "scene_title": "雨夜车厢压迫感",
                        "chapter_no": 0,
                        "scope": "GLOBAL",
                        "doc_type": "STYLE_REF",
                        "score": 0.81234,
                        "matched_snippet": "车窗水汽沿边缘往里漫，玻璃映出扭曲人影。",
                        "parent_context": "前导描写。" * 40 + "车窗水汽沿边缘往里漫，玻璃映出扭曲人影。",
                    }
                ]
            }
        return {
            "hits": [
                {
                    "document_id": "doc-ch2",
                    "parent_chunk_id": "p-ch2-1",
                    "document_title": "第2章 红衣女人",
                    "scene_title": "末班车掌心印记",
                    "chapter_no": 2,
                    "scope": "BOOK",
                    "doc_type": "CHAPTER",
                    "score": 0.93456,
                    "matched_snippet": "林默掌心暗绿印子在报站器响起时发烫。",
                    "parent_context": "前文铺垫。" * 60 + "林默掌心暗绿印子在报站器响起时发烫。后文收束。",
                }
            ]
        }


@pytest.mark.asyncio
async def test_lorekeeper_emits_rich_citations_and_measured_latency() -> None:
    settings = Settings(llm_api_key="", embedding_api_key="")
    orchestrator = EditorialTeamOrchestrator(
        settings=settings,
        llm_client=FallbackStreamClient(_ScriptedStreamClient([])),  # type: ignore[arg-type]
        router=IntentAndModelRouter(settings=settings),
        checkpoint_store=InMemoryCheckpointStore(),
        skill_registry=SkillRegistry(),
        rag_retriever=_FakeRagRetriever(),  # type: ignore[arg-type]
        enable_mcp=False,
    )
    board = EditorialBlackboard(
        run_id="run-rag-citations",
        owner_id="owner-1",
        book_id="book-1",
        chapter_no=3,
        chapter_title="第3章 迷雾",
        instruction="写林默核对报站器口型与掌心印记",
        outline_beats=["1. 车窗起雾现出老赵倒影", "2. 掌心暗绿印记再度发烫"],
    )
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(ev_type: str, payload: dict[str, Any], _agent: str = "lorekeeper") -> str:
        events.append((ev_type, payload))
        return f"ev-{len(events)}"

    _brief, returned_citations = await orchestrator._run_lorekeeper(board, emit)

    rag_results = [p for t, p in events if t == "tool_result" and p.get("call_id") == "lore-rag-search"]
    assert len(rag_results) == 1
    payload = rag_results[0]
    assert payload["success"] is True
    assert isinstance(payload["latency_ms"], int)
    assert 1 <= payload["latency_ms"] < 40
    assert payload["citations"] == returned_citations
    assert len(payload["citations"]) == 2

    first = payload["citations"][0]
    assert first["document_id"] == "doc-ch2"
    assert first["parent_chunk_id"] == "p-ch2-1"
    assert first["document_title"] == "第2章 红衣女人"
    assert first["chapter_no"] == 2
    assert first["scope"] == "BOOK"
    assert first["score"] == 0.9346
    assert "林默掌心暗绿印子" in first["matched_snippet"]
    assert "林默掌心暗绿印子" in first["excerpt"]
    assert len(first["excerpt"]) <= 425
