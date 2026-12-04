"""Plan and verify moves of whole, dedicated task directories on Quark."""

import logging
import unicodedata
from collections import Counter
from collections.abc import Mapping

from app.sdk.db import normalize_save_path
from .transfer_classification import _path_parts, normalize_transfer_classification, resolve_transfer_destination


logger = logging.getLogger(__name__)

MESSAGES = {
    "fixed": "此任务使用固定目录",
    "disabled": "请先在任务设置中启用夸克转存 TMDB 分类",
    "already_classified": "任务已经使用分类目录",
    "no_root": "无法确定分类根目录，请检查任务的保存路径模板或分类根目录",
    "no_match": "当前规则未匹配分类",
    "unidentified": "无法唯一识别影片，请先为任务绑定 TMDB 条目",
    "no_tmdb_key": "请先配置 TMDB API 密钥",
    "tmdb_unavailable": "暂时无法获取 TMDB 信息，请稍后再试",
    "missing": "首个转存账号中找不到该旧目录",
    "unsafe": "仅支持移动分类根目录下的独立任务目录",
    "shared": "源目录或目标目录与其他任务重叠，无法按任务整理",
    "conflict": "目标位置已有同名项目，请处理冲突后再预览",
    "ready": "将移动该目录及其中的所有文件和子目录",
    "pending": "目录移动还未确认完成，请核验源目录和目标位置",
}


def task_key(task):
    return (str(task.get("taskname") or task.get("task_name") or "").strip(),
            normalize_save_path(task.get("savepath") or task.get("save_path")))


def _fold(path):
    return unicodedata.normalize("NFC", path).casefold()


def paths_overlap(first, second):
    if not first or not second:
        return False
    a, b = _fold(first).rstrip("/") + "/", _fold(second).rstrip("/") + "/"
    return a.startswith(b) or b.startswith(a)


def _tasks(config):
    return [task for task in config.get("tasklist") or [] if isinstance(task, dict) and all(task_key(task))]


def _item(task, enabled, destinations, moves):
    name, original = task_key(task)
    move = moves.get((name, original))
    saved = destinations.get((name, original)) or {}
    source = saved.get("effective_save_path") or original
    override = task.get("transfer_classification")
    result = {"task_name": name, "task_save_path": original, "source_path": source, "can_preview": True}
    if move:
        return {**result, **move, "status": "pending", "message": MESSAGES["pending"]}
    if source != original:
        result.update(status="already_classified", source_path=original, target_path=source, rule_name=saved.get("rule_name"))
    elif isinstance(override, dict) and override.get("mode") == "fixed":
        result["status"] = "fixed"
    elif not enabled:
        result["status"] = "disabled"
    else:
        result["status"] = "candidate"
        return result
    result.update(can_preview=False, message=MESSAGES[result["status"]])
    return result


def list_transfer_organize_tasks(config, db):
    enabled = normalize_transfer_classification((config.get("task_settings") or {}).get("transfer_classification"))["enabled"]
    destinations, moves = db.get_task_destinations(), db.get_task_transfer_moves()
    tasks = _tasks(config)
    counts = Counter(map(task_key, tasks))
    items = []
    for task in tasks:
        item = _item(task, enabled, destinations, moves)
        if counts[task_key(task)] > 1:
            item.update(can_preview=False, message="有多个任务使用同一名称和原保存路径")
        items.append(item)
    return {"classification_enabled": enabled, "items": items}


def _directory_fid(account, path):
    if path == "/":
        return "0"
    return next((str(item["fid"]) for item in account.get_fids([path], strict=True)
                 if item.get("fid") and normalize_save_path(item.get("file_path")) == path), None)


class DirectoryNameConflict(ValueError):
    """Multiple or incompatible cloud items use a directory name."""


def _directory_listing(account, parent_fid, *, listings=None):
    if listings is not None and parent_fid in listings:
        items = listings[parent_fid]
    else:
        # Older account implementations and test doubles may only expose ls_dir(fid).
        read_entries = getattr(type(account), "ls_dir_entries", None)
        items = read_entries(account, parent_fid) if callable(read_entries) else account.ls_dir(parent_fid)
        if listings is not None:
            listings[parent_fid] = items
    if not isinstance(items, list):
        if isinstance(items, Mapping) and items.get("status") in (401, 403):
            raise PermissionError("夸克账号认证失败")
        raise RuntimeError("无法读取网盘目录")
    return items


def _child_at(account, parent_fid, name, *, listings=None):
    items = _directory_listing(account, parent_fid, listings=listings)
    folded_name = _fold(name)
    matches = [item for item in items if isinstance(item, Mapping)
               and isinstance(item.get("file_name"), str) and _fold(item["file_name"]) == folded_name]
    if len(matches) > 1:
        raise DirectoryNameConflict("网盘中有多个同名项目，请处理后再整理")
    return matches[0] if matches else None


def _entry_at(account, path):
    parent, _, name = path.rpartition("/")
    parent_fid = _directory_fid(account, parent or "/")
    return _child_at(account, parent_fid, name) if parent_fid else None


def _fid_of(entry, path):
    if entry and entry.get("dir") and entry.get("file_name") == path.rsplit("/", 1)[-1] and entry.get("fid"):
        return str(entry["fid"])
    return None


def _move_state(plan, old_entry, new_entry):
    source, target, fid = (plan[field] for field in ("source_path", "target_path", "source_fid"))
    old_fid = _fid_of(old_entry, source)
    target_moved = _fid_of(new_entry, target) == fid
    if target_moved and old_fid != fid:
        return "moved"
    if target_moved:
        return "waiting"
    if new_entry:
        return "conflict"
    return "ready" if old_fid == fid else "missing"


def _inspect(account, plan):
    return _move_state(plan, _entry_at(account, plan["source_path"]), _entry_at(account, plan["target_path"]))


def _shared_directory(key, source, target, tasks, destinations, moves):
    for other in tasks:
        other_key = task_key(other)
        if other_key == key:
            continue
        pin = destinations.get(other_key) or {}
        if any(paths_overlap(path, peer) for path in (source, target)
               for peer in (other_key[1], pin.get("effective_save_path"))):
            return True
    return any(paths_overlap(path, move[field]) for other_key, move in moves.items() if other_key != key
               for path in (source, target) for field in ("source_path", "target_path"))


def _status(item, status, *, can_move=False, message=None):
    return {**item, "status": status, "can_move": can_move, "message": message or MESSAGES.get(status, "")}


def preview_transfer_organize(config, db, account, tmdb_service, key):
    tasks = _tasks(config)
    matches = [task for task in tasks if task_key(task) == key]
    if len(matches) != 1:
        raise ValueError("任务已变更或有重复的名称和原保存路径，请刷新列表")
    task = matches[0]
    settings = config.get("task_settings") or {}
    classification = normalize_transfer_classification(settings.get("transfer_classification"))
    destinations, moves = db.get_task_destinations(), db.get_task_transfer_moves()
    item = _item(task, classification["enabled"], destinations, moves)
    existing = moves.get(key)
    if not item["can_preview"]:
        return _status(item, item["status"])
    if existing:
        state = _inspect(account, existing)
        if state == "moved":
            return _status(item, "pending", can_move=True, message="目录已到达目标位置，可以确认并更新任务")
        if _shared_directory(key, existing["source_path"], existing["target_path"], tasks, destinations, moves):
            return _status(item, "pending", message=MESSAGES["shared"])
        if state == "ready":
            return _status(item, "pending", can_move=True, message="原目录仍在旧位置，可以重试移动并核验")
        return _status(item, "pending", message=MESSAGES.get(state, MESSAGES["pending"]))

    source = item["source_path"]
    raw_source = task.get("savepath") or task.get("save_path")
    if not _path_parts(raw_source):
        return _status(item, "unsafe")
    if _shared_directory(key, source, source, tasks, destinations, moves):
        return _status(item, "shared")
    source_fid = _fid_of(_entry_at(account, source), source)
    if not source_fid:
        return _status(item, "missing")
    decision = resolve_transfer_destination(task, settings, tmdb_service, classification=classification)
    if decision["reason"] != "matched":
        return _status(item, decision["reason"])
    root, target = decision["root"], decision["effective_save_path"]
    item.update(target_path=target, source_fid=source_fid, rule_id=decision["rule_id"], rule_name=decision["rule_name"])
    if source == target:
        return _status(item, "already_classified")
    if (source == root or paths_overlap(source, target)
            or source.rsplit("/", 1)[-1] != target.rsplit("/", 1)[-1]):
        return _status(item, "unsafe")
    if _shared_directory(key, source, target, tasks, destinations, moves):
        return _status(item, "shared")
    if _entry_at(account, target):
        return _status(item, "conflict")
    return _status(item, "ready", can_move=True)


def _target_parent(account, target):
    path = target.rsplit("/", 1)[0] or "/"
    fid = _directory_fid(account, path)
    if fid:
        return fid
    result = account.mkdir(path)
    fid = _directory_fid(account, path)
    if not fid:
        raise RuntimeError(result.get("message") or "无法创建目标的上级目录")
    return fid


def _request_directory_move(account, fid, parent_fid):
    response = None
    try:
        response = account.move([fid], parent_fid)
        cloud_task_id = (response.get("data") or {}).get("task_id") if response.get("code") == 0 else None
        if cloud_task_id:
            account.query_task(cloud_task_id, quiet=True, max_attempts=4)
    except Exception as error:
        logger.warning("夸克目录移动返回状态不明，等待核验目录（%s）", type(error).__name__)
    return response


def move_transfer_organize(db, account, plan):
    """Record the intent before contacting Quark, then switch paths after a FID check."""
    key = plan["task_name"], plan["task_save_path"]
    target, fid = plan["target_path"], plan["source_fid"]
    existing = db.get_task_transfer_move(*key)

    def finish():
        db.finish_task_transfer_move(*key, target_path=target, source_fid=fid)
        return _status(plan, "moved", message="目录已移动，后续转存将使用新目录")

    state = _inspect(account, plan)
    if state == "moved" and existing:
        return finish()
    if state != "ready":
        raise ValueError(MESSAGES.get(state, "网盘目录已变更，请重新预览"))
    parent = _target_parent(account, target)
    if _inspect(account, plan) != "ready":
        raise ValueError("网盘目录已变更，请重新预览")
    reserved = db.begin_task_transfer_move(*key, source_path=plan["source_path"], target_path=target, source_fid=fid,
                                           rule_id=plan.get("rule_id") or "", rule_name=plan.get("rule_name") or "")
    if any(reserved[field] != plan[field] for field in ("source_path", "target_path", "source_fid")):
        raise ValueError("移动记录已变更，请重新预览")

    response = _request_directory_move(account, fid, parent)
    state = _inspect(account, plan)
    if state == "moved":
        return finish()
    if (not existing and state == "ready" and isinstance(response, dict)
            and response.get("code") not in (None, 0)):
        db.abort_task_transfer_move(*key, target_path=target, source_fid=fid)
        raise ValueError(response.get("message") or "夸克拒绝移动，旧目录仍可继续使用")
    return _status(plan, "pending", can_move=state == "ready",
                   message="夸克尚未确认目录到达目标位置，请在列表中核验后继续")
