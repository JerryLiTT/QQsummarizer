from __future__ import annotations

from app.senders.qq.qq_renderer import render_qq_summary, split_qq_message


def test_qq_summary_contains_short_focus_and_media():
    text = render_qq_summary(
        group_name="测试群",
        short_summary="本周期完成了接口联调。",
        focus_points=[
            {
                "category": "项目",
                "title": "接口",
                "content": "完成联调",
                "importance": "high",
            },
            {
                "category": "报名",
                "title": "截止",
                "content": "周五",
                "importance": "medium",
            },
        ],
        media_info={
            "images": [{"sender_id": "1", "sender_name": "张三", "count": 2}],
            "videos": [],
            "files": [{"sender_name": "张三", "name": "a.pdf", "size_bytes": 2048}],
        },
    )
    assert "【群聊：测试群】" in text
    assert "本周期完成了接口联调。" in text
    assert "【项目】" in text
    assert "！ 接口：完成联调" in text
    assert "• 截止：周五" in text
    assert "图片 2 张，视频 0 个，文件 1 个" in text
    # QQ output never includes the long summary.
    assert "【长总结】" not in text


def test_short_message_is_not_split():
    assert split_qq_message("短消息", 1500) == ["短消息"]


def test_long_message_is_split_with_part_numbers():
    text = "\n\n".join(f"第{i}段" + "内容" * 120 for i in range(10))
    parts = split_qq_message(text, 500)
    assert len(parts) > 1
    assert all(len(part) <= 500 for part in parts)
    assert parts[0].endswith(f"(1/{len(parts)})")
    assert parts[-1].endswith(f"({len(parts)}/{len(parts)})")
    for part in parts:
        assert part.strip()


def test_single_paragraph_longer_than_limit_is_hard_split():
    parts = split_qq_message("字" * 2600, 500)
    assert len(parts) >= 6
    assert all(len(part) <= 500 for part in parts)


def test_minimum_limit_is_enforced():
    parts = split_qq_message("字" * 500, 10)
    assert all(len(part) <= 100 for part in parts)
