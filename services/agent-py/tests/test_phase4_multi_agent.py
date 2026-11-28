import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from foliarc_agent.agent.multi_agent import (
    EditorialBlackboard,
    EditorialTeamOrchestrator,
    InMemoryCheckpointStore,
    _extract_critic_json_obj,
    _parse_critic_json,
)
from foliarc_agent.agent.router import FallbackStreamClient, IntentAndModelRouter
from foliarc_agent.agent.skills import SkillRegistry
from foliarc_agent.config import Settings
from foliarc_agent.streaming.llm_client import (
    LlmStreamChunk,
    LlmUpstreamError,
    OpenAICompatibleStreamClient,
    effective_max_tokens,
    is_gemini_thinking_model,
    resolve_reasoning_effort,
    resolve_slot_capabilities,
)


class _FakeStreamClient:
    """Scripted streaming LLM client for deterministic Multi-Agent & Fallback tests."""

    def __init__(self, script: list[str | list[LlmStreamChunk] | Exception]) -> None:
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
                "max_tokens": max_tokens,
                "response_format": response_format,
            }
        )
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, list):
            for chunk in item:
                yield chunk
            return
        yield LlmStreamChunk(content_delta=item, input_tokens=100, cached_tokens=40, output_tokens=50)


@pytest.mark.asyncio
async def test_intent_and_model_router_rule_and_embedding_layers() -> None:
    settings = Settings(llm_api_key="", embedding_api_key="")
    router = IntentAndModelRouter(settings=settings)

    # Layer 1: Rule keyword hit -> COMBAT_SCENE + combat-scene skill + cost-tiered models
    r1 = await router.route(
        action="CONTINUE",
        instruction="安排主角在悬崖边与黑衣刺客展开激烈剑招打斗",
        requested_model_alias="writer-main",
    )
    assert r1.intent == "COMBAT_SCENE"
    assert r1.layer == "RULE"
    assert r1.recommended_skill == "combat-scene"
    assert r1.model_plan.director == "fast-router"
    assert r1.model_plan.writer == "writer-main"
    assert r1.model_plan.critic == "critic-reasoner"

    # Layer 2: Embedding semantic match when no exact keyword appears
    r2 = await router.route(
        action="CONTINUE",
        instruction="刻画古风门派两位长老言语试探和心理博弈",
        requested_model_alias="writer-main",
    )
    assert r2.layer in ("RULE", "EMBEDDING")
    assert r2.intent in ("ANCIENT_DIALOGUE", "STYLE_POLISH", "CHAPTER_COMPOSE")


@pytest.mark.asyncio
async def test_fallback_stream_client_failover_on_429() -> None:
    fake = _FakeStreamClient(
        [
            LlmUpstreamError("HTTP 429 rate limited", retryable=True, code="LLM_HTTP_429"),
            "降级模型成功生成正文",
        ]
    )
    client = FallbackStreamClient(fake)  # type: ignore[arg-type]
    fallbacks: list[tuple[str, str]] = []

    async def on_fb(src: str, dst: str, _reason: str) -> None:
        fallbacks.append((src, dst))

    out: list[str] = []
    async for chunk in client.stream_chat(
        model_alias="critic-reasoner",
        messages=[{"role": "user", "content": "test"}],
        on_fallback=on_fb,
    ):
        out.append(chunk.content_delta)

    assert "".join(out) == "降级模型成功生成正文"
    assert fallbacks == [("critic-reasoner", "writer-main")]
    assert [c["model_alias"] for c in fake.calls] == ["critic-reasoner", "writer-main"]


@pytest.mark.asyncio
async def test_multi_agent_hitl_checkpoint_and_critic_reflection_loop() -> None:
    settings = Settings(llm_api_key="", embedding_api_key="")
    checkpoints = InMemoryCheckpointStore()
    fake = _FakeStreamClient(
        [
            # 1. DIRECTOR outline
            "1. 寒潭遇袭：黑衣人潜伏松林\n2. 剑气交锋：林青拔出玄铁重剑迎敌\n3. 尾声钩子：发现黑衣人腰间青铜令",
            # 2. WRITER draft 1
            "第一稿草稿：林青在寒潭边随意一挥木剑击退敌人。",
            # 3. CRITIC rejects draft 1 (OOC / wrong weapon -> triggers reflection!)
            '{"passed": false, "score": 60, "issues": ["设定矛盾：主角使用的是玄铁重剑而非木剑"], "revision_guidance": "改为玄铁重剑并强化动作节奏"}',
            # 4. WRITER draft 2 (revised!)
            "第二稿终稿：寒潭雾气翻涌，林青反手抽出背后八十一斤玄铁重剑，星辰剑气横扫松林，逼退黑衣刺客，并夺下其腰间残缺青铜令。",
            # 5. CRITIC approves draft 2
            '{"passed": true, "score": 92, "issues": [], "revision_guidance": ""}',
        ]
    )
    orchestrator = EditorialTeamOrchestrator(
        settings=settings,
        llm_client=FallbackStreamClient(fake),  # type: ignore[arg-type]
        router=IntentAndModelRouter(settings=settings),
        checkpoint_store=checkpoints,
        skill_registry=SkillRegistry(),
        rag_retriever=None,
        enable_mcp=False,
        max_revisions=2,
    )

    events: list[tuple[str, str, dict[str, Any]]] = []

    async def emit(ev_type: str, payload: dict[str, Any], agent: str = "writer") -> str:
        events.append((ev_type, agent, payload))
        return f"ev-{len(events)}"

    ctrl_ev = asyncio.Event()

    async def check_ctrl() -> None:
        return None

    # Phase A: Run until HITL OUTLINE_APPROVAL interrupt
    board = EditorialBlackboard(
        run_id="run-ma-1",
        book_title="星辰剑录",
        chapter_no=3,
        chapter_title="寒潭剑影",
        instruction="安排一场打斗戏并埋下青铜令线索",
        require_outline_approval=True,
    )
    res1 = await orchestrator.run(
        initial_state=board,
        emit=emit,
        control_event=ctrl_ev,
        check_control=check_ctrl,
        resumed=False,
    )
    assert res1.status == "INTERRUPTED"
    assert res1.interrupt_type == "OUTLINE_APPROVAL"
    assert res1.current_node == "DIRECTOR"
    assert res1.route_intent == "COMBAT_SCENE"
    assert res1.interrupt_payload is not None
    assert len(res1.interrupt_payload["beats"]) == 3

    # Verify PostgreSQL checkpoint saved for ROUTER + DIRECTOR(INTERRUPTED)
    saved_nodes_1 = [(n, st) for _, n, st, _ in checkpoints.records["run-ma-1"]]
    assert saved_nodes_1 == [("ROUTER", "COMPLETED"), ("DIRECTOR", "INTERRUPTED")]

    # Phase B: Human edits outline & approves -> resumes from PG checkpoint -> Lorekeeper -> Writer -> Critic -> Writer -> Critic
    edited_outline = "1. 寒潭遇袭\n2. 玄铁重剑破阵\n3. 夺得青铜令残片（作者微调）"
    res2 = await orchestrator.run(
        initial_state=EditorialBlackboard(run_id="run-ma-1"),
        emit=emit,
        control_event=ctrl_ev,
        check_control=check_ctrl,
        resumed=True,
        approval_payload={"approved": True, "edited_outline": edited_outline, "feedback": ""},
    )
    assert res2.status == "COMPLETED"
    assert res2.revision_count == 1
    assert "八十一斤玄铁重剑" in res2.accumulated_text

    # Verify full checkpoint progression & reflection events
    saved_nodes_all = [n for _, n, _, _ in checkpoints.records["run-ma-1"]]
    assert saved_nodes_all == ["ROUTER", "DIRECTOR", "LOREKEEPER", "WRITER", "CRITIC", "WRITER", "CRITIC"]
    assert any(t == "draft_reset" for t, _, _ in events)
    assert any(t == "critic_review" and p["passed"] is False for t, _, p in events)
    assert any(t == "critic_review" and p["passed"] is True and p["score"] == 92 for t, _, p in events)


@pytest.mark.asyncio
@pytest.mark.parametrize(("requested", "limit"), [(0, 0), (1, 1), (2, 2), (99, 2)])
async def test_repeated_critic_rejections_stop_at_revision_limit(requested: int, limit: int) -> None:
    settings = Settings(llm_api_key="", embedding_api_key="")
    script: list[str | list[LlmStreamChunk] | Exception] = []
    for i in range(limit + 1):
        script.extend([
            f"第 {i + 1} 稿：林青持剑进城。",
            [
                LlmStreamChunk(reasoning_delta="正在核对佩剑。", content_delta='{"passed":'),
                LlmStreamChunk(reasoning_delta="与前文有出入。", content_delta='false,"score":60}'),
            ],
        ])
    fake = _FakeStreamClient(script)
    checkpoints = InMemoryCheckpointStore()
    orchestrator = EditorialTeamOrchestrator(
        settings=settings,
        llm_client=FallbackStreamClient(fake),  # type: ignore[arg-type]
        router=IntentAndModelRouter(settings=settings),
        checkpoint_store=checkpoints,
        skill_registry=SkillRegistry(),
        max_revisions=requested,
    )
    events: list[tuple[str, str, dict[str, Any]]] = []

    async def emit(event: str, payload: dict[str, Any], agent: str) -> str:
        events.append((event, agent, payload))
        return str(len(events))

    async def check_ctrl() -> None:
        return None

    result = await orchestrator.run(
        initial_state=EditorialBlackboard(run_id="always-reject", current_node="WRITER"),
        emit=emit,
        control_event=asyncio.Event(),
        check_control=check_ctrl,
    )
    assert result.status == "COMPLETED"
    assert result.current_node == "DONE"
    assert result.revision_count == limit
    assert result.accumulated_text == f"第 {limit + 1} 稿：林青持剑进城。"
    critic_checkpoints = [
        (board.current_node, board.revision_count)
        for _, node, _, board in checkpoints.records["always-reject"]
        if node == "CRITIC"
    ]
    assert critic_checkpoints == [("WRITER", i) for i in range(1, limit + 1)] + [("DONE", limit)]
    assert len(fake.calls) == 2 * (limit + 1)
    assert [p["revision"] for t, _, p in events if t == "draft_reset"] == list(range(1, limit + 1))
    verdicts = [
        (p["revision_count"], p["max_revisions"], p["passed"])
        for t, _, p in events if t == "critic_review"
    ]
    assert verdicts == [(i, limit, False) for i in range(limit + 1)]
    assert [(t, p.get("content")) for t, agent, p in events if agent == "critic" and t != "agent_handoff"] == [
        ("thought_delta", "正在核对佩剑。"), ("thought_delta", "与前文有出入。"), ("critic_review", None),
    ] * (limit + 1)


@pytest.mark.asyncio
async def test_previous_chapters_context_flows_to_director_writer_and_critic() -> None:
    settings = Settings(llm_api_key="", embedding_api_key="")
    checkpoints = InMemoryCheckpointStore()
    fake = _FakeStreamClient(
        [
            "1. 紧承第一章结尾：林青手持残缺青铜令退入古寺\n2. 黑衣人追至门外对峙",
            "雨声未歇，林青握紧刚从寒潭边拾起的残缺青铜令，闪身没入古寺破败的山门。",
            [
                LlmStreamChunk(reasoning_delta="青铜令的来历和前文一致。{"),
                LlmStreamChunk(reasoning_delta='"passed": true, "score": 90}'),
                LlmStreamChunk(reasoning_delta="章节衔接自然。"),
            ],
        ]
    )
    orchestrator = EditorialTeamOrchestrator(
        settings=settings,
        llm_client=FallbackStreamClient(fake),  # type: ignore[arg-type]
        router=IntentAndModelRouter(settings=settings),
        checkpoint_store=checkpoints,
        skill_registry=SkillRegistry(),
        rag_retriever=None,
        enable_mcp=False,
    )

    critic_events: list[tuple[str, dict[str, Any]]] = []

    async def emit(ev_type: str, payload: dict[str, Any], agent: str = "writer") -> str:
        if agent == "critic":
            critic_events.append((ev_type, payload))
        return "ev-1"

    async def check_ctrl() -> None:
        return None

    prev_ctx = "【上一章（第 1 章《寒潭遗令》）正文衔接】\n林青在寒潭边拾起残缺青铜令，身后的松林里忽有铁甲铿锵逼近。"
    board = EditorialBlackboard(
        run_id="run-ch2-continuity",
        book_title="星辰剑录",
        chapter_no=2,
        chapter_title="古寺避雨",
        chapter_context="",
        previous_chapters_context=prev_ctx,
        instruction="",
        require_outline_approval=False,
    )
    res = await orchestrator.run(
        initial_state=board,
        emit=emit,
        control_event=asyncio.Event(),
        check_control=check_ctrl,
        resumed=False,
    )
    assert res.status == "COMPLETED"
    assert len(fake.calls) == 3  # DIRECTOR, WRITER, CRITIC
    assert [p["content"] for t, p in critic_events if t == "thought_delta"] == [
        "青铜令的来历和前文一致。", "章节衔接自然。",
    ]
    assert any(t == "critic_review" and p["score"] == 90 for t, p in critic_events)
    for call in fake.calls:
        combined = "\n".join(str(m.get("content") or "") for m in call["messages"])
        assert "残缺青铜令" in combined
        assert "铁甲铿锵逼近" in combined


@pytest.mark.asyncio
async def test_writer_empty_reasoning_truncation_auto_falls_back_to_writer_main() -> None:
    settings = Settings(llm_api_key="", embedding_api_key="")
    fake = _FakeStreamClient(
        [
            # 1. DIRECTOR outline
            "1. 藏经阁密室：林玄初次淬体\n2. 丹房后巷：暗伤经脉探查",
            # 2. WRITER on critic-reasoner exhausts tokens in reasoning_content -> empty content
            [
                LlmStreamChunk(
                    reasoning_delta="构思四个场景细节...",
                    content_delta="",
                    finish_reason="length",
                    input_tokens=180,
                    output_tokens=3200,
                )
            ],
            # 3. WRITER auto-fallback to writer-main produces real prose
            "夜雨敲打着丹房后巷的青瓦，林玄指尖微颤，顺着残图经脉节点稳住体内灵力。",
            # 4. CRITIC receives non-empty prose and approves
            '{"passed": true, "score": 90, "issues": [], "revision_guidance": ""}',
        ]
    )
    orchestrator = EditorialTeamOrchestrator(
        settings=settings,
        llm_client=FallbackStreamClient(fake),  # type: ignore[arg-type]
        router=IntentAndModelRouter(settings=settings),
        checkpoint_store=InMemoryCheckpointStore(),
        skill_registry=SkillRegistry(),
        rag_retriever=None,
        enable_mcp=False,
    )

    events: list[tuple[str, str, dict[str, Any]]] = []

    async def emit(ev_type: str, payload: dict[str, Any], agent: str = "writer") -> str:
        events.append((ev_type, agent, payload))
        return f"ev-{len(events)}"

    async def check_ctrl() -> None:
        return None

    res = await orchestrator.run(
        initial_state=EditorialBlackboard(
            run_id="run-writer-fallback",
            book_title="丹道长生",
            chapter_no=2,
            chapter_title="雨夜探巷",
            requested_model_alias="critic-reasoner",
            require_outline_approval=False,
        ),
        emit=emit,
        control_event=asyncio.Event(),
        check_control=check_ctrl,
    )

    assert res.status == "COMPLETED"
    assert "夜雨敲打着丹房后巷的青瓦" in res.accumulated_text
    assert [c["model_alias"] for c in fake.calls] == [
        "fast-router",
        "critic-reasoner",
        "writer-main",
        "critic-reasoner",
    ]
    critic_user_msg = str(fake.calls[3]["messages"][1]["content"])
    assert "夜雨敲打着丹房后巷的青瓦" in critic_user_msg
    assert any(t == "thought_delta" and "正文空稿保护" in str(p.get("content", "")) for t, _, p in events)


@pytest.mark.asyncio
async def test_critic_truncated_reasoning_falls_back_and_never_false_passes() -> None:
    assert _parse_critic_json("", draft_text="有正文", finish_reason="length")["passed"] is False
    assert _parse_critic_json('{"passed": true, "score": 95}', draft_text="")["passed"] is False

    settings = Settings(llm_api_key="", embedding_api_key="")
    fake = _FakeStreamClient(
        [
            "1. 古寺避雨：林青查探青铜令",
            "林青吹灭油灯，将残缺青铜令收入袖中。",
            # CRITIC on critic-reasoner truncates inside reasoning_content with empty content
            [
                LlmStreamChunk(
                    reasoning_delta="正在核对青铜令的去向。",
                    content_delta='{"passed":',
                    finish_reason="length",
                    input_tokens=150,
                    output_tokens=1200,
                )
            ],
            # CRITIC auto-fallback to writer-main outputs valid JSON
            [
                LlmStreamChunk(reasoning_delta="前后描写一致。", content_delta='{"passed": true,'),
                LlmStreamChunk(content_delta='"score": 88, "issues": [], "revision_guidance": ""}'),
            ],
        ]
    )
    orchestrator = EditorialTeamOrchestrator(
        settings=settings,
        llm_client=FallbackStreamClient(fake),  # type: ignore[arg-type]
        router=IntentAndModelRouter(settings=settings),
        checkpoint_store=InMemoryCheckpointStore(),
        skill_registry=SkillRegistry(),
        rag_retriever=None,
        enable_mcp=False,
    )

    events: list[tuple[str, str, dict[str, Any]]] = []

    async def emit(ev_type: str, payload: dict[str, Any], agent: str = "writer") -> str:
        events.append((ev_type, agent, payload))
        return f"ev-{len(events)}"

    async def check_ctrl() -> None:
        return None

    res = await orchestrator.run(
        initial_state=EditorialBlackboard(
            run_id="run-critic-fallback",
            book_title="星辰剑录",
            chapter_no=2,
            chapter_title="古寺避雨",
            require_outline_approval=False,
        ),
        emit=emit,
        control_event=asyncio.Event(),
        check_control=check_ctrl,
    )

    assert res.status == "COMPLETED"
    assert [c["model_alias"] for c in fake.calls] == [
        "fast-router",
        "writer-main",
        "critic-reasoner",
        "writer-main",
    ]
    assert any(t == "critic_review" and p["score"] == 88 and p["passed"] is True for t, _, p in events)
    assert [p["content"] for t, agent, p in events if t == "thought_delta" and agent == "critic"] == [
        "正在核对青铜令的去向。", "\n上一次校对未能完成，正在重新核查。\n", "前后描写一致。",
    ]


@pytest.mark.asyncio
async def test_writer_empty_after_fallback_raises_llm_empty_draft() -> None:
    settings = Settings(llm_api_key="", embedding_api_key="")
    fake = _FakeStreamClient(
        [
            "1. 藏经阁密室：林玄初次淬体",
            [LlmStreamChunk(reasoning_delta="thinking...", content_delta="", finish_reason="length")],
            [LlmStreamChunk(content_delta="   ", finish_reason="stop")],
        ]
    )
    orchestrator = EditorialTeamOrchestrator(
        settings=settings,
        llm_client=FallbackStreamClient(fake),  # type: ignore[arg-type]
        router=IntentAndModelRouter(settings=settings),
        checkpoint_store=InMemoryCheckpointStore(),
        skill_registry=SkillRegistry(),
        rag_retriever=None,
        enable_mcp=False,
    )

    async def emit(_ev_type: str, _payload: dict[str, Any], _agent: str = "writer") -> str:
        return "ev-1"

    async def check_ctrl() -> None:
        return None

    with pytest.raises(LlmUpstreamError) as exc_info:
        await orchestrator.run(
            initial_state=EditorialBlackboard(
                run_id="run-writer-both-empty",
                book_title="丹道长生",
                chapter_no=2,
                requested_model_alias="critic-reasoner",
                require_outline_approval=False,
            ),
            emit=emit,
            control_event=asyncio.Event(),
            check_control=check_ctrl,
        )

    assert exc_info.value.code == "LLM_EMPTY_DRAFT"
    assert len(fake.calls) == 3  # DIRECTOR + WRITER + WRITER fallback; CRITIC never called!


@pytest.mark.asyncio
async def test_critic_json_mode_robust_extraction_and_inconclusive_preserves_valid_draft() -> None:
    settings = Settings(llm_api_key="", embedding_api_key="")
    assert effective_max_tokens(settings, "critic-reasoner", 2048) >= 10240

    # Robust extraction handles prose braces + fenced JSON + raw newline inside string
    messy = '核查说明 {非JSON注释}：\n```json\n{"passed": true, "score": 91, "issues": [], "revision_guidance": "第一行\n第二行"}\n```'
    extracted = _extract_critic_json_obj(messy)
    assert extracted is not None
    assert extracted["score"] == 91
    assert extracted["passed"] is True

    # If both primary critic and writer-main fallback truncate while draft is non-empty,
    # orchestrator keeps the valid draft instead of wiping it with draft_reset!
    fake = _FakeStreamClient(
        [
            "1. 十三路公交停靠槐荫里",
            "车门吱呀一声合拢，林默攥紧了那张皱巴巴的旧车票，后窗玻璃上忽然映出一张惨白的脸。",
            [LlmStreamChunk(reasoning_delta="长思考...", content_delta="", finish_reason="length")],
            [LlmStreamChunk(content_delta="", finish_reason="length")],
        ]
    )
    orchestrator = EditorialTeamOrchestrator(
        settings=settings,
        llm_client=FallbackStreamClient(fake),  # type: ignore[arg-type]
        router=IntentAndModelRouter(settings=settings),
        checkpoint_store=InMemoryCheckpointStore(),
        skill_registry=SkillRegistry(),
        rag_retriever=None,
        enable_mcp=False,
        max_revisions=2,
    )
    events: list[tuple[str, str, dict[str, Any]]] = []

    async def emit(ev_type: str, payload: dict[str, Any], agent: str = "writer") -> str:
        events.append((ev_type, agent, payload))
        return f"ev-{len(events)}"

    async def check_ctrl() -> None:
        return None

    res = await orchestrator.run(
        initial_state=EditorialBlackboard(
            run_id="run-critic-double-truncate",
            book_title="十三路公交车",
            chapter_no=1,
            chapter_title="不能回的终点",
            require_outline_approval=False,
        ),
        emit=emit,
        control_event=asyncio.Event(),
        check_control=check_ctrl,
    )

    assert res.status == "COMPLETED"
    assert res.revision_count == 0
    assert "旧车票" in res.accumulated_text
    assert not any(t == "draft_reset" for t, _, _ in events)
    assert len(fake.calls) == 4
    assert any(t == "critic_review" and p.get("inconclusive") for t, _, p in events)
    # Fallback critic call explicitly requested JSON mode with >= 2048 tokens
    assert fake.calls[3]["model_alias"] == "writer-main"
    assert fake.calls[3]["response_format"] == {"type": "json_object"}
    assert fake.calls[3]["max_tokens"] >= 2048


@pytest.mark.asyncio
async def test_gemini_4_neon_high_thinking_payload_and_fast_router_effort_cap() -> None:
    settings = Settings(
        llm_base_url="http://new-api:3000/v1",
        llm_api_key="sk-foliarc-local-test",
        llm_model_writer_main="gemini-4-neon",
        llm_model_critic_reasoner="gemini-4-neon",
        llm_model_fast_router="gemini-3.5-flash-lite",
        llm_reasoning_effort="high",
        embedding_api_key="",
    )
    assert is_gemini_thinking_model("gemini-4-neon") is True
    assert effective_max_tokens(settings, "writer-main", 4096) >= 16384
    assert resolve_reasoning_effort(settings, "gemini-4-neon", "writer-main") == "high"
    assert resolve_reasoning_effort(settings, "gemini-3.5-flash-lite", "fast-router") == "low"

    captured_payloads: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        sse = (
            'data: {"choices":[{"delta":{"content":"{\\"passed\\":true,\\"score\\":95}"},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        client = OpenAICompatibleStreamClient(settings, http_client=http_client)
        chunks = [
            c
            async for c in client.stream_chat(
                model_alias="critic-reasoner",
                messages=[{"role": "user", "content": "audit chapter"}],
                temperature=0.1,
                max_tokens=2048,
                response_format={"type": "json_object"},
            )
        ]

    assert any('{"passed":true,"score":95}' in c.content_delta for c in chunks)
    assert len(captured_payloads) == 1
    payload = captured_payloads[0]
    assert payload["model"] == "gemini-4-neon"
    assert payload["reasoning_effort"] == "high"
    assert payload["response_format"] == {"type": "json_object"}
    assert "temperature" not in payload
    assert payload["max_tokens"] >= 16384


_JSON_OBJECT = {"type": "json_object"}


@pytest.mark.parametrize(
    ("alias", "model", "overrides", "requested", "budget", "options"),
    [
        (
            "writer-main", "foliarc-writer",
            {"llm_slot_writer_thinking": "on", "llm_slot_writer_effort": "medium"},
            6000, 24000, {"reasoning_effort": "medium"},
        ),
        (
            "critic-reasoner", "foliarc-critic",
            {"llm_slot_critic_thinking": "on", "llm_slot_critic_json_mode": "true"},
            9000, 32768, {"reasoning_effort": "high", "response_format": _JSON_OBJECT},
        ),
        (
            "fast-router", "foliarc-fast", {"llm_slot_fast_thinking": "on"},
            2048, 16384, {"reasoning_effort": "low"},
        ),
        (
            "fast-router", "foliarc-fast", {"llm_slot_fast_effort": "xhigh"},
            6000, 24000, {"reasoning_effort": "xhigh"},
        ),
        (
            "fast-router", "foliarc-fast", {"llm_slot_fast_thinking": "off"},
            10000, 10000, {"temperature": 0.3, "response_format": _JSON_OBJECT},
        ),
        (
            "critic-reasoner", "foliarc-critic",
            {"llm_slot_critic_thinking": "off", "llm_slot_critic_json_mode": "false",
             "llm_reasoning_effort": ""},
            2048, 2048, {"temperature": 0.3},
        ),
        (
            "writer-main", "gemini-4-neon", {}, 9000, 32768,
            {"reasoning_effort": "high", "response_format": _JSON_OBJECT},
        ),
        (
            "fast-router", "deepseek-chat", {}, 2048, 2048,
            {"temperature": 0.3, "response_format": _JSON_OBJECT},
        ),
        ("critic-reasoner", "deepseek-reasoner", {"llm_reasoning_effort": ""}, 6000, 16384, {}),
        (
            "critic-reasoner", "deepseek-reasoner", {"llm_slot_critic_json_mode": "true"},
            6000, 16384, {"reasoning_effort": "high", "response_format": _JSON_OBJECT},
        ),
    ],
)
@pytest.mark.asyncio
async def test_slot_request_payload(
    alias: str, model: str, overrides: dict[str, str], requested: int, budget: int,
    options: dict[str, Any],
) -> None:
    config = {"llm_reasoning_effort": "high", f"llm_model_{alias.replace('-', '_')}": model}
    settings = Settings(_env_file=None, llm_api_key="sk-slot-test", **(config | overrides))
    messages = [{"role": "user", "content": "Review this chapter."}]
    payloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(200, text="data: [DONE]\n\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        stream = OpenAICompatibleStreamClient(settings, http_client).stream_chat(
            model_alias=alias, messages=messages, temperature=0.3,
            max_tokens=requested, response_format=_JSON_OBJECT,
        )
        assert [chunk async for chunk in stream] == []

    assert payloads == [{
        "model": model,
        "messages": messages,
        "max_tokens": budget,
        "stream": True,
        "stream_options": {"include_usage": True},
        **options,
    }]
    assert effective_max_tokens(settings, alias, requested) == budget
    assert resolve_reasoning_effort(settings, model, alias) == options.get("reasoning_effort")


@pytest.mark.parametrize(("configured", "expected"), [(1000, 4096), (100000, 65536)])
def test_explicit_thinking_budget_clamps_configured_ceiling(configured: int, expected: int) -> None:
    settings = Settings(_env_file=None, llm_slot_writer_thinking="on", llm_slot_max_output_ceiling=configured)
    capabilities = resolve_slot_capabilities(settings, "deepseek-reasoner", "writer-main")
    assert capabilities.max_tokens_ceiling == expected
    assert capabilities.effective_max_tokens(20000) == expected
