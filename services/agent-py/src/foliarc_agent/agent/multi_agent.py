from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, Field

from foliarc_agent.agent.genre_profiles import GenreProfileRegistry
from foliarc_agent.agent.mcp_client import McpLoreClient
from foliarc_agent.agent.prose_polish import (
    apply_paragraph_patches,
    build_paragraph_patch_messages,
    format_prose_scan_report,
    parse_paragraph_patches,
    scan_draft_prose,
)
from foliarc_agent.agent.router import FallbackStreamClient, IntentAndModelRouter
from foliarc_agent.agent.skills import SkillRegistry, SkillSpec
from foliarc_agent.config import Settings
from foliarc_agent.rag.retriever import HybridRagRetriever
from foliarc_agent.streaming.llm_client import LlmStreamChunk, LlmUpstreamError
from foliarc_agent.streaming.protocol import ControlSignal

logger = logging.getLogger(__name__)

EmitWithAgentFn = Callable[[str, dict[str, Any], str], Awaitable[str]]
CheckControlFn = Callable[[], Awaitable[ControlSignal | None]]
MAX_CRITIC_REVISIONS = 2


class EditorialBlackboard(BaseModel):
    """
    Shared State (Blackboard Pattern) persisted to PostgreSQL `agent_checkpoints`
    after every Multi-Agent node transition to prevent message-passing distortion
    and enable zero-resource-hold HITL interrupts & deterministic recovery.
    """

    run_id: str
    owner_id: str = ""
    book_id: str = ""
    chapter_no: int | None = None
    section_id: str | None = None
    narrative_order: int | None = None
    precision_mode: str = "AUTO"
    action: str = "CONTINUE"
    book_title: str = ""
    genre: str | None = None
    genre_code: str = ""
    sub_genre_tags: str = ""
    style_anchors_text: str = ""
    synopsis: str | None = None
    story_charter: str = ""
    chapter_title: str = ""
    chapter_context: str = ""
    previous_chapters_context: str = ""
    rolling_summary_context: str = ""
    active_state_brief: str = ""
    pov_character: str = ""
    foreshadowing_writer_pack: str = ""
    foreshadowing_critic_pack: str = ""
    critic_guard_brief: str = ""
    director_lore_brief: str = ""
    instruction: str = ""
    requested_model_alias: str = "writer-main"
    require_outline_approval: bool = True

    step_no: int = 0
    current_node: str = "ROUTER"
    route_intent: str = "CHAPTER_COMPOSE"
    route_layer: str = "DEFAULT"
    route_reason: str = ""
    recommended_skill: str | None = None
    secondary_skill: str | None = None
    model_plan: dict[str, str] = Field(
        default_factory=lambda: {
            "director": "fast-router",
            "lorekeeper": "fast-router",
            "writer": "writer-main",
            "critic": "critic-reasoner",
        }
    )

    outline_text: str = ""
    outline_beats: list[str] = Field(default_factory=list)
    human_approved: bool = False
    human_feedback: str = ""

    lore_brief: str = ""
    rag_citations: list[dict[str, Any]] = Field(default_factory=list)

    draft_text: str = ""
    critic_score: int = 0
    critic_passed: bool = False
    critic_issues: list[str] = Field(default_factory=list)
    critic_guidance: str = ""
    critic_revision_mode: str = "FULL_REWRITE"
    critic_target_paragraphs: list[int] = Field(default_factory=list)
    revision_count: int = Field(default=0, ge=0)
    max_revisions: int = MAX_CRITIC_REVISIONS


class CheckpointStore(Protocol):
    async def save(
        self,
        *,
        run_id: str,
        step_no: int,
        node_name: str,
        status: str,
        state: EditorialBlackboard,
    ) -> None: ...

    async def load_latest(self, run_id: str) -> EditorialBlackboard | None: ...


class HttpBizCheckpointStore:
    """Persists and reloads Blackboard Checkpoints via biz-java PostgreSQL endpoints."""

    def __init__(self, settings: Settings) -> None:
        self._base_url = settings.biz_java_base_url.rstrip("/")
        self._token = settings.internal_service_token

    async def save(
        self,
        *,
        run_id: str,
        step_no: int,
        node_name: str,
        status: str,
        state: EditorialBlackboard,
    ) -> None:
        url = f"{self._base_url}/internal/v1/runs/{run_id}/checkpoints"
        headers = {"X-Internal-Token": self._token}
        payload = {
            "step_no": step_no,
            "node_name": node_name,
            "status": status,
            "state_json": state.model_dump_json(),
        }
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(url, headers=headers, json=payload)
                if resp.status_code >= 400:
                    logger.warning("Checkpoint save failed for %s step %d: HTTP %s", run_id, step_no, resp.status_code)
        except httpx.HTTPError as exc:
            logger.warning("Could not persist checkpoint for %s: %s", run_id, exc)

    async def load_latest(self, run_id: str) -> EditorialBlackboard | None:
        url = f"{self._base_url}/internal/v1/runs/{run_id}/checkpoint/latest"
        headers = {"X-Internal-Token": self._token}
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code != 200:
                    return None
                data = resp.json()
                if not data.get("found"):
                    return None
                raw_json = data["checkpoint"]["stateJson"]
                return EditorialBlackboard.model_validate_json(raw_json)
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logger.warning("Could not load latest checkpoint for %s: %s", run_id, exc)
            return None


class InMemoryCheckpointStore:
    """In-memory CheckpointStore for fast unit tests."""

    def __init__(self) -> None:
        self.records: dict[str, list[tuple[int, str, str, EditorialBlackboard]]] = {}

    async def save(
        self,
        *,
        run_id: str,
        step_no: int,
        node_name: str,
        status: str,
        state: EditorialBlackboard,
    ) -> None:
        snap = EditorialBlackboard.model_validate(state.model_dump())
        self.records.setdefault(run_id, []).append((step_no, node_name, status, snap))

    async def load_latest(self, run_id: str) -> EditorialBlackboard | None:
        items = self.records.get(run_id)
        if not items:
            return None
        return EditorialBlackboard.model_validate(items[-1][3].model_dump())


@dataclass(slots=True)
class _StreamCollectResult:
    text: str
    reasoning_text: str
    ctrl: ControlSignal | None
    finish_reason: str | None = None


@dataclass(slots=True)
class MultiAgentResult:
    status: Literal["COMPLETED", "PAUSED", "CANCELLED", "INTERRUPTED"]
    accumulated_text: str
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    current_node: str
    route_intent: str
    revision_count: int
    interrupt_type: str | None = None
    interrupt_payload: dict[str, Any] | None = None


class EditorialTeamOrchestrator:
    """
    Phase 4 Multi-Agent Novel Editorial Pipeline:
      ROUTER -> DIRECTOR -> [HITL OUTLINE_APPROVAL INTERRUPT] -> LOREKEEPER -> WRITER <-> CRITIC (max 2)
    """

    def __init__(
        self,
        *,
        settings: Settings,
        llm_client: FallbackStreamClient,
        router: IntentAndModelRouter,
        checkpoint_store: CheckpointStore,
        skill_registry: SkillRegistry,
        rag_retriever: HybridRagRetriever | None = None,
        enable_mcp: bool = True,
        max_revisions: int = MAX_CRITIC_REVISIONS,
    ) -> None:
        self._settings = settings
        self._llm = llm_client
        self._router = router
        self._checkpoints = checkpoint_store
        self._skills = skill_registry
        self._rag = rag_retriever
        self._enable_mcp = enable_mcp
        self._max_revisions = max(0, min(max_revisions, MAX_CRITIC_REVISIONS))

    async def run(
        self,
        *,
        initial_state: EditorialBlackboard,
        emit: EmitWithAgentFn,
        control_event: asyncio.Event,
        check_control: CheckControlFn,
        resumed: bool = False,
        approval_payload: dict[str, Any] | None = None,
    ) -> MultiAgentResult:
        state = initial_state
        state.max_revisions = self._max_revisions
        total_in = 0
        total_cached = 0
        total_out = 0

        if resumed:
            restored = await self._checkpoints.load_latest(state.run_id)
            if restored is not None:
                state = restored
                state.max_revisions = self._max_revisions
                if initial_state.instruction and not approval_payload:
                    state.instruction = initial_state.instruction

            if approval_payload is not None:
                approved = bool(approval_payload.get("approved", True))
                edited_outline = str(approval_payload.get("edited_outline") or "").strip()
                feedback = str(approval_payload.get("feedback") or "").strip()
                if edited_outline:
                    state.outline_text = edited_outline
                    state.outline_beats = _extract_beats(edited_outline)
                if feedback:
                    state.human_feedback = feedback
                if approved:
                    state.human_approved = True
                    state.current_node = "LOREKEEPER"
                    await emit(
                        "agent_handoff",
                        {
                            "from_agent": "human",
                            "to_agent": "lorekeeper",
                            "reason": "作者已批准章节大纲，交由设定管家核验设定与前文记忆",
                        },
                        "director",
                    )
                else:
                    state.human_approved = False
                    state.current_node = "DIRECTOR"
                    await emit(
                        "agent_handoff",
                        {
                            "from_agent": "human",
                            "to_agent": "director",
                            "reason": f"作者打回大纲并提出修改意见：{feedback or '请调整节奏与冲突'}",
                        },
                        "director",
                    )

        async def _on_fallback(src: str, dst: str, reason: str) -> None:
            logger.info("Switching model from %s to %s: %s", src, dst, reason[:120])
            await emit(
                "thought_delta",
                {"content": "\n当前模型暂时无法响应，正在切换模型继续处理。\n"},
                state.current_node.lower(),
            )

        async def _collect_stream(
            *,
            agent: str,
            model_alias: str,
            messages: list[dict[str, Any]],
            temperature: float = 0.7,
            max_tokens: int = 1800,
            response_format: dict[str, Any] | None = None,
            stream_as: Literal["text_delta", "thought_delta", "outline_delta", "none"],
        ) -> _StreamCollectResult:
            nonlocal total_in, total_cached, total_out
            parts: list[str] = []
            reasoning_parts: list[str] = []
            pending_critic_json = ""
            finish_reason: str | None = None
            seg_in = 0
            seg_cached = 0
            seg_out = 0
            extra_kwargs: dict[str, Any] = {}
            if response_format is not None:
                extra_kwargs["response_format"] = response_format
            stream_iter = self._llm.stream_chat(
                model_alias=model_alias,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                on_fallback=_on_fallback,
                **extra_kwargs,
            )
            try:
                while True:
                    ctrl = await check_control()
                    if ctrl is not None:
                        return _StreamCollectResult(
                            text="".join(parts),
                            reasoning_text="".join(reasoning_parts),
                            ctrl=ctrl,
                            finish_reason=finish_reason,
                        )

                    next_task = asyncio.create_task(anext(stream_iter))
                    ctrl_task = asyncio.create_task(control_event.wait())
                    done, pending = await asyncio.wait(
                        {next_task, ctrl_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for t in pending:
                        t.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await t

                    if ctrl_task in done and control_event.is_set():
                        return _StreamCollectResult(
                            text="".join(parts),
                            reasoning_text="".join(reasoning_parts),
                            ctrl=await check_control(),
                            finish_reason=finish_reason,
                        )

                    try:
                        chunk: LlmStreamChunk = next_task.result()
                    except StopAsyncIteration:
                        break

                    if chunk.reasoning_delta:
                        summary = chunk.reasoning_delta
                        reasoning_parts.append(summary)
                        if agent == "critic":
                            summary, pending_critic_json = _split_critic_summary(pending_critic_json + summary)
                        if summary:
                            await emit("thought_delta", {"content": summary}, agent)
                    if chunk.content_delta:
                        parts.append(chunk.content_delta)
                        if stream_as == "text_delta":
                            await emit("text_delta", {"content": chunk.content_delta}, agent)
                        elif stream_as == "outline_delta":
                            await emit("outline_delta", {"content": chunk.content_delta}, agent)
                        elif stream_as == "thought_delta":
                            await emit(
                                "thought_delta",
                                {"content": chunk.content_delta},
                                agent,
                            )
                    if chunk.finish_reason is not None:
                        finish_reason = chunk.finish_reason
                    if chunk.input_tokens is not None:
                        seg_in = chunk.input_tokens
                    if chunk.cached_tokens is not None:
                        seg_cached = chunk.cached_tokens
                    if chunk.output_tokens is not None:
                        seg_out = chunk.output_tokens
            finally:
                with contextlib.suppress(Exception):
                    await stream_iter.aclose()

            total_in += seg_in
            total_cached += seg_cached
            total_out += seg_out
            return _StreamCollectResult(
                text="".join(parts),
                reasoning_text="".join(reasoning_parts),
                ctrl=await check_control(),
                finish_reason=finish_reason,
            )

        # =====================================================================
        # NODE 0: ROUTER (Multi-layer Intent + Model Routing)
        # =====================================================================
        if state.current_node == "ROUTER":
            allowed_skills = (
                set(
                    self._skills.available_names(
                        genre_code=state.genre_code or None,
                        sub_genre_tags=state.sub_genre_tags or None,
                    )
                )
                if (state.genre_code or state.sub_genre_tags)
                else None
            )
            decision = await self._router.route(
                action=state.action,
                instruction=state.instruction,
                chapter_context=state.chapter_context,
                requested_model_alias=state.requested_model_alias,
                genre_code=state.genre_code or None,
                sub_genre_tags=state.sub_genre_tags or None,
                allowed_skills=allowed_skills,
            )
            state.route_intent = decision.intent
            state.route_layer = decision.layer
            state.route_reason = decision.reason
            state.recommended_skill = decision.recommended_skill
            state.model_plan = decision.model_plan.to_dict()
            state.step_no += 1
            await self._checkpoints.save(
                run_id=state.run_id,
                step_no=state.step_no,
                node_name="ROUTER",
                status="COMPLETED",
                state=state,
            )
            await emit("route_decision", decision.to_dict(), "router")
            await emit(
                "agent_handoff",
                {
                    "from_agent": "router",
                    "to_agent": "director",
                    "reason": f"意图={decision.intent}（{decision.layer}），移交总编规划章节节拍大纲",
                },
                "router",
            )
            state.current_node = "DIRECTOR"

        # =====================================================================
        # NODE 1: DIRECTOR (Beat Sheet Planner + HITL Interrupt)
        # =====================================================================
        if state.current_node == "DIRECTOR":
            await self._hydrate_director_continuity(state)
            director_msgs = self._build_director_messages(state)
            director_model = state.model_plan.get("director", "fast-router")
            collected = await _collect_stream(
                agent="director",
                model_alias=director_model,
                messages=director_msgs,
                temperature=0.6,
                max_tokens=1800,
                stream_as="outline_delta",
            )
            if collected.ctrl in ("PAUSE", "CANCEL"):
                return self._make_result(
                    "PAUSED" if collected.ctrl == "PAUSE" else "CANCELLED",
                    state,
                    total_in,
                    total_cached,
                    total_out,
                )
            if not collected.text.strip():
                if director_model != "writer-main":
                    await emit(
                        "thought_delta",
                        {"content": f"\n[大纲空输出保护] {director_model} 未输出有效大纲，自动切换至 writer-main 重拟\n"},
                        "director",
                    )
                    collected = await _collect_stream(
                        agent="director",
                        model_alias="writer-main",
                        messages=director_msgs,
                        temperature=0.6,
                        max_tokens=1800,
                        stream_as="outline_delta",
                    )
                    if collected.ctrl in ("PAUSE", "CANCEL"):
                        return self._make_result(
                            "PAUSED" if collected.ctrl == "PAUSE" else "CANCELLED",
                            state,
                            total_in,
                            total_cached,
                            total_out,
                        )
                if not collected.text.strip():
                    raise LlmUpstreamError(
                        "总编模型未生成有效大纲内容（可能因推理思考链耗尽输出配额或触发上游过滤），请重试或切换写作模型。",
                        retryable=True,
                        code="LLM_EMPTY_OUTLINE",
                    )

            state.outline_text = collected.text.strip()
            state.outline_beats = _extract_beats(state.outline_text)
            state.step_no += 1

            if state.require_outline_approval and not state.human_approved:
                await self._checkpoints.save(
                    run_id=state.run_id,
                    step_no=state.step_no,
                    node_name="DIRECTOR",
                    status="INTERRUPTED",
                    state=state,
                )
                interrupt_payload = {
                    "interrupt_type": "OUTLINE_APPROVAL",
                    "checkpoint_step": state.step_no,
                    "node": "DIRECTOR",
                    "route_intent": state.route_intent,
                    "recommended_skill": state.recommended_skill,
                    "outline_text": state.outline_text,
                    "beats": state.outline_beats,
                    "message": "总编已完成本章场景节拍大纲，请审阅/微调后点击「批准并开始执笔」或打回重拟。",
                }
                return MultiAgentResult(
                    status="INTERRUPTED",
                    accumulated_text=state.draft_text,
                    input_tokens=total_in,
                    cached_tokens=total_cached,
                    output_tokens=total_out,
                    current_node="DIRECTOR",
                    route_intent=state.route_intent,
                    revision_count=state.revision_count,
                    interrupt_type="OUTLINE_APPROVAL",
                    interrupt_payload=interrupt_payload,
                )

            await self._checkpoints.save(
                run_id=state.run_id,
                step_no=state.step_no,
                node_name="DIRECTOR",
                status="COMPLETED",
                state=state,
            )
            await emit(
                "agent_handoff",
                {
                    "from_agent": "director",
                    "to_agent": "lorekeeper",
                    "reason": "章节大纲规划完毕，移交设定管家核验设定与前文记忆",
                },
                "director",
            )
            state.current_node = "LOREKEEPER"

        # =====================================================================
        # NODE 2: LOREKEEPER (MCP Lore + Milvus Hybrid RAG + Structured Memory)
        # =====================================================================
        if state.current_node == "LOREKEEPER":
            ctrl = await check_control()
            if ctrl in ("PAUSE", "CANCEL"):
                return self._make_result("PAUSED" if ctrl == "PAUSE" else "CANCELLED", state, total_in, total_cached, total_out)

            lore_brief, citations = await self._run_lorekeeper(state, emit)
            state.lore_brief = lore_brief
            state.rag_citations = citations
            state.step_no += 1
            await self._checkpoints.save(
                run_id=state.run_id,
                step_no=state.step_no,
                node_name="LOREKEEPER",
                status="COMPLETED",
                state=state,
            )
            await emit(
                "agent_handoff",
                {
                    "from_agent": "lorekeeper",
                    "to_agent": "writer",
                    "reason": f"设定核验完成（命中 {len(citations)} 条知识库引用），移交执笔作家撰写正文",
                },
                "lorekeeper",
            )
            state.current_node = "WRITER"

        # =====================================================================
        # NODE 3 & 4: WRITER <-> CONTINUITY CRITIC (Reflection Loop, max 2)
        # =====================================================================
        while state.current_node in ("WRITER", "CRITIC"):
            if state.current_node == "WRITER":
                if state.revision_count > 0:
                    is_patch_mode = (
                        state.critic_revision_mode == "PARAGRAPH_PATCH"
                        and bool(state.critic_target_paragraphs)
                        and bool(state.draft_text.strip())
                    )
                    await emit(
                        "draft_reset",
                        {
                            "revision": state.revision_count,
                            "reason": (
                                f"审稿编辑建议局部润色第 {', '.join(f'P{p}' for p in state.critic_target_paragraphs)} 段"
                                f"（得分 {state.critic_score}/100），开始第 {state.revision_count} 次定点精修"
                                if is_patch_mode
                                else f"审稿编辑打回（得分 {state.critic_score}/100），开始第 {state.revision_count} 次返工重写"
                            ),
                        },
                        "writer",
                    )

                selected_skills = self._select_skills_for_beats(state)
                skill_sections: list[str] = []
                for idx_skill, spec in enumerate(selected_skills):
                    call_id = f"skill-{state.step_no}" if idx_skill == 0 else f"skill-{state.step_no}-sec"
                    role_label = "主写作技能包" if idx_skill == 0 else "辅助写作技能规范"
                    limit = 1800 if idx_skill == 0 else 900
                    skill_sections.append(f"【{role_label} · {spec.name}】\n{spec.body[:limit]}")
                    await emit(
                        "tool_call",
                        {
                            "call_id": call_id,
                            "tool": "load_writing_skill",
                            "source": "skill",
                            "arguments": {"skill_name": spec.name},
                        },
                        "writer",
                    )
                    await emit(
                        "tool_result",
                        {
                            "call_id": call_id,
                            "tool": "load_writing_skill",
                            "source": "skill",
                            "success": True,
                            "latency_ms": 1,
                            "summary": f"已挂载{role_label}: {spec.name}",
                        },
                        "writer",
                    )
                skill_body = "\n\n".join(skill_sections)

                writer_model = state.model_plan.get("writer", "writer-main")
                patch_applied = False
                if (
                    state.revision_count > 0
                    and state.critic_revision_mode == "PARAGRAPH_PATCH"
                    and state.critic_target_paragraphs
                    and state.draft_text.strip()
                ):
                    anchor_block = ""
                    if state.genre_code or state.genre:
                        anchor_block = GenreProfileRegistry.resolve(
                            state.genre_code, state.genre
                        ).format_style_anchor_block(state.style_anchors_text)
                    elif state.style_anchors_text.strip():
                        anchor_block = (
                            "【本书文风锚点】\n" + state.style_anchors_text.strip()[:1000]
                        )
                    prose_issues = scan_draft_prose(state.draft_text, state.genre_code, state.genre)
                    patch_msgs = build_paragraph_patch_messages(
                        book_title=state.book_title,
                        genre_code=state.genre_code,
                        genre=state.genre,
                        style_anchor_block=anchor_block,
                        draft_text=state.draft_text,
                        target_paragraphs=state.critic_target_paragraphs,
                        critic_issues=state.critic_issues,
                        critic_guidance=state.critic_guidance,
                        prose_report=format_prose_scan_report(prose_issues),
                    )
                    patch_collected = await _collect_stream(
                        agent="writer",
                        model_alias=writer_model,
                        messages=patch_msgs,
                        temperature=0.6,
                        max_tokens=2048,
                        response_format={"type": "json_object"},
                        stream_as="none",
                    )
                    if patch_collected.ctrl in ("PAUSE", "CANCEL"):
                        return self._make_result(
                            "PAUSED" if patch_collected.ctrl == "PAUSE" else "CANCELLED",
                            state,
                            total_in,
                            total_cached,
                            total_out,
                        )
                    patches = parse_paragraph_patches(patch_collected.text)
                    patched_text, applied_count = apply_paragraph_patches(
                        state.draft_text,
                        patches,
                        allowed_indices=set(state.critic_target_paragraphs),
                    )
                    if applied_count > 0:
                        patch_applied = True
                        state.draft_text = patched_text
                        await emit(
                            "thought_delta",
                            {"content": f"\n[段落级精修] 已保留其余段落原文，仅定点改写 {applied_count} 个段落。\n"},
                            "writer",
                        )
                        await emit("text_delta", {"content": patched_text}, "writer")

                if not patch_applied:
                    writer_msgs = self._build_writer_messages(state, skill_body)
                    collected = await _collect_stream(
                        agent="writer",
                        model_alias=writer_model,
                        messages=writer_msgs,
                        temperature=0.8 if state.revision_count == 0 else 0.65,
                        max_tokens=4096,
                        stream_as="text_delta",
                    )
                    if collected.ctrl in ("PAUSE", "CANCEL"):
                        state.draft_text = collected.text
                        return self._make_result(
                            "PAUSED" if collected.ctrl == "PAUSE" else "CANCELLED",
                            state,
                            total_in,
                            total_cached,
                            total_out,
                        )
                    if not collected.text.strip():
                        fallback_alias = "writer-main" if writer_model != "writer-main" else "fast-router"
                        await emit(
                            "thought_delta",
                            {
                                "content": (
                                    f"\n[正文空稿保护] {writer_model} 未生成正文"
                                    f"（finish_reason={collected.finish_reason or 'unknown'}），"
                                    f"自动切换至 {fallback_alias} 重新执笔\n"
                                )
                            },
                            "writer",
                        )
                        collected = await _collect_stream(
                            agent="writer",
                            model_alias=fallback_alias,
                            messages=writer_msgs,
                            temperature=0.75,
                            max_tokens=4096,
                            stream_as="text_delta",
                        )
                        if collected.ctrl in ("PAUSE", "CANCEL"):
                            state.draft_text = collected.text
                            return self._make_result(
                                "PAUSED" if collected.ctrl == "PAUSE" else "CANCELLED",
                                state,
                                total_in,
                                total_cached,
                                total_out,
                            )
                        if not collected.text.strip():
                            raise LlmUpstreamError(
                                "执笔模型未生成任何正文内容（可能因推理思考链耗尽输出配额或触发上游内容限制），"
                                "请重试或在「写作设置」切换为「默认主力模型」。",
                                retryable=True,
                                code="LLM_EMPTY_DRAFT",
                            )

                    state.draft_text = collected.text
                state.current_node = "CRITIC"
                state.step_no += 1
                await self._checkpoints.save(
                    run_id=state.run_id,
                    step_no=state.step_no,
                    node_name="WRITER",
                    status="COMPLETED",
                    state=state,
                )
                await emit(
                    "agent_handoff",
                    {
                        "from_agent": "writer",
                        "to_agent": "critic",
                        "reason": f"第 {state.revision_count + 1} 稿正文完成（{len(state.draft_text)} 字），移交审稿编辑核查设定一致性",
                    },
                    "writer",
                )
            if state.current_node == "CRITIC":
                critic_msgs = self._build_critic_messages(state)
                critic_model = state.model_plan.get("critic", "critic-reasoner")
                critic_models = [critic_model] if critic_model == "writer-main" else [critic_model, "writer-main"]
                for model in critic_models:
                    if model != critic_model:
                        await emit(
                            "thought_delta",
                            {"content": "\n上一次校对未能完成，正在重新核查。\n"},
                            "critic",
                        )
                    collected = await _collect_stream(
                        agent="critic",
                        model_alias=model,
                        messages=critic_msgs,
                        temperature=0.1,
                        max_tokens=2048,
                        response_format={"type": "json_object"},
                        stream_as="none",
                    )
                    if collected.ctrl in ("PAUSE", "CANCEL"):
                        return self._make_result(
                            "PAUSED" if collected.ctrl == "PAUSE" else "CANCELLED",
                            state,
                            total_in,
                            total_cached,
                            total_out,
                        )
                    critic_raw = collected.text
                    if _extract_critic_json_obj(critic_raw) is not None:
                        break
                    if _extract_critic_json_obj(collected.reasoning_text) is not None:
                        critic_raw = collected.reasoning_text
                        break

                parsed_review = _parse_critic_json(
                    critic_raw,
                    draft_text=state.draft_text,
                    finish_reason=collected.finish_reason,
                )
                if parsed_review.get("inconclusive") and state.draft_text.strip():
                    await emit(
                        "thought_delta",
                        {"content": "\n本次校对未能得出完整结论，已保留当前稿件。\n"},
                        "critic",
                    )
                    state.critic_score = 80
                    state.critic_passed = True
                    state.critic_issues = []
                    state.critic_guidance = ""
                    state.critic_revision_mode = "FULL_REWRITE"
                    state.critic_target_paragraphs = []
                else:
                    state.critic_score = int(parsed_review["score"])
                    state.critic_passed = bool(parsed_review["passed"])
                    state.critic_issues = list(parsed_review["issues"])
                    state.critic_guidance = str(parsed_review["revision_guidance"])
                    state.critic_revision_mode = str(parsed_review.get("revision_mode") or "FULL_REWRITE")
                    state.critic_target_paragraphs = list(parsed_review.get("target_paragraphs") or [])

                reviewed_revision = state.revision_count
                if not state.critic_passed and reviewed_revision < state.max_revisions:
                    state.revision_count += 1
                    state.current_node = "WRITER"
                else:
                    state.current_node = "DONE"
                state.step_no += 1
                await self._checkpoints.save(
                    run_id=state.run_id,
                    step_no=state.step_no,
                    node_name="CRITIC",
                    status="COMPLETED",
                    state=state,
                )
                await emit(
                    "critic_review",
                    {
                        "passed": state.critic_passed,
                        "score": state.critic_score,
                        "issues": state.critic_issues,
                        "revision_guidance": state.critic_guidance,
                        "revision_count": reviewed_revision,
                        "max_revisions": state.max_revisions,
                        **({"inconclusive": True} if parsed_review.get("inconclusive") else {}),
                    },
                    "critic",
                )

                if state.current_node == "WRITER":
                    await emit(
                        "agent_handoff",
                        {
                            "from_agent": "critic",
                            "to_agent": "writer",
                            "reason": (
                                f"审稿未通过（{state.critic_score}/100），打回执笔作家进行第 "
                                f"{state.revision_count}/{state.max_revisions} 次返工"
                            ),
                        },
                        "critic",
                    )

        return self._make_result("COMPLETED", state, total_in, total_cached, total_out)

    async def _hydrate_director_continuity(self, state: EditorialBlackboard) -> None:
        """
        Ensures DIRECTOR always sees the preceding chapter's ending and core story bible
        (characters + open foreshadowings) BEFORE planning the new chapter's beat sheet,
        preventing disconnected Chapter 2+ outlines.
        """
        if not state.owner_id or not state.book_id:
            return
        headers = {
            "X-Internal-Token": self._settings.internal_service_token,
            "X-Owner-Id": state.owner_id,
        }
        base = self._settings.biz_java_base_url.rstrip("/")
        async with httpx.AsyncClient(timeout=5.0) as client:
            if not state.previous_chapters_context.strip() and state.chapter_no and state.chapter_no > 1:
                try:
                    resp = await client.get(
                        f"{base}/internal/v1/books/{state.book_id}/lore/chapters/{state.chapter_no - 1}",
                        headers=headers,
                        params={"maxChars": 3200},
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        excerpt = str(data.get("excerpt") or "").strip()
                        if excerpt:
                            prev_title = str(data.get("title") or "")
                            state.previous_chapters_context = (
                                f"【上一章（第 {state.chapter_no - 1} 章《{prev_title}》）正文衔接】\n{excerpt}"
                            )
                except (httpx.HTTPError, ValueError, KeyError):
                    pass

            if not state.director_lore_brief.strip():
                try:
                    resp = await client.get(
                        f"{base}/internal/v1/books/{state.book_id}/lore/bible",
                        headers=headers,
                    )
                    if resp.status_code == 200:
                        bible = resp.json()
                        lines: list[str] = []
                        chars = bible.get("characters") or []
                        if chars:
                            char_items = [
                                f"- {c.get('name', '')}（{c.get('realmOrLevel') or c.get('roleType', '')}"
                                f"{'，位置：' + c['currentLocation'] if c.get('currentLocation') else ''}"
                                f"{'，持有：' + c['inventory'] if c.get('inventory') else ''}"
                                f"{'，状态：' + c['statusNotes'] if c.get('statusNotes') else ''}）"
                                for c in chars[:10]
                            ]
                            lines.append("主要人物：\n" + "\n".join(char_items))
                        clues = bible.get("openForeshadowings") or []
                        if clues:
                            clue_items = [
                                f"- {f.get('title', '')}：{str(f.get('description') or '')[:120]}"
                                for f in clues[:8]
                            ]
                            lines.append("未回收伏笔：\n" + "\n".join(clue_items))
                        if lines:
                            state.director_lore_brief = "\n".join(lines)[:1800]
                except (httpx.HTTPError, ValueError, KeyError):
                    pass

    def _select_skills_for_beats(self, state: EditorialBlackboard) -> list[SkillSpec]:
        selected: list[SkillSpec] = []
        primary: SkillSpec | None = None
        if state.recommended_skill:
            primary = self._skills.load_skill(state.recommended_skill)
            if primary is not None:
                selected.append(primary)

        beats = state.outline_beats or _extract_beats(state.outline_text)
        probe = "\n".join(part for part in (*beats, state.outline_text, state.instruction) if part).strip()
        if not probe:
            state.secondary_skill = None
            return selected

        candidates = self._skills.filter_for_genre(
            state.genre_code or None,
            state.sub_genre_tags or None,
        )
        best_secondary: SkillSpec | None = None
        best_score = 0
        for spec in candidates:
            if primary is not None and spec.name == primary.name:
                continue
            score = sum(1 for trig in spec.triggers if trig and trig in probe)
            if score > best_score:
                best_score = score
                best_secondary = spec

        if best_secondary is not None and best_score >= 1:
            state.secondary_skill = best_secondary.name
            selected.append(best_secondary)
        else:
            state.secondary_skill = None
        return selected

    async def _run_lorekeeper(
        self,
        state: EditorialBlackboard,
        emit: EmitWithAgentFn,
    ) -> tuple[str, list[dict[str, Any]]]:
        """Collects grounded facts from MCP Lore Server, beat-aware Dual-Channel RAG, and Structured Memory."""
        brief_parts: list[str] = []
        citations: list[dict[str, Any]] = []
        fact_queries, style_query = _build_lore_queries(state)

        # 1. MCP Novel Lore Bible (budgeted <= 1600 chars so RAG/memory are never starved)
        if self._enable_mcp and state.owner_id and state.book_id:
            await emit(
                "tool_call",
                {
                    "call_id": "lore-mcp-bible",
                    "tool": "novel-lore-mcp::read_bible_resource",
                    "source": "mcp",
                    "arguments": {"book_id": state.book_id},
                },
                "lorekeeper",
            )
            try:
                async with McpLoreClient(
                    biz_java_url=self._settings.biz_java_base_url,
                    internal_token=self._settings.internal_service_token,
                    owner_id=state.owner_id,
                    book_id=state.book_id,
                ) as mcp:
                    bible_text = await mcp.read_bible_resource()
                if bible_text.strip():
                    packed_bible, _ = _pack_lines_within_budget(
                        "【MCP 设定圣经】",
                        bible_text.strip().splitlines(),
                        budget=1600,
                    )
                    if packed_bible:
                        brief_parts.append(packed_bible)
                    else:
                        brief_parts.append(f"【MCP 设定圣经】\n{bible_text.strip()[:1600]}")
                await emit(
                    "tool_result",
                    {
                        "call_id": "lore-mcp-bible",
                        "tool": "novel-lore-mcp::read_bible_resource",
                        "source": "mcp",
                        "success": True,
                        "latency_ms": 50,
                        "summary": f"已加载作品设定圣经（{len(bible_text)} 字符）",
                    },
                    "lorekeeper",
                )
            except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                await emit(
                    "tool_result",
                    {
                        "call_id": "lore-mcp-bible",
                        "tool": "novel-lore-mcp::read_bible_resource",
                        "source": "mcp",
                        "success": False,
                        "latency_ms": 10,
                        "summary": f"MCP 设定库暂不可用: {str(exc)[:80]}",
                    },
                    "lorekeeper",
                )

        # 2. Milvus Dual-Channel Beat-Aware Hybrid RAG (Facts/Continuity + STYLE_REF)
        if self._rag is not None and state.owner_id and state.book_id and fact_queries:
            await emit(
                "tool_call",
                {
                    "call_id": "lore-rag-search",
                    "tool": "search_knowledge_base",
                    "source": "rag",
                    "arguments": {
                        "query": fact_queries[0][:120],
                        "queries": fact_queries,
                        "style_query": style_query,
                        "max_chapter_no": state.chapter_no,
                    },
                },
                "lorekeeper",
            )
            rag_started = time.perf_counter()
            try:
                merged_facts: dict[str, dict[str, Any]] = {}
                for fq in fact_queries:
                    res = await self._rag.search(
                        owner_id=state.owner_id,
                        book_id=state.book_id,
                        query=fq,
                        top_k=4,
                        max_chapter_no=state.chapter_no,
                        max_narrative_order=state.narrative_order,
                        precision_mode=state.precision_mode,
                        rewrite_query=False,
                    )
                    for hit in res.get("hits", []):
                        key = str(
                            hit.get("parent_chunk_id")
                            or f"{hit.get('document_id', '')}:{hit.get('scene_title', '')}"
                        )
                        prev = merged_facts.get(key)
                        if prev is None or float(hit.get("score", 0.0)) > float(prev.get("score", 0.0)):
                            merged_facts[key] = hit

                fact_hits = sorted(
                    merged_facts.values(),
                    key=lambda h: float(h.get("score", 0.0)),
                    reverse=True,
                )[:4]
                fact_keys = {
                    str(h.get("parent_chunk_id") or f"{h.get('document_id', '')}:{h.get('scene_title', '')}")
                    for h in fact_hits
                }

                style_hits: list[dict[str, Any]] = []
                if style_query:
                    style_res = await self._rag.search(
                        owner_id=state.owner_id,
                        book_id=state.book_id,
                        query=style_query,
                        top_k=2,
                        doc_type="STYLE_REF",
                        max_chapter_no=state.chapter_no,
                        max_narrative_order=state.narrative_order,
                        precision_mode=state.precision_mode,
                        rewrite_query=False,
                    )
                    for hit in style_res.get("hits", []):
                        key = str(
                            hit.get("parent_chunk_id")
                            or f"{hit.get('document_id', '')}:{hit.get('scene_title', '')}"
                        )
                        if key not in fact_keys:
                            style_hits.append(hit)
                    style_hits = style_hits[:2]

                scope_labels = {
                    "BOOK": "本书",
                    "USER": "作者私库",
                    "ASSIGNED": "定向资料",
                    "GLOBAL": "公共参考",
                }
                fact_lines = [
                    (
                        f"- [{scope_labels.get(str(h.get('scope', 'BOOK')).upper(), '本书')} · "
                        f"{h.get('document_title')} · Ch.{h.get('chapter_no', 0)}] "
                        + _extract_centered_excerpt(
                            str(h.get("parent_context", "")),
                            str(h.get("matched_snippet", "")),
                            max_chars=520,
                        )
                    )
                    for h in fact_hits
                ]
                fact_block, fact_injected = _pack_lines_within_budget(
                    "【多作用域混合检索参考（冲突优先级：本书 > 作者私库 > 定向资料 > 公共参考）】",
                    fact_lines,
                    budget=1800,
                )
                if fact_block:
                    brief_parts.append(fact_block)

                style_lines = [
                    (
                        f"- [{scope_labels.get(str(h.get('scope', 'GLOBAL')).upper(), '公共参考')} · "
                        f"{h.get('document_title')} · {h.get('scene_title', '')}] "
                        + _extract_centered_excerpt(
                            str(h.get("parent_context", "")),
                            str(h.get("matched_snippet", "")),
                            max_chars=420,
                        )
                    )
                    for h in style_hits
                ]
                style_block, style_injected = _pack_lines_within_budget(
                    "【场景技法与描写参考（STYLE_REF：仅借鉴节奏与感官落笔方式，严禁照抄剧情）】",
                    style_lines,
                    budget=900,
                )
                if style_block:
                    brief_parts.append(style_block)

                injected_hits = fact_hits[:fact_injected] + style_hits[:style_injected]
                citations = [
                    {
                        "document_id": str(h.get("document_id", "")),
                        "parent_chunk_id": str(h.get("parent_chunk_id", "")),
                        "document_title": str(h.get("document_title", "")),
                        "scene_title": str(h.get("scene_title", "")),
                        "chapter_no": int(h.get("chapter_no", 0) or 0),
                        "scope": str(h.get("scope", "BOOK")),
                        "doc_type": str(h.get("doc_type", "WORLDBOOK")),
                        "score": round(float(h.get("score", 0.0) or 0.0), 4),
                        "matched_snippet": str(h.get("matched_snippet", ""))[:240],
                        "excerpt": _extract_centered_excerpt(
                            str(h.get("parent_context", "")),
                            str(h.get("matched_snippet", "")),
                            max_chars=420,
                        ),
                    }
                    for h in injected_hits
                ]
                total_hits = len(fact_hits) + len(style_hits)
                rag_latency_ms = max(1, int((time.perf_counter() - rag_started) * 1000))
                await emit(
                    "tool_result",
                    {
                        "call_id": "lore-rag-search",
                        "tool": "search_knowledge_base",
                        "source": "rag",
                        "success": True,
                        "latency_ms": rag_latency_ms,
                        "hit_count": total_hits,
                        "injected_count": len(citations),
                        "citations": citations,
                        "summary": (
                            f"混合召回 {total_hits} 条（注入 {len(citations)} 条：事实/前文 {fact_injected} 条 + "
                            f"技法 {style_injected} 条，防剧透 <= 第{state.chapter_no or '∞'}章）"
                        ),
                    },
                    "lorekeeper",
                )
            except (httpx.HTTPError, RuntimeError, ValueError, OSError) as exc:
                rag_latency_ms = max(1, int((time.perf_counter() - rag_started) * 1000))
                await emit(
                    "tool_result",
                    {
                        "call_id": "lore-rag-search",
                        "tool": "search_knowledge_base",
                        "source": "rag",
                        "success": False,
                        "latency_ms": rag_latency_ms,
                        "summary": f"知识库检索降级跳过: {str(exc)[:80]}",
                    },
                    "lorekeeper",
                )

        # 3. Structured Long-Term Memory (Character relations + Timeline, independently budgeted)
        if state.owner_id and state.book_id:
            await emit(
                "tool_call",
                {
                    "call_id": "lore-structured-mem",
                    "tool": "get_structured_memory",
                    "source": "memory",
                    "arguments": {"max_chapter_no": state.chapter_no},
                },
                "lorekeeper",
            )
            try:
                url = f"{self._settings.biz_java_base_url.rstrip('/')}/internal/v1/rag/books/{state.book_id}/memory"
                params = {"maxChapterNo": state.chapter_no} if state.chapter_no is not None else {}
                async with httpx.AsyncClient(timeout=8.0) as client:
                    resp = await client.get(
                        url,
                        headers={
                            "X-Internal-Token": self._settings.internal_service_token,
                            "X-Owner-Id": state.owner_id,
                        },
                        params=params,
                    )
                    if resp.status_code == 200:
                        mem = resp.json()
                        selected_relations = self._prioritize_relations(state, mem, limit=12)
                        rel_lines = [
                            f"- {r['sourceCharacter']} -[{r['relationType']}]-> {r['targetCharacter']}: {r.get('description', '')}"
                            for r in selected_relations
                        ]
                        tl_lines = [
                            f"- 第{t['chapterNo']}章 {t['eventTitle']}: {t.get('summary', '')}"
                            for t in mem.get("timelineEvents", [])[-8:]
                        ]
                        rel_block, rel_injected = _pack_lines_within_budget("【人物关系网】", rel_lines, budget=900)
                        tl_block, tl_injected = _pack_lines_within_budget("【前文事件时间线】", tl_lines, budget=650)
                        if rel_block:
                            brief_parts.append(rel_block)
                        if tl_block:
                            brief_parts.append(tl_block)
                        await emit(
                            "tool_result",
                            {
                                "call_id": "lore-structured-mem",
                                "tool": "get_structured_memory",
                                "source": "memory",
                                "success": True,
                                "latency_ms": 20,
                                "summary": f"已加载 {rel_injected} 条关系、{tl_injected} 条时间线记忆",
                                "hit_relation_ids": [str(r["id"]) for r in selected_relations if r.get("id")],
                            },
                            "lorekeeper",
                        )
            except (httpx.HTTPError, KeyError, ValueError) as exc:
                await emit(
                    "tool_result",
                    {
                        "call_id": "lore-structured-mem",
                        "tool": "get_structured_memory",
                        "source": "memory",
                        "success": False,
                        "latency_ms": 10,
                        "summary": f"结构化记忆查询跳过: {str(exc)[:80]}",
                    },
                    "lorekeeper",
                )

        return "\n\n".join(brief_parts) if brief_parts else "（本书暂未录入额外设定或历史记忆）", citations

    @staticmethod
    def _split_names(raw: Any) -> list[str]:
        if raw is None:
            return []
        if isinstance(raw, (list, tuple, set)):
            items = [str(x) for x in raw]
        else:
            items = re.split(r"[,，、;；]+", str(raw))
        seen: set[str] = set()
        result: list[str] = []
        for item in items:
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
        return result

    @staticmethod
    def _safe_int(value: Any) -> int:
        if value is None or isinstance(value, bool):
            return 0
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _prioritize_relations(
        cls,
        state: EditorialBlackboard,
        mem: dict[str, Any],
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        """
        Rank structured relations for Lorekeeper injection:
          1. Focus-character endpoint hits (POV + foreshadowing cast + previous chapter cast) DESC
          2. Recency (`narrativeOrder` / `sinceChapterNo`) DESC
          3. Source authority (`AUTHOR` > `AI_EXTRACTED`) DESC
          4. Original order ASC
        """
        relations = [r for r in (mem.get("relations") or []) if isinstance(r, dict)]
        if not relations or limit <= 0:
            return []

        alias_to_canonical: dict[str, str] = {}
        known_names: list[str] = []
        for ch in mem.get("characters") or []:
            if not isinstance(ch, dict):
                continue
            name = str(ch.get("name") or "").strip()
            if not name:
                continue
            alias_to_canonical[name] = name
            known_names.append(name)
            for alias in cls._split_names(ch.get("aliases")):
                alias_to_canonical.setdefault(alias, name)
                known_names.append(alias)

        for rel in relations:
            for field in ("sourceCharacter", "targetCharacter"):
                endpoint = str(rel.get(field) or "").strip()
                if endpoint and endpoint not in alias_to_canonical:
                    alias_to_canonical[endpoint] = endpoint
                    known_names.append(endpoint)

        def canonical(name: str) -> str:
            cleaned = name.strip()
            return alias_to_canonical.get(cleaned, cleaned)

        focus_canonical: set[str] = set()

        # 1. POV character
        for name in cls._split_names(state.pov_character):
            focus_canonical.add(canonical(name))

        # 2. Foreshadowing involved characters (active/open clues + clues referenced in writer pack)
        active_clue_statuses = {"OPEN", "PLANTED", "HINTED", "TRIGGERED", "PLANNED"}
        writer_pack = state.foreshadowing_writer_pack or ""
        for clue in mem.get("foreshadowings") or []:
            if not isinstance(clue, dict):
                continue
            status = str(clue.get("status") or "OPEN").strip().upper()
            code = str(clue.get("code") or "").strip()
            title = str(clue.get("title") or "").strip()
            referenced_in_pack = bool(
                writer_pack
                and ((code and code in writer_pack) or (title and title in writer_pack))
            )
            if status in active_clue_statuses or referenced_in_pack:
                for name in cls._split_names(clue.get("involvedCharacters")):
                    focus_canonical.add(canonical(name))

        # 3. Previous chapter involved characters (from recent timeline events + text contexts)
        timeline_events = [t for t in (mem.get("timelineEvents") or []) if isinstance(t, dict)]
        if timeline_events:
            target_prev_ch = (state.chapter_no - 1) if (state.chapter_no and state.chapter_no > 1) else None
            prev_events = (
                [t for t in timeline_events if cls._safe_int(t.get("chapterNo")) == target_prev_ch]
                if target_prev_ch is not None
                else []
            )
            if not prev_events:
                latest_ch = max(cls._safe_int(t.get("chapterNo")) for t in timeline_events)
                if latest_ch > 0:
                    prev_events = [t for t in timeline_events if cls._safe_int(t.get("chapterNo")) == latest_ch]
            for ev in prev_events:
                for name in cls._split_names(ev.get("involvedCharacters")):
                    focus_canonical.add(canonical(name))

        probe_text = "\n".join(
            part
            for part in (
                state.pov_character,
                state.foreshadowing_writer_pack,
                state.previous_chapters_context[-1600:] if state.previous_chapters_context else "",
                state.active_state_brief,
                state.outline_text,
                state.instruction,
            )
            if part
        )
        if probe_text:
            for candidate in set(known_names):
                if len(candidate) >= 2 and candidate in probe_text:
                    focus_canonical.add(canonical(candidate))

        def sort_key(item: tuple[int, dict[str, Any]]) -> tuple[int, int, int, int, int]:
            idx, rel = item
            src = canonical(str(rel.get("sourceCharacter") or ""))
            dst = canonical(str(rel.get("targetCharacter") or ""))
            focus_hits = int(src in focus_canonical) + int(dst in focus_canonical)
            raw_order = cls._safe_int(rel.get("narrativeOrder"))
            since_ch = cls._safe_int(rel.get("sinceChapterNo"))
            effective_order = raw_order if raw_order > 0 else since_ch * 1000
            source = str(rel.get("source") or "AUTHOR").strip().upper()
            source_priority = 1 if source == "AUTHOR" else 0
            return (-focus_hits, -effective_order, -since_ch, -source_priority, idx)

        ranked = [rel for _, rel in sorted(enumerate(relations), key=sort_key)]
        return ranked[:limit]

    @staticmethod
    def _build_director_messages(state: EditorialBlackboard) -> list[dict[str, str]]:
        sys_prompt = (
            "你是 FoliarcStudio 编辑部的【Director 总编/剧情规划师】。\n"
            "请为当前小说章节设计一份清晰、可执行、充满张力的【场景节拍大纲（Beat Sheet）】。\n"
            "输出要求：\n"
            "1. 使用 3~4 条编号列表（1. 2. 3. 4.），每条写明【场景地点】【核心冲突/转折】【人物动机】【伏笔或结尾钩子】。\n"
            "2. 跨章连贯性是首要铁律：如果提供了【前文章节承接】，第 1 个节拍必须直接紧接上一章结尾的时间、地点、人物状态与未解悬念，沿用前文已出场的人物与冲突，严禁另起炉灶或重新开篇。\n"
            "3. 不写正文，只输出精炼可编辑的大纲（300~500 字）。"
        )
        user_parts = [f"作品：《{state.book_title}》"]
        if state.genre or state.genre_code:
            profile = GenreProfileRegistry.resolve(state.genre_code, state.genre)
            genre_desc = state.genre or profile.display_name
            if state.sub_genre_tags.strip():
                genre_desc = f"{genre_desc}（标签：{state.sub_genre_tags.strip()}）"
            user_parts.append(f"题材：{genre_desc}")
            user_parts.append(profile.format_director_pattern_block())
        if state.story_charter.strip():
            user_parts.append(f"【作品故事宪章（L0 静态底座）】\n{state.story_charter.strip()[:1200]}")
        elif state.synopsis:
            user_parts.append(f"简介：{state.synopsis}")
        if state.chapter_no or state.chapter_title:
            user_parts.append(f"目标章节：第 {state.chapter_no or '?'} 章 {state.chapter_title}")
        if state.rolling_summary_context.strip():
            user_parts.append(f"【前文阶段脉络与近期章摘（L2）】\n{state.rolling_summary_context.strip()[:4200]}")
        if state.active_state_brief.strip():
            user_parts.append(f"【当前活跃人物与待回收伏笔（L3）】\n{state.active_state_brief.strip()[:1800]}")
        elif state.director_lore_brief.strip():
            user_parts.append(f"【作品核心设定与伏笔】\n{state.director_lore_brief.strip()}")
        if state.pov_character.strip():
            user_parts.append(
                f"【本章指定叙事视角（POV）】{state.pov_character.strip()}（安排场景节拍时须严格遵守该角色的认知边界，严禁读心术）"
            )
        if state.foreshadowing_writer_pack.strip():
            user_parts.append(
                "【本章强制伏笔导演包（最高优先级：必须为每条 PLANT/HINT/PAYOFF 分配明确场景节拍；PLANT 须遵守冰山原则自然藏入动作/物件，严禁暴露隐藏底牌）】\n"
                + state.foreshadowing_writer_pack.strip()[:2200]
            )
        if state.previous_chapters_context.strip():
            user_parts.append(
                f"【前文章节承接（L1 热窗口，必须紧密衔接上一章结尾，严禁脱节）】\n{state.previous_chapters_context.strip()[-2800:]}"
            )
        if state.chapter_context.strip():
            user_parts.append(f"【当前章节已有正文尾部】\n{state.chapter_context[-2500:]}")
        user_parts.append(
            f"【作者指令】\n{state.instruction or '请紧承上一章结尾自然推进本章节冲突，延续已出场人物线索并设计结尾钩子'}"
        )
        if state.human_feedback:
            user_parts.append(f"【作者针对上一版大纲的打回修改意见（务必落实）】\n{state.human_feedback}")
        return [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": "\n\n".join(user_parts)},
        ]

    @staticmethod
    def _build_writer_messages(state: EditorialBlackboard, skill_body: str) -> list[dict[str, str]]:
        static_prefix = [
            "你是 FoliarcStudio 编辑部的【Writer 执笔作家】。",
            "请严格按照总编拟定并经作者批准的【章节大纲】、【前文章节承接】与设定管家提供的【设定核验简报】撰写高质量中文小说正文。",
            "跨章连贯铁律：必须紧接上一章的结尾场景、时间线、人物状态、对话余韵与未解悬念自然展开，禁止另起炉灶、凭空切换无关场景或重复介绍前文已交代的背景。",
            "参考资料冲突优先级：本书已写正文与本书设定（BOOK） > 作者个人资料库（USER） > 平台定向资料（ASSIGNED） > 平台公共资料（GLOBAL）。发生冲突时一律以本书原创设定为准。",
            "伏笔与视角铁律：严格执行【本章伏笔导演包】中的埋入/照应/启用指令；对标有【严禁提前点破真相】的潜伏伏笔只写表面现象绝不挑破底牌；严格遵守 POV 视角边界，绝不允许当前视角角色凭空知晓【幕后客观事实】。",
            "严禁出现人设 OOC、战力境界矛盾、时间线错乱或“吃书”现象；直接输出小说正文，不要输出任何大纲标题或元说明。",
        ]
        if state.book_title:
            static_prefix.append(f"当前作品：《{state.book_title}》（{state.genre or '长篇小说'}）")
        anchor_block = ""
        if state.genre_code or state.genre:
            profile = GenreProfileRegistry.resolve(state.genre_code, state.genre)
            static_prefix.append(profile.format_writer_guard_block())
            if state.sub_genre_tags.strip():
                static_prefix.append(f"【作品细分标签】{state.sub_genre_tags.strip()}")
            anchor_block = profile.format_style_anchor_block(state.style_anchors_text)
        elif state.style_anchors_text.strip():
            anchor_block = (
                "【本书文风锚点（L0 静态风格参考：请模仿句式长短、白描密度、对话节奏与用词克制度，严禁照抄剧情）】\n"
                + state.style_anchors_text.strip()[:1000]
            )
        # L0 Static Charter pinned in immutable System Prefix to maximize KV Cache hits
        if state.story_charter.strip():
            static_prefix.append(f"【作品故事宪章（L0 静态底座）】\n{state.story_charter.strip()[:1200]}")
        elif state.synopsis:
            static_prefix.append(f"【故事简介】\n{state.synopsis}")
        if anchor_block:
            static_prefix.append(anchor_block)
        if skill_body:
            static_prefix.append(f"【已挂载专项写作技能规范】\n{skill_body[:2800]}")

        user_parts = [
            f"【作者批准的章节节拍大纲】\n{state.outline_text}",
            f"【设定管家核验简报（L4 强约束）】\n{state.lore_brief[:5800]}",
        ]
        if state.rolling_summary_context.strip():
            user_parts.append(f"【前文阶段脉络与近期章摘（L2）】\n{state.rolling_summary_context.strip()[:4200]}")
        if state.active_state_brief.strip():
            user_parts.append(f"【当前活跃人物状态与待回收伏笔（L3）】\n{state.active_state_brief.strip()[:1800]}")
        if state.pov_character.strip():
            user_parts.append(
                f"【本章叙事视角（POV）】{state.pov_character.strip()}（仅可描写该角色亲见/亲闻/已知的信息，严禁越权读心）"
            )
        if state.foreshadowing_writer_pack.strip():
            user_parts.append(
                f"【本章伏笔导演包（只含允许落笔信息，严禁提前泄底）】\n{state.foreshadowing_writer_pack.strip()[:2400]}"
            )
        if state.previous_chapters_context.strip():
            user_parts.append(
                f"【上一章及前文衔接（L1 热窗口，必须紧接其结尾展开，严禁割裂）】\n{state.previous_chapters_context.strip()[-2800:]}"
            )
        if state.chapter_context.strip():
            user_parts.append(f"【当前章节已有正文尾部】\n{state.chapter_context[-2000:]}")
        if state.instruction.strip():
            user_parts.append(f"【作者补充要求】\n{state.instruction.strip()}")
        if state.revision_count > 0 and state.critic_guidance:
            prose_report = format_prose_scan_report(
                scan_draft_prose(state.draft_text, state.genre_code, state.genre)
            )
            draft_view = (
                state.draft_text
                if len(state.draft_text) <= 4200
                else state.draft_text[:2800] + "\n...(中段略)...\n" + state.draft_text[-1400:]
            )
            revision_block = (
                f"【审稿编辑打回返工意见（第 {state.revision_count} 次重写，务必逐条修复）】\n"
                f"上稿得分：{state.critic_score}/100\n"
                f"问题清单：{'; '.join(state.critic_issues)}\n"
                f"修改建议：{state.critic_guidance}\n"
            )
            if prose_report:
                revision_block += f"语言预检提醒：\n{prose_report}\n"
            revision_block += f"\n【上一稿待修订正文】\n{draft_view}"
            user_parts.append(revision_block)
        return [
            {"role": "system", "content": "\n\n".join(static_prefix)},
            {"role": "user", "content": "\n\n".join(user_parts)},
        ]

    @staticmethod
    def _build_critic_messages(state: EditorialBlackboard) -> list[dict[str, str]]:
        genre_rubric = ""
        if state.genre_code or state.genre:
            profile = GenreProfileRegistry.resolve(state.genre_code, state.genre)
            genre_rubric = "\n" + profile.format_critic_rubric_block() + "\n"
        sys_prompt = (
            "你是 FoliarcStudio 编辑部的【ContinuityCritic 审稿与一致性审查编辑】。\n"
            "请对照【批准大纲】、【作品故事宪章】、【当前活跃状态】、【上一章结尾参考】与【设定核验简报】，严格审阅【执笔作家草稿】是否存在：\n"
            "1. 人物 OOC（性格/称谓/立场崩塌）\n"
            "2. 设定、能力/规则、持有物品或地点时间线矛盾（吃书）\n"
            "3. 遗漏大纲核心节拍、文风出戏或触犯本题材禁用套话\n"
            "4. 跨章衔接断层：若提供了【上一章结尾参考】，本章必须自然承接上一章末尾的剧情、人物状态与悬念；若另起炉灶、与上一章关联薄弱或重复前文，必须扣分并打回重写\n"
            "5. 伏笔导演与防剧透红线：检查本章指定的 PLANT 是否自然埋入、PAYOFF 是否与当年埋设原文零矛盾，以及是否存在把【严禁提前点破真相】的潜伏底牌意外剧透的严重失误\n"
            "6. 死亡墓碑与视角红线：检查是否出现已亡角色无故复活，或当前 POV 视角角色凭空知晓【幕后客观事实】（读心术/视角越权）\n"
            + genre_rubric
            + '请仅输出严格 JSON 对象：{"passed": true/false, "score": 0-100, "issues": ["问题1"], "revision_guidance": "具体修改指令"}'
            + '\n若仅存在局部语言套话、直白情绪播报或句式重复（无情节/设定/OOC/衔接硬伤），可额外返回 "revision_mode": "PARAGRAPH_PATCH", "target_paragraphs": [段落号]（最多 3 个自然段），触发段落级定点精修；存在情节/设定/衔接硬伤时默认整章重写（"revision_mode": "FULL_REWRITE"）。'
            + "\n评分 >= 78 且无硬伤时 passed 为 true；否则 passed 为 false 并给出可执行修改意见。"
            + "\n思考过程请简明扼要，不要在思考中重复大段抄写大纲，务必输出完整合法 JSON。"
        )
        user_sections = [
            f"【批准大纲】\n{state.outline_text[:1500]}",
        ]
        if state.story_charter.strip():
            user_sections.append(f"【作品故事宪章】\n{state.story_charter.strip()[:800]}")
        if state.active_state_brief.strip():
            user_sections.append(f"【当前活跃状态与伏笔】\n{state.active_state_brief.strip()[:1500]}")
        if state.foreshadowing_critic_pack.strip():
            user_sections.append(
                f"【伏笔导演与隐藏底牌核验包（含潜伏真相防提前剧透审查 + 当年原文锚点）】\n{state.foreshadowing_critic_pack.strip()[:2400]}"
            )
        if state.critic_guard_brief.strip():
            user_sections.append(
                f"【连续性硬红线（已亡角色墓碑 / POV 视角约束）】\n{state.critic_guard_brief.strip()[:1000]}"
            )
        if state.previous_chapters_context.strip():
            user_sections.append(f"【上一章结尾参考】\n{state.previous_chapters_context.strip()[-1800:]}")
        user_sections.append(f"【设定核验简报】\n{state.lore_brief[:4000]}")
        prose_issues = scan_draft_prose(state.draft_text, state.genre_code, state.genre)
        if prose_issues:
            user_sections.append(
                "【全文确定性语言与套话预检（覆盖全稿自然段 [P1]..[PN]）】\n"
                + format_prose_scan_report(prose_issues)
            )
        draft_for_critic = (
            state.draft_text
            if len(state.draft_text) <= 4800
            else state.draft_text[:3200] + "\n...(中段略，全文套话预检已覆盖全稿)...\n" + state.draft_text[-1500:]
        )
        user_sections.append(f"【待审稿正文（第 {state.revision_count + 1} 稿）】\n{draft_for_critic}")
        return [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": "\n\n".join(user_sections)},
        ]

    @staticmethod
    def _make_result(
        status: Literal["COMPLETED", "PAUSED", "CANCELLED", "INTERRUPTED"],
        state: EditorialBlackboard,
        in_tok: int,
        cached_tok: int,
        out_tok: int,
    ) -> MultiAgentResult:
        return MultiAgentResult(
            status=status,
            accumulated_text=state.draft_text,
            input_tokens=in_tok,
            cached_tokens=cached_tok,
            output_tokens=out_tok,
            current_node=state.current_node,
            route_intent=state.route_intent,
            revision_count=state.revision_count,
        )


def _build_lore_queries(state: EditorialBlackboard) -> tuple[list[str], str]:
    """Build beat-aware continuity/fact queries and a dedicated STYLE_REF craft query."""
    beats = state.outline_beats or _extract_beats(state.outline_text)
    prev_tail = state.previous_chapters_context.strip()[-180:] if state.previous_chapters_context else ""

    fact_queries: list[str] = []
    if len(beats) >= 3:
        q1 = " ".join(
            p for p in (state.chapter_title, state.instruction[:120], *beats[:2], prev_tail) if p
        ).strip()
        q2 = " ".join(p for p in (state.chapter_title, *beats[2:6]) if p).strip()
        if q1:
            fact_queries.append(q1[:240])
        if q2 and q2[:240] != (fact_queries[0] if fact_queries else ""):
            fact_queries.append(q2[:240])
    else:
        combined = " ".join(
            p for p in (state.chapter_title, state.instruction, *beats, state.outline_text[:240], prev_tail) if p
        ).strip()
        if combined:
            fact_queries.append(combined[:260])

    genre_hint = ""
    if state.genre_code or state.genre:
        genre_hint = GenreProfileRegistry.resolve(state.genre_code, state.genre).short_name
    beat_hint = " ".join(beats[:3]) if beats else state.outline_text[:140]
    style_query = " ".join(
        p for p in (genre_hint, state.sub_genre_tags, beat_hint, state.instruction[:80]) if p
    ).strip()[:180]
    return fact_queries, style_query


def _extract_centered_excerpt(parent_text: str, snippet: str, max_chars: int = 520) -> str:
    """Slice parent chunk around the matched snippet so relevant context isn't clipped at head."""
    text = parent_text.strip()
    if len(text) <= max_chars:
        return text
    anchor = snippet.strip()[:36]
    if anchor:
        pos = text.find(anchor)
        if pos >= 0:
            half = max_chars // 2
            start = max(0, pos - half)
            end = min(len(text), start + max_chars)
            if end - start < max_chars:
                start = max(0, end - max_chars)
            body = text[start:end].strip()
            if start > 0:
                body = "…" + body
            if end < len(text):
                body = body + "…"
            return body
    return text[:max_chars].rstrip() + "…"


def _pack_lines_within_budget(header: str, lines: list[str], budget: int) -> tuple[str, int]:
    """Pack complete lines under a character budget without breaking items mid-sentence."""
    if not lines or budget <= len(header) + 2:
        return "", 0
    kept: list[str] = []
    used = len(header) + 1
    for line in lines:
        clean = line.strip()
        if not clean:
            continue
        cost = len(clean) + 1
        if kept and used + cost > budget:
            break
        if not kept and used + cost > budget:
            avail = max(40, budget - used - 1)
            kept.append(clean[:avail].rstrip() + "…")
            break
        kept.append(clean)
        used += cost
    if not kept:
        return "", 0
    return header + "\n" + "\n".join(kept), len(kept)


def _extract_beats(outline_text: str) -> list[str]:
    beats: list[str] = []
    for raw in outline_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line[0].isdigit() or line.startswith(("-", "*", "•", "第")):
            beats.append(line.lstrip("-*• ").strip())
    return beats[:8] if beats else ([outline_text[:200]] if outline_text.strip() else [])


def _split_critic_summary(text: str) -> tuple[str, str]:
    """Some providers put the verdict in reasoning. Hold possible JSON across chunks."""
    visible: list[str] = []
    while match := re.search(r'{\s*(?:"|$)', text):
        visible.append(text[:match.start()])
        text = text[match.start():]
        try:
            obj, end = json.JSONDecoder(strict=False).raw_decode(text)
        except ValueError:
            return "".join(visible), text
        if not {"passed", "score", "issues", "revision_guidance"}.intersection(obj):
            visible.append(text[:end])
        text = text[end:]
    return "".join(visible) + text, ""


def _extract_critic_json_obj(raw: str) -> dict[str, Any] | None:
    if not raw or not raw.strip():
        return None
    decoder = json.JSONDecoder(strict=False)
    candidates: list[dict[str, Any]] = []

    # 1. Try fenced ```json ... ``` blocks first
    fence_pos = 0
    while True:
        f_start = raw.find("```", fence_pos)
        if f_start < 0:
            break
        nl = raw.find("\n", f_start)
        if nl < 0:
            break
        f_end = raw.find("```", nl + 1)
        if f_end < 0:
            break
        block = raw[nl + 1 : f_end].strip()
        if block.startswith("{"):
            try:
                obj, _ = decoder.raw_decode(block)
                if isinstance(obj, dict):
                    candidates.append(obj)
            except (ValueError, TypeError, json.JSONDecodeError):
                pass
        fence_pos = f_end + 3

    # 2. Scan all JSON object candidates from every '{'
    idx = 0
    while True:
        brace = raw.find("{", idx)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(raw, brace)
            if isinstance(obj, dict):
                candidates.append(obj)
                idx = max(brace + 1, end)
                continue
        except (ValueError, TypeError, json.JSONDecodeError):
            pass
        idx = brace + 1

    # Prefer a dict that explicitly contains critic review keys
    for obj in reversed(candidates):
        if "passed" in obj or "score" in obj or "issues" in obj:
            return obj
    return None


def _parse_critic_json(
    raw: str,
    *,
    draft_text: str | None = None,
    finish_reason: str | None = None,
) -> dict[str, Any]:
    if draft_text is not None and not draft_text.strip():
        return {
            "passed": False,
            "score": 0,
            "issues": ["待审稿正文为空，无法通过连贯性审查"],
            "revision_guidance": "请严格按照批准大纲撰写完整的小说正文内容。",
        }

    obj = _extract_critic_json_obj(raw)
    if obj is not None:
        score = max(0, min(100, int(obj.get("score", 82))))
        passed = bool(obj.get("passed", score >= 78))
        issues = [str(x).strip() for x in (obj.get("issues") or []) if str(x).strip()]
        guidance = str(obj.get("revision_guidance") or "").strip()
        raw_targets = obj.get("target_paragraphs") or []
        targets: list[int] = []
        if isinstance(raw_targets, list):
            for t in raw_targets:
                if isinstance(t, bool):
                    continue
                try:
                    val = int(t)
                except (TypeError, ValueError):
                    continue
                if val >= 1 and val not in targets:
                    targets.append(val)
        targets = targets[:3]
        raw_mode = str(obj.get("revision_mode") or "").strip().upper()
        revision_mode = "PARAGRAPH_PATCH" if (raw_mode == "PARAGRAPH_PATCH" and targets) else "FULL_REWRITE"
        return {
            "passed": passed,
            "score": score,
            "issues": issues[:6],
            "revision_guidance": guidance,
            "revision_mode": revision_mode,
            "target_paragraphs": targets,
        }

    issue = (
        "校对内容被截断，未完成连贯性核查"
        if finish_reason == "length"
        else "未收到完整的校对结论"
    )
    return {
        "passed": False,
        "score": 50,
        "issues": [issue],
        "revision_guidance": "请对照批准大纲与前文设定重新核查并完善正文。",
        "inconclusive": True,
    }
