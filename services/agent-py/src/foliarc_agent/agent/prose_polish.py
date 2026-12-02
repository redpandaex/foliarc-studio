from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from foliarc_agent.agent.genre_profiles import GenreProfileRegistry

_QUOTE_SPAN_RE = re.compile(r"“[^”\n]*”|「[^」\n]*」|『[^』\n]*』|\"[^\"\n]*\"")

_UNIVERSAL_AI_CLICHES: tuple[tuple[str, str], ...] = (
    ("空气仿佛凝固", "改用人物停顿动作、环境声响或物体交互体现僵局"),
    ("嘴角勾起一抹", "改用具体的微动作（抬眼、合上茶盖、指节叩桌）替代脸谱化微笑"),
    ("不易察觉的弧度", "删去抽象修饰，直接写说话语气与手部/视线落点"),
    ("眼神骤冷", "改用视线移开、停下手头动作或简短反问表现态度转冷"),
    ("深吸一口气", "改为具体呼吸、停顿或稳住手头物件的动作，勿高频重复"),
    ("一股难以言喻", "具体写出气味、温度、胃部反应或环境反常，不要概括情绪"),
    ("倒吸一口凉气", "改用退半步、手指收紧或物件脱手等真实生理反应"),
    ("一切才刚刚开始", "改为交代当前仍未解决的具体风险或下一步行动"),
    ("不由自主地", "删去多余副词，直接写出身体先于理智做出的动作"),
    ("心头猛地一震", "用耳鸣、动作漏拍、茶水晃出等外化细节替代直白心里震动"),
    ("瞳孔骤缩", "改写视线聚焦的对象、光影反差或瞬间定住的动作"),
    ("仿佛时间静止", "改为具体听觉或微小物理变化（如水滴声、秒针声、烟灰坠落）"),
)

_GENRE_TABOO_RULES: dict[str, tuple[tuple[str, str], ...]] = {
    "CLASSICAL_HISTORICAL": (
        ("降维打击", "替换为符合时代的势压、礼法或权衡措辞"),
        ("底层逻辑", "替换为事理、祖制、利害或章程"),
        ("情绪价值", "删去现代网络词，通过待遇、礼数和言语分寸体现"),
        ("破防", "改为失态、变色、拂袖或话头打结"),
        ("概率", "改为成算、几分把握或料想"),
        ("方案", "改为方略、条陈、章程或计较"),
        ("逻辑", "改为条理、情理、脉络或前后照应"),
    ),
    "XIANXIA_FANTASY": (
        ("降维打击", "改写境界差距带来的灵压、气机或出招后果"),
        ("赋能", "替换为灌注、温养、催动或加持"),
        ("闭环", "替换为首尾相衔、阵势圆满或因果相扣"),
        ("拉满", "改写具体灵力极限、经脉胀痛或法器鸣颤"),
        ("恐怖如斯", "通过旁观者收手、退步或法器异动体现威势"),
    ),
    "HORROR_SUPERNATURAL": (
        ("令人毛骨悚然", "严禁直白播报恐惧，改为感官微异常（温度、气味、多出的影子或脚步声）"),
        ("寒意直窜天灵盖", "替换为颈后起风、皮肤发紧、手指僵住或灯影慢半拍"),
        ("感到无比恐惧", "删去情绪标签，改为角色下意识反锁门、数台阶或吞咽动作"),
        ("害怕极了", "通过失手碰落物件、声线发哑或刻意避开视线体现"),
    ),
    "URBAN_REALISM": (
        ("天凉王破", "改为合规商业施压、账期收紧、股权或合同条款博弈"),
        ("歪嘴一笑", "改为合上文件、推回名片或放慢语速核对条款"),
    ),
}

_DIALOGUE_LEAD_CHARS = frozenset({"“", "「", "『", '"', "—", "-"})


@dataclass(frozen=True, slots=True)
class ProseIssue:
    paragraph_index: int  # 1-based index across split_paragraphs()
    category: str  # "AI_CLICHE" | "GENRE_TABOO" | "OPENER_REPEAT"
    snippet: str
    suggestion: str


def split_paragraphs(draft_text: str) -> list[str]:
    """Split draft into non-empty ordered paragraphs while preserving natural structure."""
    normalized = draft_text.replace("\r\n", "\n").strip()
    if not normalized:
        return []
    if "\n\n" in normalized:
        parts = [p.strip() for p in re.split(r"\n{2,}", normalized) if p.strip()]
        if len(parts) > 1:
            return parts
    return [p.strip() for p in normalized.splitlines() if p.strip()]


def strip_dialogue_quotes(text: str) -> str:
    """Mask spoken dialogue inside quotes so character catchphrases are exempted from narration cliché scans."""
    return _QUOTE_SPAN_RE.sub(" ", text)


def _narration_opener_key(paragraph: str) -> str | None:
    stripped = paragraph.lstrip()
    if not stripped or stripped[0] in _DIALOGUE_LEAD_CHARS:
        return None
    head = stripped[:2]
    if head.startswith(("他", "她", "它")):
        return stripped[0]
    if re.match(r"^[\u4e00-\u9fff]{2}", head):
        return head
    return None


def scan_draft_prose(
    draft_text: str,
    genre_code: str = "",
    genre: str | None = None,
) -> list[ProseIssue]:
    """
    Deterministic full-draft prose scanner covering EVERY paragraph [P1]..[PN]:
    1. Universal AI clichés in narration (dialogue inside quotes exempted)
    2. Genre-specific forbidden buzzwords / emotion-telling clichés
    3. Consecutive-paragraph opener repetition (3+ adjacent narration paragraphs)
    """
    paragraphs = split_paragraphs(draft_text)
    if not paragraphs:
        return []

    resolved_code = GenreProfileRegistry.resolve(genre_code, genre).code if (genre_code or genre) else ""
    taboo_rules = _GENRE_TABOO_RULES.get(resolved_code, ())
    issues: list[ProseIssue] = []

    opener_streak_key: str | None = None
    opener_streak_len = 0

    for idx, para in enumerate(paragraphs, start=1):
        narration = strip_dialogue_quotes(para)

        for phrase, fix in _UNIVERSAL_AI_CLICHES:
            if phrase in narration:
                issues.append(
                    ProseIssue(
                        paragraph_index=idx,
                        category="AI_CLICHE",
                        snippet=phrase,
                        suggestion=fix,
                    )
                )

        for phrase, fix in taboo_rules:
            if phrase in narration:
                issues.append(
                    ProseIssue(
                        paragraph_index=idx,
                        category="GENRE_TABOO",
                        snippet=phrase,
                        suggestion=fix,
                    )
                )

        opener = _narration_opener_key(para)
        if opener is not None and opener == opener_streak_key:
            opener_streak_len += 1
            if opener_streak_len >= 3:
                issues.append(
                    ProseIssue(
                        paragraph_index=idx,
                        category="OPENER_REPEAT",
                        snippet=para[:16],
                        suggestion=f"连续多段均以「{opener}」起首，改用环境细节、动作切入或对话开头变化节奏",
                    )
                )
        else:
            opener_streak_key = opener
            opener_streak_len = 1 if opener is not None else 0

    return issues


def format_prose_scan_report(issues: list[ProseIssue], max_items: int = 8) -> str:
    if not issues:
        return ""
    lines = [
        f"- [P{item.paragraph_index}] [{item.category}] 命中「{item.snippet}」→ {item.suggestion}"
        for item in issues[:max_items]
    ]
    if len(issues) > max_items:
        lines.append(f"- （其余 {len(issues) - max_items} 处同类提示已省略）")
    return "\n".join(lines)


def build_paragraph_patch_messages(
    *,
    book_title: str,
    genre_code: str,
    genre: str | None,
    style_anchor_block: str,
    draft_text: str,
    target_paragraphs: list[int],
    critic_issues: list[str],
    critic_guidance: str,
    prose_report: str = "",
) -> list[dict[str, str]]:
    """Build a surgical paragraph-level polishing prompt preserving untouched paragraphs verbatim."""
    paragraphs = split_paragraphs(draft_text)
    targets = sorted({p for p in target_paragraphs if 1 <= p <= len(paragraphs)})[:3]

    context_indices: set[int] = set()
    for t in targets:
        if t - 1 >= 1:
            context_indices.add(t - 1)
        context_indices.add(t)
        if t + 1 <= len(paragraphs):
            context_indices.add(t + 1)

    excerpt_lines: list[str] = []
    for idx in sorted(context_indices):
        tag = "【待改目标段】" if idx in targets else "（相邻上下文，勿改）"
        excerpt_lines.append(f"[P{idx}] {tag}\n{paragraphs[idx - 1]}")

    sys_parts = [
        "你是 FoliarcStudio 编辑部的【定点文笔精修编辑】。",
        "当前稿件主线剧情与设定已合格，只需对指定的【待改目标段】做手术刀式润色，去除 AI 套话、直白情绪播报或重复句式。",
        "铁律：严禁改动剧情走向、人物立场、物品归属与未指定段落；严禁输出任何解释性文字。",
        '仅输出严格 JSON：{"patches": [{"paragraph_index": 段落整数编号, "replacement": "改写后的整段小说正文"}]}',
    ]
    if genre_code or genre:
        profile = GenreProfileRegistry.resolve(genre_code, genre)
        sys_parts.append(profile.format_writer_guard_block())
    if style_anchor_block.strip():
        sys_parts.append(style_anchor_block.strip())

    user_parts = [
        f"作品：《{book_title or '未命名'}》",
        f"待精修段落编号：{', '.join(f'P{t}' for t in targets)}",
    ]
    if critic_issues:
        user_parts.append("审稿问题：\n" + "\n".join(f"- {x}" for x in critic_issues))
    if critic_guidance.strip():
        user_parts.append(f"修改方向：{critic_guidance.strip()}")
    if prose_report.strip():
        user_parts.append(f"确定性语言预检：\n{prose_report.strip()}")
    user_parts.append("相关段落上下文：\n" + "\n\n".join(excerpt_lines))

    return [
        {"role": "system", "content": "\n\n".join(sys_parts)},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]


def parse_paragraph_patches(raw: str) -> list[dict[str, Any]]:
    if not raw or not raw.strip():
        return []
    decoder = json.JSONDecoder(strict=False)
    candidates: list[dict[str, Any]] = []

    idx = 0
    while True:
        brace = raw.find("{", idx)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(raw, brace)
            if isinstance(obj, dict) and isinstance(obj.get("patches"), list):
                candidates.append(obj)
                idx = max(brace + 1, end)
                continue
        except (ValueError, TypeError, json.JSONDecodeError):
            pass
        idx = brace + 1

    if not candidates:
        return []
    raw_patches = candidates[-1].get("patches") or []
    return [p for p in raw_patches if isinstance(p, dict)]


def apply_paragraph_patches(
    draft_text: str,
    patches: list[dict[str, Any]],
    *,
    allowed_indices: set[int] | None = None,
) -> tuple[str, int]:
    """Apply validated paragraph replacements without touching any non-target paragraphs."""
    paragraphs = split_paragraphs(draft_text)
    if not paragraphs or not patches:
        return draft_text, 0

    separator = "\n\n" if "\n\n" in draft_text.replace("\r\n", "\n") else "\n"
    updated = list(paragraphs)
    applied = 0

    for item in patches:
        raw_idx = item.get("paragraph_index")
        if isinstance(raw_idx, bool):
            continue
        try:
            p_idx = int(raw_idx)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if p_idx < 1 or p_idx > len(updated):
            continue
        if allowed_indices is not None and p_idx not in allowed_indices:
            continue
        replacement = str(item.get("replacement") or "").strip()
        if not replacement or replacement == updated[p_idx - 1]:
            continue
        updated[p_idx - 1] = replacement
        applied += 1

    if applied == 0:
        return draft_text, 0
    return separator.join(updated), applied
