from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.summarization.prompt_parser import ParsedSummary


@dataclass
class ValidatedSummary:
    short_summary: str
    long_summary: str
    focus_points: list[dict[str, Any]]
    warnings: list[str] = field(default_factory=list)
    truncated: bool = False


@dataclass
class ValidationResult:
    valid: bool
    needs_correction: bool
    correction_reason: str
    summary: ValidatedSummary | None


def truncate_at_boundary(text: str, limit: int) -> tuple[str, bool]:
    if limit <= 0 or len(text) <= limit:
        return text, False
    window = text[:limit]
    for separator in ("\n\n", "\n", "。", "！", "？", "；", ".", "!", "?"):
        index = window.rfind(separator)
        if index >= max(50, limit // 2):
            return window[: index + len(separator)].rstrip(), True
    return window.rstrip(), True


def validate_summary(
    parsed: ParsedSummary,
    *,
    max_long_chars: int = 3000,
    short_target_chars: int = 100,
) -> ValidationResult:
    reasons: list[str] = []
    if parsed.missing_sections:
        reasons.append("缺少必要段落：" + "、".join(parsed.missing_sections))
    if not parsed.short_summary.strip():
        reasons.append("短总结为空")
    if not parsed.long_summary.strip():
        reasons.append("长总结为空")
    if parsed.focus_parse_failed:
        reasons.append("【我关注的事情】不是合法 JSON 数组")

    if reasons:
        return ValidationResult(
            valid=False,
            needs_correction=True,
            correction_reason="；".join(reasons),
            summary=None,
        )

    warnings = list(parsed.warnings)
    long_summary = parsed.long_summary
    truncated = False
    if len(long_summary) > max_long_chars:
        return ValidationResult(
            valid=False,
            needs_correction=True,
            correction_reason=f"长总结超过 {max_long_chars} 字，请压缩",
            summary=None,
        )

    short_summary = parsed.short_summary
    if len(short_summary) > short_target_chars * 2:
        warnings.append(
            f"短总结长度 {len(short_summary)} 字，明显超过目标 {short_target_chars} 字"
        )

    focus_points = parsed.focus_points
    for point in focus_points:
        if point.get("importance") not in {"high", "medium", "low"}:
            point["importance"] = "medium"

    return ValidationResult(
        valid=True,
        needs_correction=False,
        correction_reason="",
        summary=ValidatedSummary(
            short_summary=short_summary,
            long_summary=long_summary,
            focus_points=focus_points,
            warnings=warnings,
            truncated=truncated,
        ),
    )


def finalize_after_correction(
    parsed: ParsedSummary,
    *,
    max_long_chars: int = 3000,
    short_target_chars: int = 100,
) -> ValidatedSummary | None:
    """Accept a still-imperfect correction only when content is usable."""
    if not parsed.short_summary.strip() or not parsed.long_summary.strip():
        return None
    warnings = list(parsed.warnings)
    long_summary, truncated = truncate_at_boundary(parsed.long_summary, max_long_chars)
    if truncated:
        warnings.append(f"长总结超过 {max_long_chars} 字，已按段落安全截断")
    if parsed.focus_parse_failed:
        warnings.append("关注事项仍无法解析，已保存为空列表")
    if len(parsed.short_summary) > short_target_chars * 2:
        warnings.append(
            f"短总结长度 {len(parsed.short_summary)} 字，明显超过目标 {short_target_chars} 字"
        )
    return ValidatedSummary(
        short_summary=parsed.short_summary.strip(),
        long_summary=long_summary,
        focus_points=parsed.focus_points,
        warnings=warnings,
        truncated=truncated,
    )
