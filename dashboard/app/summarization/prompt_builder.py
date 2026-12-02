from __future__ import annotations

from app.core.timezone import format_period_local, Period
from app.summarization.context_builder import (
    ContextBundle,
    format_message_block,
    format_media_brief,
)
from app.summarization.prompt_templates import (
    CHUNK_PROMPT_TEMPLATE,
    CORRECTION_PROMPT_TEMPLATE,
    DEFAULT_GROUP_PROMPT,
)


def _list_or_none(items: list[str], empty_text: str = "无") -> str:
    return "、".join(items) if items else empty_text


def build_final_prompt(bundle: ContextBundle) -> str:
    period = Period(bundle.period_start, bundle.period_end)
    previous = bundle.previous_summary.strip() or "（无，首次总结或上一周期没有总结）"
    previous_messages = (
        format_message_block(bundle.previous_messages)
        if bundle.previous_messages
        else "（无）"
    )
    chunk_text = (
        "\n\n".join(
            f"【第{i + 1}段摘要】\n{summary}"
            for i, summary in enumerate(bundle.chunk_summaries)
        )
        or "（本周期未分块）"
    )
    current_messages = (
        format_message_block(bundle.messages) if bundle.messages else "（本周期没有消息）"
    )
    if bundle.chunk_summaries:
        current_messages = (
            "（本周期消息较多，已按每 1000 条分块总结。"
            "请基于上方【本周期分块摘要】生成最终总结，不要重复罗列原始消息。）"
        )
    prompt = bundle.prompt_content.strip() or DEFAULT_GROUP_PROMPT
    return f"""{prompt}

================ 本次总结数据 ================
【群名称】{bundle.group_name}
【时间范围】{format_period_local(period)}（北京时间）
【关注分类】{_list_or_none(bundle.categories)}
【关键词】{_list_or_none(bundle.keywords)}
【自然语言关注规则】
{chr(10).join(f"- {rule}" for rule in bundle.rules) if bundle.rules else "（无）"}

【上一周期总结】
{previous}

【上上周期最后50条消息】
{previous_messages}

【本周期分块摘要】
{chunk_text}

【本周期消息（按时间升序）】
{current_messages}
================ 数据结束 ================

请严格按照系统提示中的三个段落标记输出：
【短总结】
【长总结】
【我关注的事情】（合法 JSON 数组）
"""


def build_chunk_prompt(
    *,
    group_name: str,
    chunk_index: int,
    chunk_total: int,
    messages: list[object],
    categories: list[str],
    keywords: list[str],
    rules: list[str],
) -> str:
    return CHUNK_PROMPT_TEMPLATE.format(
        group_name=group_name,
        chunk_index=chunk_index,
        chunk_total=chunk_total,
        categories=_list_or_none(categories),
        keywords=_list_or_none(keywords),
        rules="\n".join(f"- {rule}" for rule in rules) if rules else "（无）",
        messages=format_message_block(messages),
    )


def build_correction_prompt(
    *,
    reason: str,
    original_prompt: str,
    previous_output: str,
    max_chars: int,
) -> str:
    return CORRECTION_PROMPT_TEMPLATE.format(
        reason=reason,
        max_chars=max_chars,
        original_prompt=original_prompt,
        previous_output=previous_output,
    )


def media_brief_text(media_info: dict[str, object] | None) -> str:
    return format_media_brief(media_info)
