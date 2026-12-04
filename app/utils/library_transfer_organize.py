"""Classify user-selected Quark TV directories independently of transfer tasks."""

import logging
import re
import unicodedata
from collections.abc import Mapping

from app.sdk.db import normalize_save_path
from .task_extractor import TaskExtractor
from .transfer_classification import (
    _as_path,
    _enabled_rules,
    _has_control,
    _match_tmdb_rule,
    _path_parts,
    _search_tmdb,
    _template_root,
    _title_key,
    _valid_segment,
    _year,
    normalize_transfer_classification,
)
from .transfer_organize import (
    DirectoryNameConflict,
    _child_at,
    _directory_listing,
    _fold,
    _move_state,
    _request_directory_move,
    paths_overlap,
)


logger = logging.getLogger(__name__)

_LIBRARY_BATCH_LIMIT = 8
_BATCH_SELECTION_CHANGED = "所选目录不在此文件夹中，或目录已变更，请刷新列表"

_MESSAGES = {
    "ready": "将移动所选目录及其中的所有文件和子目录",
    "unsafe": "请选择有效的剧集或季目录，源目录与目标目录不能重叠",
    "no_root": "请输入有效的绝对分类根目录，或设置包含实际目录的剧集保存路径模板",
    "disabled": "请先在任务设置中启用夸克转存 TMDB 分类",
    "no_match": "当前规则未匹配此剧集",
    "unidentified": "未找到剧名及年份精确匹配的 TMDB 剧集，请检查剧名目录",
    "ambiguous_tmdb": "存在多个同名 TMDB 剧集，请检查剧名目录是否包含正确年份",
    "no_tmdb_key": "请先配置 TMDB API 密钥",
    "tmdb_unavailable": "暂时无法获取 TMDB 信息，请稍后再试",
    "already_classified": "所选目录已在分类目标位置",
    "protected": "源目录或目标目录与转存任务的位置重叠，请从任务整理入口处理",
    "conflict": "分类目标位置已有同名文件或目录，请处理后再预览",
    "missing": "找不到原目录，或该位置的目录已变更，请刷新文件列表",
    "error": "无法读取网盘目录或 TMDB 信息，请稍后重试",
    "pending": "尚未确认目录到达目标位置，请稍后核验",
    "moved": "已核实所选目录移动到分类目标位置",
}


def _absolute_parts(path):
    if isinstance(path, str) and path.startswith("/"):
        return _path_parts(path, literal=True)
    return None


def _fid(value, *, allow_root=False):
    if type(value) not in (str, int):
        return ""
    text = str(value)
    if text != text.strip() or (text == "0" and not allow_root) or not _valid_segment(text):
        return ""
    return text


def _candidate_pair(entry):
    if not isinstance(entry, Mapping) or entry.get("dir") not in (True, 1):
        return None
    name, fid = entry.get("file_name"), _fid(entry.get("fid"))
    return (name, fid) if fid and isinstance(name, str) and _valid_segment(name) else None


def _show_title(show_dir):
    # Run the existing year extraction on the show segment alone.
    # Use the literal title when the directory has no year suffix.
    info = TaskExtractor().extract_show_info_from_path(show_dir)
    year = _year(unicodedata.normalize("NFKC", info["year"]))
    return (info["show_name"] if year else show_dir.strip()), year


def _season_marker(name):
    return TaskExtractor._is_season_dir_name(name) or re.fullmatch(r"(?:season|s)[._-]\s*\d{1,3}", name) is not None


def _season_dir(name, show_dir=""):
    name = unicodedata.normalize("NFKC", name).strip().casefold()
    if _season_marker(name):
        return True
    if not show_dir:
        return False

    # The default save template can produce a season such as "繁花 - S01".
    # A prefixed marker counts only when its title agrees with the actual parent.
    show_name, year = _show_title(show_dir)
    # A bare season number is supported in a dated show directory. Preserve
    # numeric TV titles such as "24" when there is no such parent evidence.
    if year and re.fullmatch(r"\d{1,3}", name):
        return True
    parent_titles = {_title_key(show_dir), _title_key(show_name)} - {""}
    return any(
        _season_marker(name[marker.start():]) and _title_key(name[:marker.start()]) in parent_titles
        for marker in re.finditer(r"season|s(?=[\s._-]*\d)|第", name)
    )


def _show_suffix(parts):
    if not parts:
        return ()
    parent = parts[-2] if len(parts) > 1 else ""
    if not _season_dir(parts[-1], parent):
        return parts[-1:]
    if not parent or _season_dir(parent, parts[-3] if len(parts) > 2 else ""):
        return ()
    return parts[-2:]


def _protected_paths(config, db, account_index):
    if account_index != 0:
        return ()
    original = [task.get("savepath") or task.get("save_path")
                for task in config.get("tasklist") or [] if isinstance(task, Mapping)]
    pinned = [item.get("effective_save_path") for item in db.get_task_destinations().values()]
    pending = [item.get(field) for item in db.get_task_transfer_moves().values()
               for field in ("source_path", "target_path")]
    protected = set()
    for path in original + pinned + pending:
        if path:
            protected.add(normalize_save_path(path))
            parts = _absolute_parts(path)
            if parts is not None:
                protected.add(_as_path(parts))
    return protected


def _overlaps_protected(paths, protected):
    return any(paths_overlap(path, other) for path in paths for other in protected)


def _locate(account, parts, listings, *, target=False):
    """Find the exact parent FID and the case-insensitive leaf, if present."""
    parent_fid = "0"
    for name in parts[:-1]:
        entry = _child_at(account, parent_fid, name, listings=listings)
        if entry is None:
            return None, None
        if entry.get("dir") not in (True, 1) or entry.get("file_name") != name:
            if target:
                raise DirectoryNameConflict("分类路径的上级位置已有同名文件或目录")
            return None, None
        parent_fid = _fid(entry.get("fid"))
        if not parent_fid:
            raise RuntimeError("无法确认网盘上级目录 ID")
    return parent_fid, _child_at(account, parent_fid, parts[-1], listings=listings)


def _preview_status(plan, status, message=None):
    return {**plan, "status": status, "can_move": status == "ready", "message": message or _MESSAGES[status]}


def _preview_plan(account_index, source_parts, source_fid):
    return {
        "account_index": account_index,
        "source_path": _as_path(source_parts),
        "source_fid": source_fid,
        "target_root": "",
        "target_path": "",
        "show_name": "",
        "year": "",
        "rule_name": "",
    }


def _target_root_parts(settings, target_root):
    if isinstance(target_root, str) and not target_root.strip() and not _has_control(target_root):
        return _template_root(settings.get("tv_save_path"), allow_cloud_root=True)
    return _absolute_parts(target_root)


def preview_library_organize(config, db, account, tmdb_service, *, account_index, source_path, source_fid,
                             target_root="", listings=None, protected=None):
    """Return a read-only preview with absolute paths and a status.

    A ready preview sets can_move and supplies the fields the API signs.
    The caller authenticates the account before invoking this function.
    """
    if type(account_index) is not int or account_index < 0:
        raise ValueError("请选择有效的夸克账号")
    source_parts = _absolute_parts(source_path)
    plan = _preview_plan(account_index, source_parts, _fid(source_fid))
    suffix = _show_suffix(source_parts)
    if not plan["source_fid"] or not source_parts:
        return _preview_status(plan, "unsafe")
    if not suffix:
        return _preview_status(plan, "unidentified", "请选择剧集目录，或选中直接位于剧集目录内的季目录")
    plan["show_name"], plan["year"] = _show_title(suffix[0])

    settings = config.get("task_settings") or {}
    root_parts = _target_root_parts(settings, target_root)
    if root_parts is None:
        return _preview_status(plan, "no_root")
    plan["target_root"] = _as_path(root_parts)

    classification = normalize_transfer_classification(settings.get("transfer_classification"))
    if not classification["enabled"]:
        return _preview_status(plan, "disabled")
    rules = _enabled_rules(classification, "tv")
    if not rules:
        return _preview_status(plan, "no_match")
    if protected is None:
        protected = _protected_paths(config, db, account_index)
    if _overlaps_protected((plan["source_path"],), protected):
        return _preview_status(plan, "protected")

    if listings is None:
        listings = {}
    try:
        _, source_entry = _locate(account, source_parts, listings)
        if _candidate_pair(source_entry) != (source_parts[-1], plan["source_fid"]):
            return _preview_status(plan, "missing")
    except DirectoryNameConflict as error:
        return _preview_status(plan, "conflict", str(error))

    try:
        is_configured = getattr(tmdb_service, "is_configured", None)
        if tmdb_service is None or (callable(is_configured) and not is_configured()):
            return _preview_status(plan, "no_tmdb_key")
        match, reason = _search_tmdb(tmdb_service, "tv", plan["show_name"], plan["year"])
        if match is None:
            return _preview_status(plan, reason)
        _, tmdb_id = match
        rule, reason = _match_tmdb_rule(tmdb_service, rules, "tv", tmdb_id)
    except Exception as error:
        logger.warning("整理已保存剧集查询 TMDB 失败（%s）", type(error).__name__)
        return _preview_status(plan, "tmdb_unavailable")
    if rule is None:
        return _preview_status(plan, reason)

    target_parts = root_parts + (rule["name"],) + suffix
    source, target = plan["source_path"], _as_path(target_parts)
    plan.update(target_path=target, rule_name=rule["name"])
    if source == target:
        return _preview_status(plan, "already_classified")
    if paths_overlap(source, target):
        return _preview_status(plan, "unsafe")
    if _overlaps_protected((target,), protected):
        return _preview_status(plan, "protected")
    try:
        _, entry = _locate(account, target_parts, listings, target=True)
    except DirectoryNameConflict as error:
        return _preview_status(plan, "conflict", str(error))
    return _preview_status(plan, "conflict" if entry is not None else "ready")


def _container_selection(source_path, source_fid):
    parts = _absolute_parts(source_path)
    fid = _fid(source_fid, allow_root=True)
    # The root FID is only valid with the root path, and vice versa.
    if parts is None or not fid or (parts == ()) != (fid == "0"):
        raise ValueError("请选择有效的文件夹")
    return parts, fid


def _container_candidates(account, parts, fid, listings):
    if parts:
        _, entry = _locate(account, parts, listings)
        if _candidate_pair(entry) != (parts[-1], fid):
            raise ValueError("找不到所选文件夹，或该位置的目录已变更，请刷新列表")
    entries = _directory_listing(account, fid, listings=listings)
    return {pair for entry in entries if (pair := _candidate_pair(entry)) is not None}


def list_library_batch_candidates(account, *, account_index, source_path, source_fid):
    """List verified direct folder children, independently of the UI's paging."""
    parts, fid = _container_selection(source_path, source_fid)
    candidates = _container_candidates(account, parts, fid, {})
    return {
        "account_index": account_index,
        "source_path": _as_path(parts),
        "source_fid": fid,
        "items": [{"source_path": _as_path(parts + (name,)), "source_fid": child_fid}
                  for name, child_fid in sorted(candidates, key=lambda pair: (_fold(pair[0]), *pair))],
    }


def preview_library_batch_organize(config, db, account, tmdb_service, *, account_index, source_path,
                                   source_fid, items, target_root=""):
    """Validate the whole group before running the existing single-folder preview."""
    container_parts, container_fid = _container_selection(source_path, source_fid)
    if not isinstance(items, list):
        raise ValueError("请选择要预览的文件夹")
    if len(items) > _LIBRARY_BATCH_LIMIT:
        raise ValueError(f"每组最多预览 {_LIBRARY_BATCH_LIMIT} 个文件夹")
    selected = []
    for item in items:
        if not isinstance(item, Mapping):
            raise ValueError(_BATCH_SELECTION_CHANGED)
        parts = _absolute_parts(item.get("source_path"))
        fid = _fid(item.get("source_fid"))
        if not parts or parts[:-1] != container_parts or not fid:
            raise ValueError(_BATCH_SELECTION_CHANGED)
        selected.append((parts, fid))

    listings = {}
    candidates = _container_candidates(account, container_parts, container_fid, listings)
    if any((parts[-1], fid) not in candidates for parts, fid in selected):
        raise ValueError(_BATCH_SELECTION_CHANGED)
    if not selected:
        return []

    protected = _protected_paths(config, db, account_index)
    plans = []
    for parts, fid in selected:
        try:
            plan = preview_library_organize(config, db, account, tmdb_service, account_index=account_index,
                                            source_path=_as_path(parts), source_fid=fid, target_root=target_root,
                                            listings=listings, protected=protected)
        except PermissionError:
            raise
        except Exception as error:
            logger.warning("批量预览中的目录读取失败（%s）", type(error).__name__)
            plan = _preview_plan(account_index, parts, fid)
            plan["target_root"] = _as_path(_target_root_parts(config.get("task_settings") or {}, target_root))
            plan = _preview_status(plan, "error")
        plans.append(plan)
    return plans


def _validate_plan(plan):
    """Validate the structure of a ready plan after authentication by the API."""
    if not isinstance(plan, Mapping) or plan.get("status") != "ready" or plan.get("can_move") is not True:
        raise ValueError("预览已失效，请重新预览")
    source, target, root = (plan.get(key) for key in ("source_path", "target_path", "target_root"))
    index, rule, fid = (plan.get(key) for key in ("account_index", "rule_name", "source_fid"))
    source_parts, target_parts, root_parts = map(_absolute_parts, (source, target, root))
    if (type(index) is not int or index < 0 or not isinstance(rule, str) or not _valid_segment(rule)
            or not isinstance(fid, str) or not _fid(fid) or not source_parts or not target_parts
            or root_parts is None or source != _as_path(source_parts) or root != _as_path(root_parts)
            or target != _as_path(target_parts) or paths_overlap(source, target)):
        raise ValueError("预览目录无效，请重新预览")
    suffix = _show_suffix(source_parts)
    if not suffix or target_parts != root_parts + (rule,) + suffix:
        raise ValueError("预览目标与选中目录不一致，请重新预览")
    return source_parts, target_parts


def _result(plan, state, message=None):
    return {
        "source_path": plan["source_path"],
        "target_path": plan["target_path"],
        "status": state,
        "message": message or _MESSAGES[state],
    }


def _inspect(account, plan, parts):
    source_parts, target_parts = parts
    listings = {}
    try:
        _, source = _locate(account, source_parts, listings)
        parent_fid, target = _locate(account, target_parts, listings, target=True)
        return _move_state(plan, source, target), parent_fid, None
    except DirectoryNameConflict as error:
        return "conflict", None, str(error)
    except Exception as error:
        logger.warning("读取已保存剧集目录状态失败（%s）", type(error).__name__)
        return "pending", None, None


def check_library_organize(account, plan):
    """Check both locations using the caller's authenticated plan and account.

    Return moved when the original FID is confirmed only at the target.
    This call only reads cloud state and can be repeated as needed.
    """
    parts = _validate_plan(plan)
    state, _, message = _inspect(account, plan, parts)
    return _result(plan, "pending" if state in ("ready", "waiting") else state, message)


def _before_move(account, plan, parts):
    state, parent_fid, message = _inspect(account, plan, parts)
    if state == "pending":
        raise ValueError("暂时无法核验网盘目录，移动未提交，请重新预览")
    return state, parent_fid, message


def _check_task_protection(config, db, plan):
    try:
        protected = _protected_paths(config, db, plan["account_index"])
    except Exception as error:
        logger.warning("核验转存任务保护失败（%s）", type(error).__name__)
        raise ValueError("暂时无法核验转存任务路径，移动未提交，请重新预览") from error
    return _overlaps_protected((plan["source_path"], plan["target_path"]), protected)


def move_library_organize(config, db, account, plan):
    """Recheck protections and move a verified plan under the caller's lock.

    A definite rejection raises ValueError. Once Quark may have accepted the
    request, return a result that the caller can check again if pending.
    """
    parts = _validate_plan(plan)
    state, parent_fid, message = _before_move(account, plan, parts)
    if state != "ready":
        return _result(plan, "pending" if state == "waiting" else state, message)

    if _check_task_protection(config, db, plan):
        return _result(plan, "conflict", _MESSAGES["protected"])

    if not parent_fid:
        try:
            account.mkdir(_as_path(parts[1][:-1]))
        except Exception as error:
            logger.warning("创建已保存剧集的目标上级目录失败（%s）", type(error).__name__)
        state, parent_fid, message = _before_move(account, plan, parts)
        if state != "ready":
            return _result(plan, "pending" if state == "waiting" else state, message)
        if not parent_fid:
            raise ValueError("目标上级目录未创建，移动未提交，请重新预览")
        if _check_task_protection(config, db, plan):
            return _result(plan, "conflict", _MESSAGES["protected"])

    response = _request_directory_move(account, plan["source_fid"], parent_fid)
    state, _, message = _inspect(account, plan, parts)
    if state in ("moved", "conflict"):
        return _result(plan, state, message)
    if state == "ready" and isinstance(response, Mapping) and response.get("code") not in (None, 0):
        raise ValueError("夸克拒绝了移动请求，目录仍在原位置，请重新预览")
    # An accepted or indeterminate request can briefly hide the original FID
    # from both paths. Preserve the check option until a separate read can verify it.
    return _result(plan, "pending")
