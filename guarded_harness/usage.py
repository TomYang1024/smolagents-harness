"""从网关报告的总输入和缓存命中量推导输入缓存指标。"""

from __future__ import annotations


def cache_metrics(inputs: int | None, cached: int | None) -> dict[str, int | float | None]:
    """计算未命中的输入 Token 数及命中、未命中百分比，保留两位小数。

    inputs 已包含 cached。缺少计数或命中数越界时所有字段为 None。
    输入为零且命中为零时未命中数为零，两个比例仍为 None。
    """
    if inputs is None or cached is None or not 0 <= cached <= inputs:
        return {"cache_hit_pct": None, "cache_miss_pct": None, "uncached_input_tokens": None}
    return {
        "uncached_input_tokens": inputs - cached,
        "cache_hit_pct": round(100 * cached / inputs, 2) if inputs else None,
        "cache_miss_pct": round(100 * (inputs - cached) / inputs, 2) if inputs else None,
    }
