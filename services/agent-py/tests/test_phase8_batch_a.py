from __future__ import annotations

import json
from typing import Any, Self

import httpx
import pytest

from foliarc_agent.agent.router import IntentAndModelRouter
from foliarc_agent.config import Settings
from foliarc_agent.main import validate_runtime_security
from foliarc_agent.rag.distiller import ChapterDistiller
from foliarc_agent.rag.memory_extractor import StructuredMemoryExtractor
from foliarc_agent.rag.retriever import HybridRagRetriever
from foliarc_agent.rag.ripple_engine import RippleEngine
from foliarc_agent.rag.summarizer import HierarchicalSummarizer
from foliarc_agent.streaming.llm_client import build_chat_completion_payload


def _gemini_neon_settings() -> Settings:
    return Settings(
        llm_base_url="http://new-api:3000/v1",
        llm_api_key="sk-test-token",
        llm_model_writer_main="gemini-4-neon",
        llm_model_critic_reasoner="gemini-4-neon",
        llm_model_fast_router="gemini-4-neon",
        llm_reasoning_effort="high",
        embedding_api_key="",
        rerank_api_key="",
    )


def test_build_chat_completion_payload_handles_streaming_and_non_streaming() -> None:
    neon = _gemini_neon_settings()
    non_stream = build_chat_completion_payload(
        neon,
        model_alias="fast-router",
        messages=[{"role": "user", "content": "classify"}],
        max_tokens=128,
        temperature=0.0,
        stream=False,
        response_format={"type": "json_object"},
    )
    assert non_stream["model"] == "gemini-4-neon"
    assert non_stream["max_tokens"] >= 16384
    assert non_stream["reasoning_effort"] == "low"
    assert non_stream["response_format"] == {"type": "json_object"}
    assert "temperature" not in non_stream
    assert "stream" not in non_stream

    logical = Settings(
        llm_base_url="http://new-api:3000/v1",
        llm_api_key="sk-test-token",
        llm_model_fast_router="foliarc-fast",
        llm_slot_fast_thinking="off",
        llm_reasoning_effort="high",
    )
    plain = build_chat_completion_payload(
        logical,
        model_alias="fast-router",
        messages=[{"role": "user", "content": "summarize"}],
        max_tokens=420,
        temperature=0.2,
        stream=False,
    )
    assert plain["model"] == "foliarc-fast"
    assert plain["max_tokens"] == 420
    assert plain["temperature"] == 0.2
    assert "reasoning_effort" not in plain


@pytest.mark.asyncio
async def test_all_non_streaming_llm_callers_use_slot_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []
    responses = [
        {"choices": [{"message": {"content": '{"intent":"COMBAT_SCENE"}'}}]},
        {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "summary": {
                                    "timeAndPlace": "子夜·站台",
                                    "summaryText": "林默登上十三路公交车。",
                                    "stateChanges": "",
                                    "clueSignals": "",
                                    "povNotes": "",
                                    "involvedCharacters": ["林默"],
                                    "endingHook": "车门缓缓合拢。",
                                },
                                "memory": {
                                    "characterUpdates": [],
                                    "foreshadowingSignals": [],
                                    "relations": [],
                                    "timelineEvents": [],
                                },
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        },
        {"choices": [{"message": {"content": '{"hasSubstantiveFactChange": false, "factDeltas": []}'}}], "usage": {"prompt_tokens": 10, "completion_tokens": 20}},
        {"choices": [{"message": {"content": "精简卷级摘要"}}]},
        {"choices": [{"message": {"content": '{"characterUpdates": [], "foreshadowings": [], "relations": [], "timelineEvents": []}'}}]},
        {"choices": [{"message": {"content": '["林默与老赵", "十三路公交车"]'}}]},
    ]

    class _MockAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _ = (args, kwargs)

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            _ = args

        async def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> httpx.Response:
            _ = headers
            captured.append(json)
            body = responses.pop(0)
            return httpx.Response(200, request=httpx.Request("POST", url), json=body)

    monkeypatch.setattr(httpx, "AsyncClient", _MockAsyncClient)
    settings = _gemini_neon_settings()

    # 1. IntentAndModelRouter._llm_classify
    router = IntentAndModelRouter(settings=settings)
    intent = await router._llm_classify("写一场紧张打斗")
    assert intent == "COMBAT_SCENE"

    # 2. ChapterDistiller.distill_section (records extractionMode="llm")
    distiller = ChapterDistiller(settings)
    distilled = await distiller.distill_section(
        chapter_no=1,
        section_no=1,
        chapter_title="夜班车",
        section_title="上车",
        content="林默踏上十三路公交车，车门缓缓合拢。",
    )
    assert distilled["meta"]["extractionMode"] == "llm"

    # 3. RippleEngine._call_llm
    ripple = RippleEngine(settings)
    raw_ripple, tok_in, tok_out = await ripple._call_llm("sys", "user", max_tokens=500, json_mode=True)
    assert "hasSubstantiveFactChange" in raw_ripple and (tok_in, tok_out) == (10, 20)

    # 4. HierarchicalSummarizer._call_fast_llm
    summarizer = HierarchicalSummarizer(settings)
    rolled = await summarizer._call_fast_llm("sys", "user", max_tokens=300)
    assert rolled == "精简卷级摘要"

    # 5. StructuredMemoryExtractor._extract_with_llm
    extractor = StructuredMemoryExtractor(settings)
    extracted = await extractor._extract_with_llm(
        chapter_no=1,
        chapter_title="夜班车",
        chapter_content="林默踏上公交。",
        existing_bible=None,
    )
    assert extracted is not None

    # 6. HybridRagRetriever._transform_query
    retriever = HybridRagRetriever(settings=settings, vector_store=None, embedder=None, reranker=None)  # type: ignore[arg-type]
    rewrites = await retriever._transform_query("他为什么上车？", "林默看着十三路公交车")
    assert len(rewrites) == 2

    # Every single non-streaming call respected gemini-4-neon SlotCapabilities!
    assert len(captured) == 6
    for payload in captured:
        assert payload["model"] == "gemini-4-neon"
        assert payload["max_tokens"] >= 16384
        assert "temperature" not in payload
        assert payload["reasoning_effort"] == "low"
        assert "stream" not in payload


@pytest.mark.asyncio
async def test_distiller_fallback_records_rule_fallback_mode() -> None:
    settings = Settings(llm_api_key="", embedding_api_key="")
    distiller = ChapterDistiller(settings)
    distilled = await distiller.distill_section(
        chapter_no=2,
        section_no=1,
        chapter_title="槐荫里",
        section_title="停站",
        content="林默发现站牌背面用红漆写着别回头。",
        known_characters=["林默"],
    )
    assert distilled["meta"]["extractionMode"] == "rule_fallback"


def test_validate_runtime_security_rejects_default_token_in_prod() -> None:
    validate_runtime_security(Settings(app_env="dev", internal_service_token="foliarc-internal-dev-token-change-me"))
    validate_runtime_security(Settings(app_env="prod", internal_service_token="a-very-strong-prod-internal-token-123456"))
    with pytest.raises(RuntimeError, match="INTERNAL_SERVICE_TOKEN"):
        validate_runtime_security(Settings(app_env="prod", internal_service_token="foliarc-internal-dev-token-change-me"))
