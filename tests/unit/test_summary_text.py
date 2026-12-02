from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from app.summarization.context_builder import ContextBundle
from app.summarization.prompt_builder import build_chunk_prompt, build_final_prompt
from app.summarization.prompt_parser import parse_summary
from app.summarization.summary_validator import (
    finalize_after_correction,
    truncate_at_boundary,
    validate_summary,
)
from tests.support import beijing


def _message(index: int, text: str = "消息") -> SimpleNamespace:
    return SimpleNamespace(
        id=index,
        message_time=beijing(2026, 10, 3, 10, 0) + timedelta(minutes=index),
        sender_id="20001",
        sender_name="张三",
        text_content=text,
        is_recalled=False,
    )


def test_parse_complete_summary():
    text = """前言可以忽略
【短总结】
本周期讨论了项目。
【长总结】
第一段。
第二段。
【我关注的事情】
[
  {"category": "项目", "title": "接口", "content": "完成联调", "importance": "高", "source_message_ids": ["1"]},
  {"category": "报名", "title": "截止", "content": "周五", "importance": "low"}
]
"""
    parsed = parse_summary(text)
    assert parsed.short_summary == "本周期讨论了项目。"
    assert "第一段" in parsed.long_summary
    assert parsed.missing_sections == []
    assert parsed.focus_points[0]["importance"] == "high"
    assert parsed.focus_points[0]["source_message_ids"] == ["1"]
    assert parsed.focus_points[1]["importance"] == "low"


def test_parse_missing_sections_is_reported():
    parsed = parse_summary("【短总结】\n只有短总结")
    assert parsed.missing_sections == ["【长总结】", "【我关注的事情】"]
    assert parsed.long_summary == ""


def test_parse_focus_json_inside_code_fence():
    text = """【短总结】短
【长总结】长
【我关注的事情】
```json
[{"category": "活动", "title": "报名", "content": "开始报名", "importance": "medium"}]
```
"""
    parsed = parse_summary(text)
    assert len(parsed.focus_points) == 1
    assert parsed.focus_points[0]["category"] == "活动"


def test_parse_focus_line_style():
    text = """【短总结】短
【长总结】长
【我关注的事情】
- 分类：考试；标题：高数测验；说明：下周三；重要程度：高
"""
    parsed = parse_summary(text)
    assert parsed.focus_points[0]["category"] == "考试"
    assert parsed.focus_points[0]["title"] == "高数测验"
    assert parsed.focus_points[0]["importance"] == "high"


def test_parse_focus_pipe_style_and_empty_marker():
    pipe = """【短总结】短
【长总结】长
【我关注的事情】
项目 | 联调 | 已完成 | 中
"""
    parsed = parse_summary(pipe)
    assert parsed.focus_points[0]["title"] == "联调"
    assert parsed.focus_points[0]["importance"] == "medium"

    empty = parse_summary("【短总结】短\n【长总结】长\n【我关注的事情】\n[]")
    assert empty.focus_points == []
    assert empty.focus_parse_failed is False


def test_unparseable_focus_section_is_flagged():
    parsed = parse_summary("【短总结】短\n【长总结】长\n【我关注的事情】\n   \n  ")
    assert parsed.focus_parse_failed is True
    assert "关注事项格式无法解析，已保留为空列表" in parsed.warnings


def test_valid_summary_passes_validation():
    parsed = parse_summary(
        """【短总结】短总结
【长总结】长总结
【我关注的事情】
[{"category": "项目", "title": "A", "content": "B", "importance": "high"}]
"""
    )
    result = validate_summary(parsed, max_long_chars=3000)
    assert result.valid is True
    assert result.summary is not None
    assert result.summary.short_summary == "短总结"


def test_missing_section_requires_correction():
    parsed = parse_summary("【短总结】短总结")
    result = validate_summary(parsed)
    assert result.valid is False
    assert result.needs_correction is True
    assert "缺少必要段落" in result.correction_reason


def test_long_summary_over_limit_requires_correction():
    parsed = parse_summary(
        "【短总结】短\n【长总结】" + "长" * 3001 + "\n【我关注的事情】\n[]"
    )
    result = validate_summary(parsed, max_long_chars=3000)
    assert result.valid is False
    assert "超过 3000 字" in result.correction_reason


def test_short_summary_over_twice_target_only_warns():
    parsed = parse_summary(
        "【短总结】" + "短" * 250 + "\n【长总结】长\n【我关注的事情】\n[]"
    )
    result = validate_summary(parsed, short_target_chars=100)
    assert result.valid is True
    assert result.summary is not None
    assert any("短总结长度" in warning for warning in result.summary.warnings)


def test_finalize_after_correction_truncates_at_safe_boundary():
    parsed = parse_summary(
        "【短总结】短\n【长总结】" + ("内容。" * 1200) + "\n【我关注的事情】\n[]"
    )
    finalized = finalize_after_correction(parsed, max_long_chars=3000)
    assert finalized is not None
    assert len(finalized.long_summary) <= 3000
    assert finalized.truncated is True
    assert any("安全截断" in warning for warning in finalized.warnings)


def test_finalize_after_correction_rejects_empty_sections():
    parsed = parse_summary("【短总结】\n【长总结】长\n【我关注的事情】\n[]")
    assert finalize_after_correction(parsed) is None


def test_truncate_at_boundary_keeps_short_text():
    assert truncate_at_boundary("短文本", 10) == ("短文本", False)
    text = "甲" * 100 + "。" + "乙" * 100
    truncated, changed = truncate_at_boundary(text, 150)
    assert changed is True
    assert truncated.endswith("。")
    assert len(truncated) <= 150


def test_final_prompt_contains_full_context_in_order():
    bundle = ContextBundle(
        group_name="测试群",
        period_start=beijing(2026, 10, 3, 10, 0),
        period_end=beijing(2026, 10, 3, 11, 0),
        messages=[_message(1, "原始本周期消息XYZ")],
        previous_summary="上一周期总结",
        previous_messages=[_message(2, "上上周期消息")],
        categories=["项目", "报名"],
        keywords=["截止", "联调"],
        rules=["忽略闲聊"],
        prompt_content="自定义群 Prompt",
        prompt_version_id=3,
        chunk_summaries=["第一段摘要", "第二段摘要"],
    )
    prompt = build_final_prompt(bundle)
    assert prompt.startswith("自定义群 Prompt")
    assert "测试群" in prompt
    assert "2026-10-03 10:00-10:59" in prompt
    assert "项目、报名" in prompt
    assert "截止、联调" in prompt
    assert "- 忽略闲聊" in prompt
    assert "上一周期总结" in prompt
    assert "上上周期消息" in prompt
    assert "【第1段摘要】\n第一段摘要" in prompt
    assert "【第2段摘要】\n第二段摘要" in prompt
    # Chunked runs must not dump thousands of raw messages into the final prompt.
    assert "原始本周期消息XYZ" not in prompt


def test_final_prompt_includes_raw_messages_when_not_chunked():
    bundle = ContextBundle(
        group_name="测试群",
        period_start=beijing(2026, 10, 3, 10, 0),
        period_end=beijing(2026, 10, 3, 11, 0),
        messages=[_message(1, "原始消息内容")],
        previous_summary="",
        previous_messages=[],
        categories=[],
        keywords=[],
        rules=[],
        prompt_content="",
        prompt_version_id=None,
    )
    prompt = build_final_prompt(bundle)
    assert "原始消息内容" in prompt
    assert "【第1段摘要】" not in prompt
    assert "（无，首次总结或上一周期没有总结）" in prompt


def test_chunk_prompt_contains_chunk_index_and_messages():
    prompt = build_chunk_prompt(
        group_name="测试群",
        chunk_index=2,
        chunk_total=4,
        messages=[_message(1, "分块消息")],
        categories=["项目"],
        keywords=["联调"],
        rules=["忽略闲聊"],
    )
    assert "第 2/4 段" in prompt
    assert "分块消息" in prompt
    assert "项目" in prompt
    assert "联调" in prompt
    assert "忽略闲聊" in prompt
