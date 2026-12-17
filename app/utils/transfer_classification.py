"""Select an optional Quark transfer category without modifying the task."""

import logging
import re
import unicodedata
from collections.abc import Mapping

from .task_extractor import TaskExtractor


logger = logging.getLogger(__name__)

_TEMPLATE_KEYS = {
    "movie": "movie_save_path",
    "tv": "tv_save_path",
    "anime": "anime_save_path",
    "variety": "variety_save_path",
    "documentary": "documentary_save_path",
}
_TV_TYPES = {"tv", "anime", "variety", "documentary"}
_CONTENT_TYPE_DIRS = {
    "movie": {"电影", "影片", "movie", "movies", "film", "films"},
    "tv": {"剧集", "电视剧", "电视节目", "影集", "tv", "tv shows", "series"},
    "anime": {"动画", "动漫", "卡通", "anime", "animation"},
    "variety": {"综艺", "真人秀", "综艺节目", "variety"},
    "documentary": {"纪录片", "记录片", "documentary", "documentaries"},
}
_TITLE_PLACEHOLDER = re.compile(r"剧名|片名")
_OTHER_PLACEHOLDER = re.compile(r"年份|季数|目录前缀|[{}]|\[\]")
_CONDITION_LABELS = {"countries": "国家或地区代码", "languages": "语言代码", "genres": "题材 ID"}
_SEARCH_KEYS = {
    "movie": ("search_movie_all", "get_movie_details", "title", "original_title", "release_date"),
    "tv": ("search_tv_show_all", "get_tv_show_details", "name", "original_name", "first_air_date"),
}
# 这些结论说明「当时判不出来」而不是「以后也不会变」：TMDB 补上别名、用户改好目录名或
# 配好密钥之后都应重新判定，因此命中它们时不走「一次定终身」的固定目的地。
RETRYABLE_DESTINATION_REASONS = frozenset({
    "unidentified", "ambiguous_tmdb", "tmdb_unavailable", "no_tmdb_key", "no_match",
})
# 这些结论只因为「原保存路径还留着东西」才成立：一旦这些文件与记录被清空（重置实际目录），
# 结论就失去了依据，继续保留会让任务永远显示早已不成立的旧原因。
CONTENT_GUARDED_DESTINATION_REASONS = frozenset({"existing_content", "existing_records"})
_ALIAS_METHODS = {
    "movie": "get_movie_alternative_titles",
    "tv": "get_tv_show_alternative_titles",
}
# A localized name may only live in the alias list; cap the follow-up lookups so a
# wild search result cannot turn into one request per candidate.
_ALIAS_CANDIDATE_LIMIT = 8


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _has_control(value):
    return any(unicodedata.category(ch) in {"Cc", "Cf", "Cs"} for ch in value)


def _valid_segment(value):
    return bool(
        value.strip() and value.strip() not in {".", ".."}
        and "/" not in value and "\\" not in value and not _has_control(value)
    )


def _path_parts(value, *, literal=False):
    """Return literal cloud directory segments, or None for an unusable path."""
    if not isinstance(value, str) or "\\" in value or _has_control(value):
        return None
    if not literal:
        value = value.strip()
    if value == "/":
        return ()
    parts = tuple(value.removeprefix("/").removesuffix("/").split("/"))
    return parts if all(_valid_segment(part) for part in parts) else None


def _is_within(path_parts, root_parts):
    return path_parts is not None and root_parts is not None and path_parts[:len(root_parts)] == root_parts


def _as_path(parts):
    return "/" + "/".join(parts) if parts is not None else ""


def _enum(value, options, label):
    if not isinstance(value, str) or value not in options:
        raise ValueError(f"{label}无效")
    return value


def _boolean(value, label):
    if not isinstance(value, bool):
        raise ValueError(f"{label}必须为布尔值")
    return value


def _integer(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value.strip()):
        try:
            return int(value.strip())
        except ValueError:
            pass
    return None


def _positive_id(value):
    number = _integer(value)
    return number if number is not None and number > 0 else None


def _country(value):
    value = _text(value)
    return value.upper() if re.fullmatch(r"[A-Za-z]{2}", value) else None


def _language(value):
    value = _text(value).lower()
    if value == "yue":
        return "cn"
    return value if re.fullmatch(r"[a-z]{2,3}", value) else None


def _normalize_rule(value):
    if not isinstance(value, Mapping):
        raise ValueError("规则必须为对象")

    raw_id = value.get("id")
    rule_id = _text(raw_id)
    if not rule_id or _has_control(raw_id):
        raise ValueError("规则 ID 必须为非空字符串")

    raw_name = value.get("name")
    name = _text(raw_name)
    if not name or not _valid_segment(raw_name):
        raise ValueError("分类名称必须是单个有效的目录名，不能包含路径分隔符或控制字符")

    priority = _integer(value.get("priority", 0))
    if priority is None:
        raise ValueError("优先级必须为整数")

    normalized = {
        "id": rule_id,
        "name": name,
        "enabled": _boolean(value.get("enabled", True), "规则启用状态"),
        "priority": priority,
        "media_type": _enum(value.get("media_type", "all"), {"all", "movie", "tv"}, "媒体类型"),
        "match_mode": _enum(value.get("match_mode", "and"), {"and", "or"}, "条件匹配方式"),
    }
    for key, convert in (("countries", _country), ("languages", _language), ("genres", _positive_id)):
        entries = value.get(key, [])
        if not isinstance(entries, list):
            raise ValueError(f"{_CONDITION_LABELS[key]}必须为列表")
        codes = [convert(entry) for entry in entries]
        if None in codes:
            raise ValueError(f"存在无效的{_CONDITION_LABELS[key]}")
        normalized[key] = list(dict.fromkeys(codes))

    if normalized["media_type"] == "all" and not any(normalized[key] for key in _CONDITION_LABELS):
        raise ValueError("选择全部媒体时至少需要一个匹配条件")
    return normalized


def normalize_transfer_classification(value, *, strict=False):
    """Validate saved settings and preserve rule order for equal priorities."""
    normalized = {"enabled": False, "rules": []}
    if value is None:
        return normalized

    try:
        if not isinstance(value, Mapping):
            raise ValueError("自动分类配置必须为对象")
        normalized["enabled"] = _boolean(value.get("enabled", False), "自动分类启用状态")
        rules = value.get("rules", [])
        if not isinstance(rules, list):
            raise ValueError("自动分类规则必须为列表")
    except ValueError as error:
        if strict:
            raise
        logger.warning("忽略无效的自动分类配置：%s", error)
        return {"enabled": False, "rules": []}

    seen_ids = set()
    for index, rule in enumerate(rules, start=1):
        try:
            item = _normalize_rule(rule)
            if item["id"] in seen_ids:
                raise ValueError("规则 ID 重复")
        except ValueError as error:
            if strict:
                raise ValueError(f"第 {index} 条分类规则：{error}") from error
            logger.warning("跳过第 %s 条无效的分类规则：%s", index, error)
            continue
        normalized["rules"].append(item)
        seen_ids.add(item["id"])
    return normalized


def _task_classification(value, savepath):
    if value is None:
        return {"mode": "auto", "root": ""}
    if not isinstance(value, Mapping):
        raise ValueError("任务分类设置必须为对象")

    mode = _enum(value.get("mode", "auto"), {"auto", "fixed"}, "任务分类模式")
    root = value.get("root")
    if root is None or (isinstance(root, str) and not root.strip() and not _has_control(root)):
        return {"mode": mode, "root": ""}

    root_parts = _path_parts(root)
    if root_parts is None:
        raise ValueError("分类根目录必须是有效的实际目录，不能包含不安全的路径段")
    if not _is_within(_path_parts(savepath), root_parts):
        raise ValueError("任务保存路径必须位于指定的分类根目录内")
    return {"mode": mode, "root": _as_path(root_parts)}


def normalize_task_classification(value, savepath, *, strict=False):
    """Normalize the task override, treating malformed saved overrides as fixed."""
    try:
        return _task_classification(value, savepath)
    except ValueError as error:
        if strict:
            raise
        logger.warning("忽略无效的任务分类设置：%s", error)
        return {"mode": "fixed", "root": ""}


def _template_root(template, *, allow_cloud_root=False):
    parts = _path_parts(template)
    allow_empty_prefix = allow_cloud_root and isinstance(template, str) and template.strip().startswith("/")
    if not parts:
        return parts if allow_empty_prefix else None
    for index, part in enumerate(parts):
        if _TITLE_PLACEHOLDER.search(part):
            return parts[:index] if index or allow_empty_prefix else None
        if _OTHER_PLACEHOLDER.search(part):
            return None
    return parts


def _template_root_for_path(task_settings, content_type, path_parts):
    key = _TEMPLATE_KEYS.get(content_type)
    root_parts = _template_root(task_settings.get(key)) if key else None
    return root_parts if _is_within(path_parts, root_parts) else None


def _content_type(value):
    value = _text(value).lower()
    return value if value in _TEMPLATE_KEYS else ""


def _type_from_path(path_parts):
    # Only treat conventional directory names as evidence, never substrings of titles.
    if path_parts and TaskExtractor._is_season_dir_name(path_parts[-1]):
        path_parts = path_parts[:-1]
    folder_types = [
        kind for folder in path_parts[:-1] for kind, names in _CONTENT_TYPE_DIRS.items() if folder.casefold() in names
    ]
    if "movie" in folder_types and any(kind in _TV_TYPES for kind in folder_types):
        return ""
    return folder_types[-1] if folder_types else ""


def _task_context(task, path_parts):
    calendar = _mapping(task.get("calendar_info"))
    extracted = _mapping(calendar.get("extracted"))
    binding = _mapping(calendar.get("match"))
    tmdb_id = _positive_id(binding.get("tmdb_id"))
    if tmdb_id is None:
        # Older tasks can have a top-level match or calendar TMDB ID.
        legacy_match = _mapping(task.get("match"))
        tmdb_id = _positive_id(legacy_match.get("tmdb_id")) or _positive_id(calendar.get("tmdb_id"))
        if tmdb_id is not None:
            binding = legacy_match if _positive_id(legacy_match.get("tmdb_id")) else calendar

    bound_type = _text(binding.get("media_type")).lower()
    if tmdb_id is None or bound_type not in _SEARCH_KEYS:
        bound_type = ""
    explicit_type = (
        _content_type(task.get("content_type")) or _content_type(extracted.get("content_type"))
        or _content_type(task.get("media_type"))
    )
    template_type = explicit_type or bound_type or _type_from_path(path_parts)
    media_type = bound_type or ("tv" if template_type in _TV_TYPES else template_type)
    return tmdb_id, media_type, template_type, extracted


def classification_root(task, task_settings):
    """Return the normalized classification root if it can be known locally."""
    task = _mapping(task)
    original = task.get("savepath") or task.get("save_path") or ""
    override = normalize_task_classification(task.get("transfer_classification"), original)
    if override["mode"] == "fixed":
        return ""
    if override["root"]:
        return override["root"]
    path_parts = _path_parts(original)
    if path_parts is None:
        return ""
    _, _, template_type, _ = _task_context(task, path_parts)
    return _as_path(_template_root_for_path(_mapping(task_settings), template_type, path_parts))


def _title_key(value):
    normalized = unicodedata.normalize("NFKC", _text(value)).casefold()
    return "".join(ch for ch in normalized if ch.isalnum())


def _year(value):
    value = _text(value) if isinstance(value, str) else str(value) if type(value) is int else ""
    return value if re.fullmatch(r"[0-9]{4}", value) and value != "0000" else ""


def _task_title(task, extracted, path_parts, root_parts):
    extractor = TaskExtractor()
    relative_parts = path_parts[len(root_parts):]
    path_info = extractor.extract_show_info_from_path(_as_path(relative_parts))
    task_name = _text(task.get("taskname")) or _text(task.get("task_name"))
    name = extractor.extract_show_name_from_taskname(task_name)
    name_info = extractor.extract_show_info_from_path(name) if "/" not in name else {"show_name": name, "year": ""}

    # The current save path is the user's latest intent (for example, changing the
    # year back to the first season's year). Do not let stale metadata captured when
    # the task was created keep overriding an explicit year in the path.
    path_year = _year(path_info["year"])
    if path_year:
        title = _text(path_info.get("show_name")) or _text(extracted.get("show_name"))
        title = title or _text(task.get("show_name")) or name_info["show_name"]
        return title, path_year

    title = _text(extracted.get("show_name")) or _text(task.get("show_name"))
    title = title or name_info["show_name"] or path_info["show_name"]
    year = _year(extracted.get("year")) or _year(task.get("year")) or _year(name_info["year"])
    return title, year


def _alias_title_key(service, kind, tmdb_id, title_key, year):
    """Return True when one of the entry's alternative titles equals the query.

    Some shows only carry a localized name (for example 银翼杀手2099) as a
    regional alias, while name/original_name stay in the original language.
    Aliases are compared with the same exact normalized key and are only
    consulted after the exact pass produced nothing, so a unique exact match
    never triggers extra requests.
    """
    fetch = getattr(service, _ALIAS_METHODS[kind], None)
    if not callable(fetch):
        return False
    try:
        payload = _mapping(fetch(tmdb_id))
    except Exception:
        # An alias lookup failure must not turn an unknown title into a TMDB outage.
        return False
    entries = payload.get("results") or payload.get("titles") or []
    if not isinstance(entries, list):
        return False
    for entry in entries:
        entry = _mapping(entry)
        if _title_key(_text(entry.get("title")) or _text(entry.get("name"))) != title_key:
            continue
        alias_year = _year(_text(entry.get("release_date") or entry.get("first_air_date"))[:4])
        if year and alias_year and alias_year != year:
            continue
        return True
    return False


def _search_tmdb(service, media_type, title, year):
    title_key = _title_key(title)
    if not title_key:
        return None, "unidentified"

    matches = set()
    by_kind = {}
    for kind in (media_type,) if media_type else ("movie", "tv"):
        search, _, title_field, original_field, date_field = _SEARCH_KEYS[kind]
        candidates = getattr(service, search)(title, year or None)
        # A failure on either endpoint leaves uniqueness unknown.
        if not isinstance(candidates, list) or (not candidates and getattr(service, "last_error", None)):
            return None, "tmdb_unavailable"
        by_kind[kind] = (candidates, date_field)
        for item in candidates:
            item = _mapping(item)
            if title_key not in (_title_key(item.get(title_field)), _title_key(item.get(original_field))):
                continue
            if year and _year(_text(item.get(date_field))[:4]) != year:
                continue
            tmdb_id = _positive_id(item.get("id"))
            if tmdb_id is not None:
                matches.add((kind, tmdb_id))

    if not matches:
        # Second pass: match the localized alias, still exact and year-checked.
        for kind, (candidates, date_field) in by_kind.items():
            for item in candidates[:_ALIAS_CANDIDATE_LIMIT]:
                item = _mapping(item)
                tmdb_id = _positive_id(item.get("id"))
                if tmdb_id is None:
                    continue
                if year and _year(_text(item.get(date_field))[:4]) != year:
                    continue
                if _alias_title_key(service, kind, tmdb_id, title_key, year):
                    matches.add((kind, tmdb_id))

    if len(matches) != 1:
        return None, "ambiguous_tmdb" if matches else "unidentified"
    return matches.pop(), ""


def _codes(values, convert):
    if not isinstance(values, list):
        return set()
    return {code for item in values if (code := convert(item)) is not None}


def _metadata(details, media_type):
    countries = _codes(details.get("origin_country"), _country)
    if not countries and media_type == "movie":
        countries = _codes(details.get("production_countries"), lambda item: _country(_mapping(item).get("iso_3166_1")))
    languages = _codes(details.get("spoken_languages"), lambda item: _language(_mapping(item).get("iso_639_1")))
    if not languages:
        original_language = _language(details.get("original_language"))
        if original_language:
            languages.add(original_language)
    genres = _codes(details.get("genres"), lambda item: _positive_id(_mapping(item).get("id")))
    return {"countries": countries, "languages": languages, "genres": genres}


def _matches(rule, media_type, metadata):
    if rule["media_type"] not in ("all", media_type):
        return False
    groups = [bool(metadata[key].intersection(rule[key])) for key in _CONDITION_LABELS if rule[key]]
    if not groups:
        return True  # Only movie/tv rules can have no condition groups.
    return all(groups) if rule["match_mode"] == "and" else any(groups)


def _enabled_rules(settings, media_type=""):
    return sorted(
        (rule for rule in settings["rules"] if rule["enabled"]
         and (not media_type or rule["media_type"] in ("all", media_type))),
        key=lambda rule: rule["priority"],
    )


def _match_tmdb_rule(service, rules, media_type, tmdb_id):
    details = getattr(service, _SEARCH_KEYS[media_type][1])(tmdb_id)
    if not isinstance(details, Mapping) or not details or ("id" in details and _positive_id(details["id"]) != tmdb_id):
        return None, "tmdb_unavailable"
    metadata = _metadata(details, media_type)
    rule = next((rule for rule in rules if _matches(rule, media_type, metadata)), None)
    return rule, "matched" if rule else "no_match"


def resolve_transfer_destination(task, task_settings, tmdb_service, *, classification=None):
    """Return the effective path, rule metadata, reason code and normalized root."""
    task = _mapping(task)
    task_settings = _mapping(task_settings)
    original = task.get("savepath") or task.get("save_path") or ""
    result = {"effective_save_path": original, "rule_id": None, "rule_name": None, "reason": "", "root": ""}

    def finish(reason):
        result["reason"] = reason
        return result

    raw_override = task.get("transfer_classification")
    if _mapping(raw_override).get("mode") == "fixed":
        return finish("fixed")
    settings = normalize_transfer_classification(
        task_settings.get("transfer_classification") if classification is None else classification
    )
    if not settings["enabled"]:
        return finish("disabled")
    try:
        override = _task_classification(raw_override, original)
    except ValueError as error:
        logger.warning("忽略无效的任务分类设置：%s", error)
        return finish("no_root")
    rules = _enabled_rules(settings)
    if not rules:
        return finish("no_match")

    path_parts = _path_parts(original)
    if path_parts is None:
        return finish("no_root")
    tmdb_id, media_type, template_type, extracted = _task_context(task, path_parts)
    root_parts = (
        _path_parts(override["root"]) if override["root"]
        else _template_root_for_path(task_settings, template_type, path_parts)
    )
    possible_roots = {}
    if root_parts is None:
        if template_type:
            return finish("no_root")
        possible_roots = {
            kind: prefix for kind in _SEARCH_KEYS
            if (prefix := _template_root_for_path(task_settings, kind, path_parts))
        }
        if not possible_roots:
            return finish("no_root")
    result["root"] = _as_path(root_parts)
    if media_type and not any(rule["media_type"] in ("all", media_type) for rule in rules):
        return finish("no_match")
    if tmdb_service is None:
        return finish("no_tmdb_key")

    try:
        is_configured = getattr(tmdb_service, "is_configured", None)
        if callable(is_configured) and not is_configured():
            return finish("no_tmdb_key")
        if tmdb_id is not None and not media_type:
            # Movie and TV IDs share the same numeric space.
            return finish("unidentified")
        if tmdb_id is None:
            title_root = root_parts if root_parts is not None else min(possible_roots.values(), key=len)
            title, year = _task_title(task, extracted, path_parts, title_root)
            found, reason = _search_tmdb(tmdb_service, media_type, title, year)
            if found is None:
                return finish(reason)
            media_type, tmdb_id = found
        if root_parts is None:
            root_parts = possible_roots.get(media_type)
            if root_parts is None:
                return finish("no_root")
            result["root"] = _as_path(root_parts)
        if not any(rule["media_type"] in ("all", media_type) for rule in rules):
            return finish("no_match")

        rule, reason = _match_tmdb_rule(tmdb_service, rules, media_type, tmdb_id)
    except Exception as error:
        logger.warning("自动转存分类查询 TMDB 失败（%s）", type(error).__name__)
        return finish("tmdb_unavailable")

    if rule:
        suffix = path_parts[len(root_parts):]
        name = rule["name"]
        if not suffix or suffix[0] != name:
            result["effective_save_path"] = _as_path(root_parts + (name,) + suffix)
        result.update(rule_id=rule["id"], rule_name=name)
    return finish(reason)
