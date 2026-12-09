#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多媒体服务器入库状态合并

Emby / 飞牛影视各自用 MediaLibraryMatcher 匹配后，按 discovery 卡片 key 合并：
- in_library：任一已配置来源命中即为 True（前端绿色角标）
- details：逐来源的入库情况（悬停提示用）
"""

MEDIA_SOURCE_LABELS = {"emby": "Emby", "feiniu": "飞牛影视"}


def _parse_seasons(raw) -> list:
    values = []
    for part in str(raw or "").split(","):
        part = part.strip()
        if part.isdigit():
            number = int(part)
            if number > 0 and number not in values:
                values.append(number)
    return sorted(values)


def _merge_seasons(texts) -> str:
    values = []
    for text in texts:
        for number in _parse_seasons(text):
            if number not in values:
                values.append(number)
    return ",".join(str(number) for number in sorted(values))


def merge_status_maps(per_source: dict, configured: dict,
                      empty_sources=None, labels=None) -> dict:
    """合并各媒体服务器的匹配结果。

    per_source: {source: {status_key: {in_library, seasons, matched_name, match_by}}}
    configured: {source: bool}，只有 True 的来源会出现在 details 中
    empty_sources: 已配置但本地缓存为 0 条的来源集合（tooltip 提示先拉取）
    labels: 可选来源展示名覆盖

    返回 {status_key: {in_library, seasons, matched_name, match_by, details: [...]}}
    """
    label_map = dict(MEDIA_SOURCE_LABELS)
    if isinstance(labels, dict):
        label_map.update({str(k): str(v) for k, v in labels.items() if v})
    configured = configured or {}
    empty = set(empty_sources or ())
    per_source = per_source or {}

    # 固定按 label 定义的顺序（Emby 在前、飞牛影视在后），保证提示文案稳定
    active_sources = [source for source in label_map if configured.get(source)]
    if not active_sources:
        return {}

    keys = set()
    for source in active_sources:
        source_map = per_source.get(source) or {}
        keys.update(source_map.keys())

    merged = {}
    for key in keys:
        details = []
        for source in active_sources:
            info = (per_source.get(source) or {}).get(key) or {}
            in_library = bool(info.get("in_library"))
            details.append({
                "source": source,
                "label": label_map.get(source, source),
                "configured": True,
                "in_library": in_library,
                "seasons": (info.get("seasons") or "") if in_library else "",
                "matched_name": (info.get("matched_name") or "") if in_library else "",
                "match_by": (info.get("match_by") or "") if in_library else "",
                "cache_empty": source in empty,
            })

        hits = [detail for detail in details if detail["in_library"]]
        first = hits[0] if hits else None
        merged[key] = {
            "in_library": bool(hits),
            "seasons": _merge_seasons([detail["seasons"] for detail in hits]) if hits else "",
            "matched_name": first["matched_name"] if first else "",
            "match_by": first["match_by"] if first else "",
            "details": details,
        }
    return merged


__all__ = ["MEDIA_SOURCE_LABELS", "merge_status_maps"]
