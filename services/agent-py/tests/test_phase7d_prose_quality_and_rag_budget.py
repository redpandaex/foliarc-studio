from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, Self

import httpx
import pytest

from foliarc_agent.agent.genre_profiles import GenreProfileRegistry
from foliarc_agent.agent.multi_agent import (
    EditorialBlackboard,
    EditorialTeamOrchestrator,
    InMemoryCheckpointStore,
)
from foliarc_agent.agent.prompts import PromptRegistry
from foliarc_agent.agent.prose_polish import scan_draft_prose
from foliarc_agent.agent.router import FallbackStreamClient, IntentAndModelRouter
from foliarc_agent.agent.skills import SkillRegistry
from foliarc_agent.config import Settings
from foliarc_agent.streaming.llm_client import LlmStreamChunk, build_novel_messages


class _ScriptedStreamClient:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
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
                "response_format": response_format,
            }
        )
        text = self._responses.pop(0)
        yield LlmStreamChunk(content_delta=text, input_tokens=100, cached_tokens=50, output_tokens=80)


class _StubRagRetriever:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def search(
        self,
        *,
        owner_id: str,
        book_id: str,
        query: str,
        top_k: int = 5,
        max_chapter_no: int | None = None,
        max_narrative_order: int | None = None,
        precision_mode: str = "AUTO",
        doc_type: str | None = None,
        rewrite_query: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "query": query,
                "top_k": top_k,
                "doc_type": doc_type,
                "max_chapter_no": max_chapter_no,
                "max_narrative_order": max_narrative_order,
            }
        )
        if doc_type == "STYLE_REF":
            return {
                "hits": [
                    {
                        "parent_chunk_id": "style-p1",
                        "document_id": "doc-style-1",
                        "document_title": "反套话描写词典",
                        "doc_type": "STYLE_REF",
                        "chapter_no": 0,
                        "scene_title": "谈判对峙潜台词",
                        "score": 0.91,
                        "matched_snippet": "合上文件夹推回桌面",
                        "parent_context": "前导说明。" + ("铺垫" * 180) + "核心技法：合上文件夹推回桌面，让对白停在数字上。" + ("尾注" * 100),
                        "scope": "GLOBAL",
                    }
                ]
            }
        if "第四节拍" in query or "第三节拍" in query:
            return {
                "hits": [
                    {
                        "parent_chunk_id": "fact-p2",
                        "document_id": "doc-fact-2",
                        "document_title": "公司法实务参考",
                        "doc_type": "WORLDBOOK",
                        "chapter_no": 0,
                        "scene_title": "股权回购条款",
                        "score": 0.94,
                        "matched_snippet": "回购触发条件须书面通知",
                        "parent_context": ("前文条款" * 160) + "关键法条：回购触发条件须书面通知并经董事会决议。" + ("附则" * 100),
                        "scope": "GLOBAL",
                    }
                ]
            }
        return {
            "hits": [
                {
                    "parent_chunk_id": "fact-p1",
                    "document_id": "doc-book-1",
                    "document_title": "设定集",
                    "doc_type": "WORLDBOOK",
                    "chapter_no": 4,
                    "scene_title": "三季度对赌协议",
                    "score": 0.96,
                    "matched_snippet": "顾总签字日期在十月初",
                    "parent_context": "背景材料：顾总签字日期在十月初，实际汇款延迟五日。",
                    "scope": "BOOK",
                }
            ]
        }


@pytest.mark.asyncio
async def test_default_style_anchors_injected_for_all_genres_and_overridden_by_author() -> None:
    settings = Settings(llm_api_key="", embedding_api_key="")
    registry = PromptRegistry(settings)
    profiles = GenreProfileRegistry.list_all()
    assert len(profiles) == 6

    for profile in profiles:
        assert profile.default_style_anchor.strip()

        rendered = await registry.render_writer_system(
            action="CONTINUE",
            book_title="测试书目",
            genre=profile.display_name,
            synopsis="测试简介",
            skill_catalog="",
            genre_code=profile.code,
            style_anchors_text="",
        )
        assert "本题材默认文风正例" in rendered.system_prompt

        direct_msgs = build_novel_messages(
            action="CONTINUE",
            book_title="测试书目",
            genre=profile.display_name,
            synopsis=None,
            chapter_title="第一章",
            chapter_context="",
            instruction="继续",
            genre_code=profile.code,
            style_anchors_text="",
        )
        assert "本题材默认文风正例" in direct_msgs[0]["content"]

        board = EditorialBlackboard(
            run_id="run-anchor-default",
            book_title="测试书目",
            genre=profile.display_name,
            genre_code=profile.code,
            outline_text="1. 场景一",
        )
        writer_msgs = EditorialTeamOrchestrator._build_writer_messages(board, "")
        assert "本题材默认文风正例" in writer_msgs[0]["content"]

        author_anchor = "作者自定义黄金文风锚点：窗外雨声细密，茶盏凉透了也不见人来。"
        rendered_custom = await registry.render_writer_system(
            action="CONTINUE",
            book_title="测试书目",
            genre=profile.display_name,
            synopsis="测试简介",
            skill_catalog="",
            genre_code=profile.code,
            style_anchors_text=author_anchor,
        )
        assert author_anchor in rendered_custom.system_prompt
        assert "本题材默认文风正例" not in rendered_custom.system_prompt


@pytest.mark.asyncio
async def test_budgeted_lorekeeper_dual_channel_rag_and_no_3000_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    large_bible = "\n".join(f"- 角色{i}：重要设定条目与背景说明文本内容。" for i in range(1, 120))
    assert len(large_bible) > 2400

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload
            self.status_code = 200

        def json(self) -> dict[str, Any]:
            return self._payload

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def get(self, url: str, *args: Any, **kwargs: Any) -> _FakeResp:
            if "/lore/bible" in url:
                return _FakeResp(
                    {
                        "synopsis": large_bible,
                        "characters": [{"name": "许明远", "roleType": "PROTAGONIST", "statusNotes": "冷静克制"}],
                        "openForeshadowings": [],
                    }
                )
            return _FakeResp(
                {
                    "characters": [{"name": "许明远", "aliases": ""}],
                    "foreshadowings": [],
                    "timelineEvents": [
                        {"chapterNo": 4, "eventTitle": "董事会交锋", "summary": "双方约定三日内复核条款"}
                    ],
                    "relations": [
                        {
                            "id": "rel-1",
                            "sourceCharacter": "许明远",
                            "targetCharacter": "王总",
                            "relationType": "合作对赌",
                            "description": "围绕三季度交割谈判",
                            "sinceChapterNo": 4,
                            "source": "AUTHOR",
                        }
                    ],
                }
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    rag = _StubRagRetriever()
    settings = Settings(llm_api_key="", embedding_api_key="")
    orchestrator = EditorialTeamOrchestrator(
        settings=settings,
        llm_client=FallbackStreamClient(_ScriptedStreamClient([])),  # type: ignore[arg-type]
        router=IntentAndModelRouter(settings=settings),
        checkpoint_store=InMemoryCheckpointStore(),
        skill_registry=SkillRegistry(),
        rag_retriever=rag,  # type: ignore[arg-type]
        enable_mcp=False,
    )

    board = EditorialBlackboard(
        run_id="run-7d-rag",
        owner_id="owner-1",
        book_id="book-1",
        chapter_no=5,
        genre="都市 / 现实",
        genre_code="URBAN_REALISM",
        chapter_title="第五章 补充协议",
        instruction="写一场会议室对赌谈判",
        outline_beats=[
            "1. 第一节拍：会议室开场寒暄",
            "2. 第二节拍：试探顾总十月初签字口风",
            "3. 第三节拍：亮出股权回购触发条件",
            "4. 第四节拍：保留尾声余韵收尾",
        ],
    )

    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(ev_type: str, payload: dict[str, Any], _agent: str = "lorekeeper") -> str:
        events.append((ev_type, payload))
        return f"ev-{len(events)}"

    # Include a mocked large MCP section alongside RAG & structured memory by verifying budget behavior directly
    brief, citations = await orchestrator._run_lorekeeper(board, emit)
    board.lore_brief = "【MCP 设定圣经】\n" + large_bible[:1550] + "\n\n" + brief

    # Beat 3/4 query + STYLE_REF channel both ran
    assert any("第三节拍" in c["query"] or "第四节拍" in c["query"] for c in rag.calls)
    assert any(c["doc_type"] == "STYLE_REF" for c in rag.calls)

    # Centered excerpt keeps matched_snippet even when near end of parent_context
    assert "回购触发条件须书面通知" in brief
    assert "合上文件夹推回桌面" in brief
    assert "【人物关系网】" in brief
    assert "【前文事件时间线】" in brief
    assert len(citations) == 3

    # Writer sees full budgeted brief past 3000 chars
    writer_msgs = EditorialTeamOrchestrator._build_writer_messages(board, "")
    writer_user = writer_msgs[1]["content"]
    assert "【人物关系网】" in writer_user
    assert "【前文事件时间线】" in writer_user
    assert "合上文件夹推回桌面" in writer_user

    rag_results = [p for t, p in events if t == "tool_result" and p.get("call_id") == "lore-rag-search"]
    assert rag_results[0]["hit_count"] == 3
    assert rag_results[0]["injected_count"] == 3


def test_post_approval_dual_skill_selection_respects_genre() -> None:
    settings = Settings(llm_api_key="", embedding_api_key="")
    orchestrator = EditorialTeamOrchestrator(
        settings=settings,
        llm_client=FallbackStreamClient(_ScriptedStreamClient([])),  # type: ignore[arg-type]
        router=IntentAndModelRouter(settings=settings),
        checkpoint_store=InMemoryCheckpointStore(),
        skill_registry=SkillRegistry(),
        enable_mcp=False,
    )
    board = EditorialBlackboard(
        run_id="run-7d-skills",
        genre="都市 / 现实",
        genre_code="URBAN_REALISM",
        recommended_skill="urban-tension",
        outline_beats=[
            "1. 会议室对峙，双方言不由衷、潜台词暗流涌动",
            "2. 对方试探底线并抛出会谈条件",
        ],
        instruction="主角在会议室与对手打斗交锋前先礼貌对峙",
    )
    skills = orchestrator._select_skills_for_beats(board)
    names = [s.name for s in skills]
    assert names == ["urban-tension", "dialogue-subtext"]
    assert board.secondary_skill == "dialogue-subtext"
    # combat-scene is disallowed in URBAN_REALISM even though "打斗" appeared in instruction
    assert "combat-scene" not in names


def test_prose_scanner_covers_full_draft_exempts_quotes_and_flags_opener_repeat() -> None:
    filler = "".join(f"第{i}刻，晨雾沿着青石台阶缓慢散开，屋檐水滴落在铜盆里。\n\n" for i in range(190))
    assert len(filler) > 4500
    draft = (
        filler
        + "“你放心，空气仿佛凝固这句话只是台词里的调侃。”陈安说道。\n\n"
        + "林远站起身，他没有回头。\n\n"
        + "林远走过走廊，脚步停在门前。\n\n"
        + "林远推开门，屋里的空气仿佛凝固，他眼神骤冷地看向来人。"
    )
    assert len(draft) > 4800

    issues = scan_draft_prose(draft, genre_code="CLASSICAL_HISTORICAL")
    snippets = [i.snippet for i in issues]
    categories = [i.category for i in issues]

    # Quote-exempted line should NOT trigger AI_CLICHE on the dialogue paragraph
    p_quote = 191
    assert not any(i.paragraph_index == p_quote and i.category == "AI_CLICHE" for i in issues)

    # Tail paragraph past 4500 chars MUST still be scanned and flagged
    assert "空气仿佛凝固" in snippets
    assert "眼神骤冷" in snippets
    assert "OPENER_REPEAT" in categories
    assert any(i.paragraph_index == 194 and i.category == "OPENER_REPEAT" for i in issues)


@pytest.mark.asyncio
async def test_critic_paragraph_patch_preserves_untouched_paragraphs() -> None:
    settings = Settings(llm_api_key="", embedding_api_key="")
    draft_1 = (
        "窗外的雨点敲在铁皮雨棚上，许明远把茶杯往桌沿推开半寸。\n\n"
        "屋里的空气仿佛凝固，王总嘴角勾起一抹不易察觉的弧度，眼神骤冷地盯着合同。\n\n"
        "许明远合上钢笔帽，把附页推过去：“三条补充条款，今天下班前签完。”"
    )
    patch_json = (
        '{"patches": [{"paragraph_index": 2, "replacement": '
        '"屋里静得只剩空调出风口的低鸣。王总把合同翻回首页，钢笔在指节间转了半圈，才慢条斯理开口。"}]}'
    )
    fake = _ScriptedStreamClient(
        [
            "1. 雨夜会面\n2. 条款博弈\n3. 落笔收尾",
            draft_1,
            '{"passed": false, "score": 74, "issues": ["[P2] 存在 AI 套话"], "revision_guidance": "改写第 2 段去套话", "revision_mode": "PARAGRAPH_PATCH", "target_paragraphs": [2]}',
            patch_json,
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
        max_revisions=2,
    )

    async def emit(_ev: str, _payload: dict[str, Any], _agent: str = "writer") -> str:
        return "ev"

    async def check_ctrl() -> None:
        return None

    res = await orchestrator.run(
        initial_state=EditorialBlackboard(
            run_id="run-7d-patch",
            book_title="交割日",
            genre="都市 / 现实",
            genre_code="URBAN_REALISM",
            instruction="写一场克制的合同谈判",
            require_outline_approval=False,
        ),
        emit=emit,
        control_event=asyncio.Event(),
        check_control=check_ctrl,
    )
    assert res.status == "COMPLETED"
    assert res.revision_count == 1
    paras = res.accumulated_text.split("\n\n")
    assert len(paras) == 3
    # Untouched paragraphs preserved byte-for-byte
    assert paras[0] == "窗外的雨点敲在铁皮雨棚上，许明远把茶杯往桌沿推开半寸。"
    assert paras[2] == "许明远合上钢笔帽，把附页推过去：“三条补充条款，今天下班前签完。”"
    # Target paragraph upgraded cleanly
    assert "空气仿佛凝固" not in paras[1]
    assert "钢笔在指节间转了半圈" in paras[1]
