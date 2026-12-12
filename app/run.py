# !/usr/bin/env python3
# -*- coding: utf-8 -*-
from flask import (
    json,
    Flask,
    url_for,
    session,
    jsonify,
    request,
    redirect,
    Response,
    render_template,
    send_from_directory,
    stream_with_context,
)
from werkzeug.wsgi import FileWrapper
from itsdangerous import BadData, SignatureExpired, URLSafeTimedSerializer
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.date import DateTrigger
from queue import Queue
from collections import deque
from sdk.cloudsaver import CloudSaver
try:
    from sdk.pansou import PanSou
except Exception:
    PanSou = None
from datetime import timedelta, datetime
from functools import wraps
import subprocess
import requests
import hashlib
import logging
from logging.handlers import RotatingFileHandler
import base64
import gzip
import sys
import os
import re
import random
import time
from threading import Lock, Thread, Semaphore, Timer, local as _thread_local

parent_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, parent_dir)
# 复用脚本内的公共实现（文件过滤、电影判定等），避免同一份逻辑在 Web 端再抄一遍
from quark_auto_save import (
    Quark,
    Config,
    format_bytes,
    advanced_filter_files,
    is_movie_task,
    extract_episode_number,
    sort_file_by_name,
    is_date_format,
    apply_subtitle_naming_rule,
    apply_task_file_filters,
    build_sequence_naming_filename,
    build_episode_naming_filename,
    build_sequence_regex_pattern,
    is_standalone_sequence_pattern,
    parse_sequence_start,
)

# 导入豆瓣服务
from sdk.douban_service import douban_service, DoubanService

# 导入追剧日历相关模块
from utils.task_extractor import TaskExtractor
from utils.transfer_classification import (
    CONTENT_GUARDED_DESTINATION_REASONS,
    RETRYABLE_DESTINATION_REASONS,
    normalize_task_classification,
    normalize_transfer_classification,
)
from app.utils.library_transfer_organize import (
    check_library_organize, list_library_batch_candidates, move_library_organize,
    preview_library_batch_organize, preview_library_organize,
)
from app.utils.transfer_operation_lock import TransferOperationBusy, transfer_operation_lock
from app.utils.transfer_organize import (
    list_transfer_organize_tasks, move_transfer_organize, paths_overlap, preview_transfer_organize,
)
from utils.season_match import (
    binding_sync_should_overwrite_season,
    choose_match_season,
    collect_referenced_seasons,
    correct_stored_season,
    display_season_for_task,
    pick_latest_aired_season_number,
    season_when_filling_binding,
    show_latest_season_number,
    stored_match_season,
    resolve_task_for_edit,
)
from utils.overview_task_stats import (
    compute_overview_task_stats,
    format_shareurl_ban_message,
    is_task_completed_by_status_and_progress,
    localize_show_status,
    progress_from_season_counts,
    resolve_task_status,
    task_display_name,
)
from utils.auto_backup import ensure_daily_backup_if_due
from sdk.tmdb_service import TMDBService
from sdk.trakt_service import TraktService
from sdk.emby_service import EmbyService
from sdk.feiniu_service import FeiniuService
from sdk.media_status import MEDIA_SOURCE_LABELS, merge_status_maps
from sdk.db import CalendarDB, compute_calendar_refresh_schedule
from sdk.db import RecordDB, normalize_save_path, save_path_matches, record_belongs_to_task_path


def get_cloud_unarchive_timeout_seconds():
    """获取云解压超时时间（秒），默认100秒，尽量容错配置格式"""
    try:
        perf = config_data.get("performance", {}) if isinstance(config_data, dict) else {}
        value = perf.get("cloud_unarchive_timeout_seconds", 100)
        timeout = int(value)  # 支持字符串或数字
        if timeout <= 0:
            return 100
        return timeout
    except Exception:
        return 100

def _get_local_timezone() -> str:
    """
    获取本地时区配置，用于 Trakt 播出时间转换与本地时间判断。
    默认为 Asia/Shanghai（北京时间），保证向后兼容。
    """
    try:
        if isinstance(config_data, dict):
            tz = config_data.get("local_timezone") or "Asia/Shanghai"
            return str(tz) or "Asia/Shanghai"
    except Exception:
        pass
    return "Asia/Shanghai"

# —— 热路径 DB 复用与播出时间缓存 ——
# is_episode_aired / _build_episode_local_air_dt 在一次保存或任务列表刷新里会被调用上千次
# （实测一次保存 1488 次），每次都 new CalendarDB() 会反复建连接，故这里按线程复用一个连接。
# sqlite 连接不跨线程共享，避免游标与事务互相干扰。
_TLS_LOCAL = _thread_local()
_AIR_SCHEDULE_CACHE = {}
_AIR_SCHEDULE_CACHE_TTL = 60  # 秒；节目级播出时间变更时会主动清理


def _get_shared_calendar_db():
    """按线程复用 CalendarDB 连接（建表/迁移已在进程内只执行一次）。"""
    db = getattr(_TLS_LOCAL, "calendar_db", None)
    if db is not None:
        return db
    db = CalendarDB()
    _TLS_LOCAL.calendar_db = db
    return db


def clear_air_schedule_cache():
    """节目级播出时间（local_air_time / air_date_offset 等）变更后清理缓存。"""
    _AIR_SCHEDULE_CACHE.clear()


def _get_show_air_schedule_cached(tmdb_id, db=None):
    """带短 TTL 缓存的 get_show_air_schedule：播出时间重排会按节目重复查询同一行。"""
    try:
        key = int(tmdb_id)
    except Exception:
        return {}
    now = time.time()
    cached = _AIR_SCHEDULE_CACHE.get(key)
    if cached and now - cached[0] < _AIR_SCHEDULE_CACHE_TTL:
        return cached[1]
    try:
        value = (db or _get_shared_calendar_db()).get_show_air_schedule(key) or {}
    except Exception:
        value = {}
    _AIR_SCHEDULE_CACHE[key] = (now, value)
    return value


def is_episode_aired(tmdb_id: int, season_number: int, episode_number: int, now_local_dt) -> bool:
    """
    单集是否已播出判定：
    1. 始终使用 air_date_local（已考虑 air_date_offset）作为日期判断
    2. 如果 air_date_local 不存在，说明播出时间未知，返回 False
    3. 始终使用 local_air_time 作为时间判断，如果不存在则使用播出集数刷新时间
    """
    try:
        tmdb_id = int(tmdb_id)
        season_number = int(season_number)
        episode_number = int(episode_number)
    except Exception:
        return False

    # 从数据库获取集的播出时间信息
    try:
        cal_db = _get_shared_calendar_db()
        cur = cal_db.conn.cursor()
        cur.execute(
            """
            SELECT air_date_local
            FROM episodes
            WHERE tmdb_id=? AND season_number=? AND episode_number=?
            """,
            (tmdb_id, season_number, episode_number),
        )
        row = cur.fetchone()
        if not row:
            return False
        air_date_local = row[0]
    except Exception:
        return False

    # 如果 air_date_local 不存在，说明播出时间未知，返回 False
    if not air_date_local:
        return False

    # 获取节目级播出时间配置（带短 TTL 缓存，避免逐集查库）
    schedule = _get_show_air_schedule_cached(tmdb_id)
    
    # 优先使用 local_air_time，如果不存在（为空或 None）则使用全局播出集数刷新时间
    local_air_time = (schedule.get("local_air_time") or "").strip() or None
    perf = config_data.get("performance", {}) if isinstance(config_data, dict) else {}
    refresh_time_str = perf.get("aired_refresh_time", "00:00")
    
    # 始终使用 local_air_time（如果存在），否则使用播出集数刷新时间
    time_to_use = local_air_time if local_air_time else refresh_time_str
    
    # 解析时间（HH:MM）
    hh, mm = 0, 0
    try:
        parts = str(time_to_use).split(":")
        if len(parts) == 2:
            hh = int(parts[0])
            mm = int(parts[1])
    except Exception:
        hh, mm = 0, 0

    # 组合日期和时间
    try:
        dt_str = f"{air_date_local} {hh:02d}:{mm:02d}:00"
        dt_ep_local = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
        # 如果 now_local_dt 有时区信息，为 dt_ep_local 也添加相同的时区信息
        if getattr(now_local_dt, "tzinfo", None) is not None:
            dt_ep_local = dt_ep_local.replace(tzinfo=now_local_dt.tzinfo)
        result = dt_ep_local.timestamp() <= now_local_dt.timestamp()
        return result
    except Exception as _e:
        logging.debug(f"is_episode_aired 日期+时间判定异常: tmdb_id={tmdb_id}, season={season_number}, ep={episode_number}, error={_e}")
        import traceback
        logging.debug(f"异常堆栈: {traceback.format_exc()}")
        return False

def compute_aired_count_by_episode_check(tmdb_id: int, season_number: int, now_local_dt=None) -> int:
    """
    通过逐集调用 is_episode_aired 计算已播出集数（考虑播出时间）
    这是正确的计算方式，应该替代所有简单的日期比较逻辑
    """
    try:
        from zoneinfo import ZoneInfo as _ZoneInfo
        local_tz = _ZoneInfo(_get_local_timezone())
        if now_local_dt is None:
            now_local_dt = datetime.now(local_tz)
    except Exception:
        if now_local_dt is None:
            now_local_dt = datetime.now()
    
    try:
        cal_db = CalendarDB()
        cur = cal_db.conn.cursor()
        cur.execute(
            """
            SELECT episode_number FROM episodes
            WHERE tmdb_id=? AND season_number=?
            """,
            (int(tmdb_id), int(season_number)),
        )
        aired_count = 0
        for (ep_no,) in cur.fetchall() or []:
            try:
                if is_episode_aired(int(tmdb_id), int(season_number), int(ep_no), now_local_dt):
                    aired_count += 1
            except Exception:
                continue
        return aired_count
    except Exception:
        return 0


def get_localized_show_status(tmdb_id, latest_season_number, raw_status):
    """
    将 TMDB 原始节目状态本地化为中文展示状态，并对 returning_series 场景做本季终/播出中判断。

    - 非 returning_series：走 utils.overview_task_stats.localize_show_status 的静态映射（已完结/已取消/制作中等）。
    - returning_series：按本地 episodes/seasons 数据判断本季是否已播完：
        存在 finale 类型集，且已播出集数 >= 本季总集数 => 本季终；否则 播出中。

    该方法原先缺失（历史代码在 4 处调用 tmdb_service.get_localized_show_status 但因方法不存在
    被 except 吞掉，导致 shows.status 写入英文原状态）。这里统一在 run.py 本地实现，
    直接复用 is_episode_aired 与 CalendarDB，与任务列表展示口径保持一致。
    """
    try:
        if not raw_status:
            return ''
        key = str(raw_status).strip().lower().replace(' ', '_')
        if key != 'returning_series':
            # 静态状态映射，直接用本地表，无需构造 TMDBService
            return localize_show_status(raw_status)

        # returning_series：判断本季是否已播完（有 finale 集且已播出集数 >= 本季总集数）
        has_finale = False
        try:
            if tmdb_id and latest_season_number:
                _cal = CalendarDB()
                _cur = _cal.conn.cursor()
                _cur.execute(
                    """
                    SELECT 1 FROM episodes
                    WHERE tmdb_id=? AND season_number=? AND LOWER(COALESCE(type, '')) LIKE '%finale%'
                    LIMIT 1
                    """,
                    (int(tmdb_id), int(latest_season_number))
                )
                has_finale = _cur.fetchone() is not None
        except Exception:
            has_finale = False

        try:
            from zoneinfo import ZoneInfo as _ZoneInfo
            _local_tz = _ZoneInfo(_get_local_timezone())
            _now_local_dt = datetime.now(_local_tz)
        except Exception:
            _now_local_dt = datetime.now()

        aired = 0
        total = 0
        try:
            if tmdb_id and latest_season_number:
                _cal = CalendarDB()
                _cur = _cal.conn.cursor()
                _cur.execute(
                    'SELECT episode_count FROM seasons WHERE tmdb_id=? AND season_number=?',
                    (int(tmdb_id), int(latest_season_number))
                )
                _row = _cur.fetchone()
                total = int((_row or [0])[0] or 0)
                _cur.execute(
                    'SELECT episode_number FROM episodes WHERE tmdb_id=? AND season_number=?',
                    (int(tmdb_id), int(latest_season_number))
                )
                for (_ep_no,) in _cur.fetchall() or []:
                    try:
                        if is_episode_aired(int(tmdb_id), int(latest_season_number), int(_ep_no), _now_local_dt):
                            aired += 1
                    except Exception:
                        continue
        except Exception:
            aired, total = 0, 0

        return '本季终' if (has_finale and total > 0 and aired >= total) else '播出中'
    except Exception:
        return localize_show_status(raw_status)


def _normalize_stored_show_status(raw_status):
    """归一化 shows.status 里历史版本存下的派生快照（本季终/播出中）。

    旧写入端把「当时的本季终判定」本地化后写进库里，数据源随后补集/续播会失真
    （如本季总集数 6→10 后仍显示本季终）。读取时统一还原为 returning_series，
    由展示层按真实季的 finale 标记与已播/总集数实时判定。
    """
    text = str(raw_status or '').strip()
    if text in ('本季终', '播出中'):
        return 'returning_series'
    return text


# 电影判定复用 quark_auto_save.is_movie_task（顶部已导入）：优先看 match.media_type / content_type，
# 缺失时按保存路径关键词兜底。原先 Web 端另有一份近乎相同的实现，两边判定口径容易走偏，已删除。


def _task_name(task):
    if not isinstance(task, dict):
        return ''
    return str(task.get('taskname') or task.get('task_name') or '').strip()


def _task_save_path(task):
    if not isinstance(task, dict):
        return ''
    return normalize_save_path(task.get('savepath') or task.get('save_path') or '')


def _task_path_key(task):
    return _task_name(task), _task_save_path(task)


def _release_content_guarded_destination(rdb, name, original):
    """重置实际目录后，丢掉「原路径还有文件/记录」这类已经失效的结论。

    existing_content / existing_records 的依据是原目录里的文件和转存记录；重置把它们清空后，
    继续保留这条固定目的地会让任务永远显示「原保存路径已有文件」，且不会再重新判定
    （命中固定目的地时连 TMDB 都不会再查）。只清除这两类，matched 等真实分类结果保持不动。
    """
    pinned = rdb.get_task_destination(name, original)
    if not pinned or pinned.get("reason") not in CONTENT_GUARDED_DESTINATION_REASONS:
        return False
    return bool(rdb.delete_task_destination(name, original))


def _tmdb_request_failed(tmdb_service):
    """Whether the last TMDB call failed instead of returning an authoritative answer.

    只在请求层面失败（网络、密钥、限流）时返回 True：这类失败说明「这次没查到」，
    不足以据此把任务的 content_type 降级为 other，否则转存分类会退化成 movie+tv 双搜索。
    """
    return bool(getattr(tmdb_service, "last_error", None))


def _transfer_destination_for_display(task, settings, destinations):
    path = _task_save_path(task)
    if not path:
        return None
    pinned = destinations.get(_task_path_key(task))
    if pinned:
        return {key: pinned.get(key) for key in ("effective_save_path", "rule_id", "rule_name", "reason")}
    task_mode = (task.get("transfer_classification") or {}).get("mode") if isinstance(task.get("transfer_classification"), dict) else None
    if task_mode == "fixed":
        return {"effective_save_path": path, "reason": "fixed"}
    if not settings["transfer_classification"]["enabled"]:
        return {"effective_save_path": path, "reason": "disabled"}
    return None


def _attach_transfer_destinations(config):
    settings = config["task_settings"]
    try:
        rdb = RecordDB()
        try:
            destinations = rdb.get_task_destinations()
        finally:
            rdb.close()
    except Exception:
        logging.exception("读取任务实际目录失败")
        return
    for task in config.get("tasklist") or []:
        if not isinstance(task, dict):
            continue
        task.pop("transfer_destination", None)
        destination = _transfer_destination_for_display(task, settings, destinations)
        if destination:
            task["transfer_destination"] = destination


def _transfer_file_operation(view):
    @wraps(view)
    def locked_view(*args, **kwargs):
        try:
            with transfer_operation_lock(CONFIG_PATH):
                return view(*args, **kwargs)
        except TransferOperationBusy as exc:
            return jsonify({"success": False, "message": str(exc)}), 409
    return locked_view


def _validated_destination_request(params, *, child_path=None):
    """Validate task-scoped operations against the server's current physical destination."""
    name = str(params.get("task_name") or "").strip()
    original = normalize_save_path(params.get("task_save_path"))
    if not name and not original:
        return None
    if not name or not original:
        raise ValueError("缺少任务路径信息")
    if str(params.get("account_index") or "0") != "0":
        raise ValueError("任务目录属于转存账号")
    tasks = (config_data or {}).get("tasklist") or []
    task = next((t for t in tasks if _task_path_key(t) == (name, original)), None)
    if task is None:
        raise ValueError("任务已变更，请重新打开任务")
    settings = (config_data or {}).get("task_settings") or {}
    settings = {**settings, "transfer_classification": normalize_transfer_classification(settings.get("transfer_classification"))}
    rdb = RecordDB()
    try:
        if rdb.get_task_transfer_move(name, original):
            raise ValueError("目录移动等待核验，请到「文件整理」确认旧媒体分类整理结果")
        pinned = rdb.get_task_destination(name, original)
    finally:
        rdb.close()
    destination = _transfer_destination_for_display(task, settings, {(name, original): pinned})
    if not destination:
        raise ValueError("任务的实际目录还未确定")
    path = destination["effective_save_path"]
    if path != normalize_save_path(params.get("save_path")):
        raise ValueError("任务的实际目录已变更，请重新打开任务")
    if child_path is not None:
        child = normalize_save_path(child_path)
        if set(child.split("/")) & {".", ".."} or not save_path_matches(child, path):
            raise ValueError("浏览路径不在任务的实际目录下")
    return name, original, path


def _directory_fid(account, path):
    if path == "/":
        return "0"
    items = account.get_fids([path], strict=True)
    return next((item["fid"] for item in items if normalize_save_path(item.get("file_path")) == path), None)


def _sync_transfer_task_keys(old_tasks, new_tasks):
    """Preserve routing on a task rename, and retire keys of deleted tasks."""
    old = {_task_path_key(task): task for task in old_tasks if _task_save_path(task)}
    new = {_task_path_key(task): task for task in new_tasks if _task_save_path(task)}
    removed = old.keys() - new.keys()
    if not removed:
        return
    added = new.keys() - old.keys()
    rdb = RecordDB()
    try:
        for name, path in removed:
            share = old[(name, path)].get("shareurl")
            rename_keys = [key for key in added if key[1] == path and share and new[key].get("shareurl") == share]
            siblings = [key for key in removed if key[1] == path and old[key].get("shareurl") == share]
            if len(rename_keys) == 1 and len(siblings) == 1:
                rdb.rename_task_destination(name, rename_keys[0][0], path)
            elif not any(task.get("shareurl") == share and share and key[0] == name for key, task in new.items()):
                # 改保存路径使用新的任务键。保留原路径的快照，以便改回时能续传。
                rdb.delete_task_destination(name, path)
    finally:
        rdb.close()


def _purge_task_state_safe(task_name, save_path=None, remaining_tasks=None):
    """删除任务时同步清理任务级数据：指标/终态快照/手动状态行与转存记录。

    依据 remaining_tasks（删除后的任务列表，默认取当前配置）判断同名任务是否仍存活：
    - 同名且同保存路径的任务仍存活（多季兄弟共用行）→ 跳过，保护其数据；
    - 同名但路径不同的任务存活 → 只清理 (name, path) 精确行与该路径下的转存记录；
    - 名字已无任务使用 → 连带清理该名字全部行与转存记录（含旧版本空路径行）。
    """
    try:
        name = str(task_name or '').strip()
        if not name:
            return
        if remaining_tasks is None:
            remaining_tasks = (config_data or {}).get('tasklist', []) if isinstance(config_data, dict) else []
        path = normalize_save_path(save_path) if save_path else ''
        same_name_survivors = [t for t in (remaining_tasks or []) if _task_name(t) == name]
        if path and any(_task_save_path(t) == path for t in same_name_survivors):
            return
        cal_db = None
        rdb = None
        try:
            cal_db = CalendarDB()
            rdb = RecordDB()
            if any(key_name == name and (not path or key_path == path)
                   for key_name, key_path in rdb.get_task_transfer_moves()):
                return
            if same_name_survivors:
                if not path:
                    # 同名任务仍存活且无路径信息，无法精确区分，保守跳过
                    return
                cal_db.delete_task_state(name, save_path=path)
                rdb.delete_records_by_task(name, save_path=path)
                rdb.delete_task_destination(name, path)
            else:
                cal_db.delete_task_state(name, save_path=None)
                rdb.delete_records_by_task(name, save_path=None)
                rdb.delete_task_destination(name)
        except Exception:
            pass
        finally:
            for db_handle in (cal_db, rdb):
                if db_handle is not None:
                    try:
                        db_handle.close()
                    except Exception:
                        pass
    except Exception:
        pass


def _matched_tmdb_ids(tasklist):
    """仍被任何任务匹配（match.tmdb_id）的剧集 id 集合。

    清理孤儿季数据时这些剧集的全部季保留：异步匹配尚未完成/未声明季号的任务
    也引用着它们，按 (tmdb, season) 对清理会误删刚建任务对应季的集数数据，
    导致任务列表显示 0/0 直到下轮定时刷新才恢复。
    """
    ids = set()
    for t in (tasklist or []):
        if not isinstance(t, dict):
            continue
        cal = t.get('calendar_info') or {}
        tid = (cal.get('match') or {}).get('tmdb_id') or cal.get('tmdb_id')
        if tid:
            try:
                ids.add(int(tid))
            except (TypeError, ValueError):
                continue
    return ids


def _sweep_orphan_task_data(reason='startup'):
    """按当前配置清扫孤儿数据：已删除任务残留的转存记录/指标/终态快照/节目绑定。

    删除任务的流程现在会即时清理；这里兜底历史版本删除（以及保存失败、进程中断）
    留下的孤儿数据，避免同名/同路径的新任务继承旧进度。启动时执行，保存配置的
    后台链路（cleanup_orphan_data 已扩展）同样覆盖。
    """
    try:
        tasklist = (config_data or {}).get('tasklist', []) if isinstance(config_data, dict) else []
        valid_names = [n for n in (task_display_name(t) for t in tasklist) if n]
        valid_pairs = collect_referenced_seasons(tasklist)
        name_path_pairs = [(_task_name(t), _task_save_path(t)) for t in tasklist if _task_name(t)]
        swept = False
        try:
            cal_db = CalendarDB()
            try:
                swept = cal_db.cleanup_orphan_data(
                    valid_pairs, valid_names, keep_tmdb_ids=_matched_tmdb_ids(tasklist)
                )
                try:
                    if cal_db.cleanup_orphan_task_paths(name_path_pairs):
                        swept = True
                except Exception:
                    pass
            finally:
                try:
                    cal_db.close()
                except Exception:
                    pass
        except Exception as e:
            logging.debug(f"孤儿数据清扫失败（{reason}）: {e}")
            return
        if swept:
            try:
                cleanup_orphaned_posters()
            except Exception:
                pass
            try:
                clear_all_calendar_cache()
            except Exception:
                pass
            logging.info(f"孤儿数据清扫完成（{reason}）")
    except Exception as e:
        logging.warning(f"孤儿数据清扫异常（{reason}）: {e}")


def _record_belongs_to_task(record_path, task, same_name_count=1, owner_path=None):
    return record_belongs_to_task_path(record_path, owner_path, _task_save_path(task), same_name_count)


def _task_for_transfer_record(name, actual_path, owner_path, tasks):
    candidates = [task for task in tasks if _task_name(task) == name]
    matches = [_task_save_path(task) for task in candidates
               if _record_belongs_to_task(actual_path, task, len(candidates), owner_path=owner_path)]
    if not matches:
        return None
    # Prefer the most specific directory for older records with no explicit owner.
    path = max(matches, key=len)
    return next(task for task in candidates if _task_save_path(task) == path)


def _latest_transfer_for_task(cursor, task, same_name_count=1):
    """获取任务自己的最近转存时间和文件，支持保存目录下的子目录记录。"""
    name = _task_name(task)
    if not name:
        return None, None
    cursor.execute(
        """
        SELECT renamed_to, original_name, transfer_time, modify_date, save_path, task_save_path
        FROM transfer_records
        WHERE task_name = ? AND task_name NOT IN ('rename', 'undo_rename')
        ORDER BY transfer_time DESC, id DESC
        """,
        (name,),
    )
    rows = [row for row in (cursor.fetchall() or []) if _record_belongs_to_task(row[4], task, same_name_count, owner_path=row[5])]
    if not rows:
        return None, None
    latest_time = rows[0][2]
    time_window = 60000
    latest_rows = [row for row in rows if abs((row[2] or 0) - latest_time) <= time_window]
    if not latest_rows:
        latest_rows = rows[:1]
    if len(latest_rows) == 1:
        return latest_time, latest_rows[0][0]
    file_list = [
        {'file_name': row[0], 'original_name': row[1], 'updated_at': row[2]}
        for row in latest_rows
    ]
    try:
        return latest_time, sorted(file_list, key=sort_file_by_name)[-1]['file_name']
    except Exception:
        return latest_time, latest_rows[0][0]


def _task_display_source_version(tmdb_id, season_number, content_type, raw_status, total_count, season_name='', manual_status='', is_count_provisional=False):
    """生成任务列表稳定展示快照的来源版本，避免源数据变化后继续使用旧快照。"""
    raw = '|'.join([
        str(tmdb_id or ''),
        str(season_number or ''),
        str(content_type or ''),
        str(raw_status or '').strip().lower(),
        str(total_count or 0),
        str(season_name or ''),
        str(manual_status or '').strip().lower(),
        '1' if is_count_provisional else '0',
    ])
    return hashlib.sha1(raw.encode('utf-8', 'ignore')).hexdigest()[:20]


def _valid_task_display_cache(cache, task, tmdb_id, season_number, content_type, raw_status, total_count, season_name='', manual_status='', is_count_provisional=False):
    """判断任务列表快照是否仍对应当前任务/节目来源。"""
    if not cache or not int(cache.get('is_terminal') or 0):
        return False
    try:
        if int(cache.get('tmdb_id')) != int(tmdb_id):
            return False
        if int(cache.get('season_number')) != int(season_number):
            return False
    except (TypeError, ValueError):
        return False
    cached_type = str(cache.get('content_type') or '').strip()
    if cached_type and cached_type != str(content_type or '').strip():
        return False
    expected_version = _task_display_source_version(
        tmdb_id, season_number, content_type, raw_status, total_count, season_name,
        manual_status, is_count_provisional,
    )
    return cache.get('source_version') == expected_version


def _valid_task_status_override(override, tmdb_id, season_number):
    """只让手动状态作用于创建它时绑定的任务季，避免改季后继承旧状态。"""
    if not override or str(override.get('status_override') or '').strip().lower() != 'ended':
        return False
    try:
        stored_tmdb = override.get('tmdb_id')
        stored_season = override.get('season_number')
        if stored_tmdb not in (None, '') and int(stored_tmdb) != int(tmdb_id):
            return False
        if stored_season not in (None, '') and int(stored_season) != int(season_number):
            return False
    except (TypeError, ValueError):
        return False
    return True


def enrich_tasks_with_calendar_meta(tasks_info: list) -> list:
    """为任务列表注入日历相关元数据：节目状态、最新季处理后名称、已转存/已播出/本季总集数。
    返回新的任务字典列表，增加以下字段：
    - matched_status: 节目状态（如 播出中 等）
    - latest_season_name: 最新季名称（处理后）
    - season_counts: { transferred_count, aired_count, total_count }
    """
    try:
        if not tasks_info:
            return tasks_info
        db = CalendarDB()
        cur = db.conn.cursor()

        # 是否已过"播出集数刷新时间"：刷新前一律用有效日期口径，刷新后才允许用 metrics 缓存回填
        allow_refresh = _is_after_refresh_time(datetime.now())
        today = datetime.now().strftime('%Y-%m-%d')

        # 预取 shows 与 seasons 数据
        cur.execute('SELECT tmdb_id, status, latest_season_number FROM shows')
        rows = cur.fetchall() or []
        # 归一化历史派生快照（本季终/播出中 → returning_series），后续按真实季实时判定
        show_meta = {
            int(r[0]): {'status': _normalize_stored_show_status(r[1]), 'latest_season_number': int(r[2])}
            for r in rows
        }

        cur.execute('SELECT tmdb_id, season_number, season_name, episode_count FROM seasons')
        rows = cur.fetchall() or []
        season_meta = {}
        for tid, sn, sname, ecount in rows:
            season_meta[(int(tid), int(sn))] = {'season_name': sname or '', 'episode_count': int(ecount or 0)}

        # 统计“已转存集数”：按任务保存路径隔离。同名多季任务不能共用任务名映射。
        transferred_by_task = {}
        task_keys_with_records = set()
        same_name_counts = {}
        for task in tasks_info:
            name = _task_name(task)
            if name:
                same_name_counts[name] = same_name_counts.get(name, 0) + 1
        try:
            rdb = RecordDB()
            cursor = rdb.conn.cursor()
            extractor = TaskExtractor()
            for task in tasks_info:
                task_name = _task_name(task)
                latest_time, latest_file = _latest_transfer_for_task(
                    cursor, task, same_name_counts.get(task_name, 1)
                )
                if latest_time:
                    task_key = (_task_name(task), _task_save_path(task))
                    task_keys_with_records.add(task_key)
                    # 电影不是剧集。只要存在一次成功转存记录，就代表唯一的内容项已完成。
                    if is_movie_task(task):
                        transferred_by_task[task_key] = 1
                        continue
                    if latest_file:
                        name_wo_ext = os.path.splitext(latest_file)[0]
                        processed = process_season_episode_info(name_wo_ext, task_name)
                        parsed = extractor.extract_progress_from_latest_file(processed)
                        if parsed and parsed.get('episode_number'):
                            transferred_by_task[task_key] = int(parsed['episode_number'])
                        elif parsed and parsed.get('air_date'):
                            # 只有日期的情况：按该任务自己的 tmdb_id + 季号查询。
                            air_date = parsed['air_date']
                            try:
                                tmdb_id = task.get('match_tmdb_id') or ((task.get('calendar_info') or {}).get('match') or {}).get('tmdb_id')
                                season_no = task.get('matched_latest_season_number')
                                if tmdb_id and season_no:
                                    cur.execute(
                                        """
                                        SELECT MAX(CAST(episode_number AS INTEGER))
                                        FROM episodes
                                        WHERE tmdb_id = ? AND season_number = ? AND air_date = ?
                                        """,
                                        (int(tmdb_id), int(season_no), air_date)
                                    )
                                    result = cur.fetchone()
                                    if result and result[0] is not None:
                                        transferred_by_task[task_key] = int(result[0])
                            except Exception:
                                pass
            rdb.close()
        except Exception:
            transferred_by_task = {}
            task_keys_with_records = set()

        # 批量读取任务级手动终结状态和稳定展示快照。
        try:
            task_status_override_map = db.get_task_status_override_map()
        except Exception:
            task_status_override_map = {}
        try:
            task_display_cache_map = db.get_task_display_cache_map()
        except Exception:
            task_display_cache_map = {}

        # 已手动标记已完结或已有有效终态快照的任务，不需要逐集计算播出数量。
        # 只有某个节目/季下的所有任务都处于终态时，才跳过该节目/季的计算。
        pair_task_keys = {}
        pair_terminal_keys = {}
        for task in tasks_info:
            try:
                task_tmdb_id = task.get('match_tmdb_id') or ((task.get('calendar_info') or {}).get('match') or {}).get('tmdb_id')
                task_season = task.get('matched_latest_season_number')
                task_name_key = _task_name(task)
                task_path_key = _task_save_path(task)
                if not task_tmdb_id or not task_season or not task_name_key:
                    continue
                pair = (int(task_tmdb_id), int(task_season))
                task_key = (task_name_key, task_path_key)
                pair_task_keys.setdefault(pair, set()).add(task_key)
                override = task_status_override_map.get(task_key) or {}
                manual_status = 'ended' if _valid_task_status_override(override, task_tmdb_id, task_season) else ''
                cache = task_display_cache_map.get(task_key)
                raw_status = (show_meta.get(int(task_tmdb_id), {}).get('status') or '')
                season_row = season_meta.get(pair) or {}
                task_content_type = 'movie' if is_movie_task(task) else (task.get('content_type') or (cache or {}).get('content_type') or '')
                cache_valid = _valid_task_display_cache(
                    cache,
                    task,
                    task_tmdb_id,
                    task_season,
                    task_content_type,
                    raw_status,
                    season_row.get('episode_count') or 0,
                    season_row.get('season_name') or '',
                    manual_status,
                )
                if manual_status == 'ended' or cache_valid:
                    pair_terminal_keys.setdefault(pair, set()).add(task_key)
            except Exception:
                continue
        terminal_cached_pairs = {
            pair for pair, keys in pair_task_keys.items()
            if keys and keys == pair_terminal_keys.get(pair, set())
        }

        # 统计"已播出集数"：使用 is_episode_aired 逐集判断（考虑播出时间）
        # 修复：不再使用简单的日期比较，而是逐集调用 is_episode_aired 判断是否已播出
        try:
            from zoneinfo import ZoneInfo as _ZoneInfo
            local_tz = _ZoneInfo(_get_local_timezone())
            now_local_dt = datetime.now(local_tz)
        except Exception:
            now_local_dt = datetime.now()
        
        aired_by_show_season = {}
        try:
            # 获取所有有剧集的节目和季
            cur.execute(
                """
                SELECT DISTINCT tmdb_id, season_number FROM episodes
                WHERE tmdb_id IS NOT NULL AND season_number IS NOT NULL
                """
            )
            for tid, sn in (cur.fetchall() or []):
                try:
                    if (int(tid), int(sn)) in terminal_cached_pairs:
                        continue
                    aired_count = compute_aired_count_by_episode_check(int(tid), int(sn), now_local_dt)
                    aired_by_show_season[(int(tid), int(sn))] = aired_count
                except Exception:
                    continue
        except Exception:
            aired_by_show_season = {}

        # 读取 season_metrics 缓存（优先使用缓存回填展示；若缓存日期早于今天，则强制使用今日即时统计覆盖已播出集数，并在下方写回）
        season_metrics_map = {}
        task_metrics_map = {}
        try:
            cur.execute('SELECT tmdb_id, season_number, transferred_count, aired_count, total_count, updated_at FROM season_metrics')
            for tid, sn, tc, ac, tc2, ua in (cur.fetchall() or []):
                season_metrics_map[(int(tid), int(sn))] = {
                    'transferred_count': 0 if tc is None else int(tc),
                    'aired_count': 0 if ac is None else int(ac),
                    'total_count': 0 if tc2 is None else int(tc2),
                    'updated_at': 0 if ua is None else int(ua),
                }
        except Exception:
            season_metrics_map = {}
        try:
            cur.execute('SELECT task_name, save_path, transferred_count FROM task_metrics')
            for task_name_row, save_path_row, transferred_row in (cur.fetchall() or []):
                task_metrics_map[(_task_name({'task_name': task_name_row}), normalize_save_path(save_path_row))] = transferred_row
        except Exception:
            task_metrics_map = {}

        # 注入到任务
        enriched = []
        for t in tasks_info:
            tmdb_id = t.get('match_tmdb_id') or ((t.get('calendar_info') or {}).get('match') or {}).get('tmdb_id')
            task_name = t.get('task_name') or t.get('taskname') or ''
            movie_task = is_movie_task(t)
            status = ''
            latest_sn = None
            latest_season_name = ''
            total_count = None
            transferred_count = None
            aired_count = None
            _cached_transferred = None
            _updated_at = None
            task_key = (_task_name(t), _task_save_path(t))
            display_cache = task_display_cache_map.get(task_key)
            manual_override = task_status_override_map.get(task_key) or {}
            manual_status = ''
            cached_terminal = False
            terminal_reason = ''

            try:
                cache_season = t.get('matched_latest_season_number') or (display_cache or {}).get('season_number')
                manual_status = 'ended' if _valid_task_status_override(manual_override, tmdb_id, cache_season) else ''
                cache_show_meta = show_meta.get(int(tmdb_id), {}) if tmdb_id else {}
                cache_season_meta = {}
                if tmdb_id and cache_season:
                    cache_season_meta = season_meta.get((int(tmdb_id), int(cache_season))) or {}
                cached_terminal = _valid_task_display_cache(
                    display_cache,
                    t,
                    tmdb_id,
                    cache_season,
                    'movie' if movie_task else (t.get('content_type') or (display_cache or {}).get('content_type') or ''),
                    cache_show_meta.get('status') or '',
                    cache_season_meta.get('episode_count') or 0,
                    cache_season_meta.get('season_name') or '',
                    manual_status,
                )
                if cached_terminal:
                    terminal_reason = display_cache.get('terminal_reason') or 'terminal'
            except Exception:
                cached_terminal = False

            try:
                if tmdb_id and int(tmdb_id) in show_meta:
                    meta = show_meta[int(tmdb_id)]
                    status = meta.get('status') or ''
                    # 仅使用任务匹配到的季号；无匹配则不计算该任务的季级数据
                    season_no_to_use = None
                    try:
                        if t.get('matched_latest_season_number') is not None:
                            v = int(t.get('matched_latest_season_number'))
                            if v > 0:
                                season_no_to_use = v
                    except Exception:
                        season_no_to_use = None
                    if season_no_to_use is not None:
                        latest_sn = season_no_to_use
                        sm = season_meta.get((int(tmdb_id), latest_sn)) or {}
                        latest_season_name = sm.get('season_name') or ''
                        if not latest_season_name:
                            latest_season_name = f'第{latest_sn}季'
                        # 优先用 season_metrics 中缓存的 total/air/transferred（按匹配季）
                        _metrics = season_metrics_map.get((int(tmdb_id), latest_sn)) or {}
                        total_count = _metrics.get('total_count')
                        aired_count = _metrics.get('aired_count')
                        _cached_transferred = task_metrics_map.get((task_name, _task_save_path(t)))
                        if _cached_transferred is None and same_name_counts.get(task_name, 1) == 1:
                            _cached_transferred = _metrics.get('transferred_count')
                        _updated_at = _metrics.get('updated_at')
                        # 一致性修复：总集数以 seasons 表为准（只要有值就覆盖/校正缓存）
                        # 说明：seasons.episode_count 会在 refresh_latest_season / refresh_season 等刷新逻辑中更新，
                        # 而 season_metrics.total_count 可能因历史缓存或未触发写回而滞后，导致任务列表显示旧值。
                        try:
                            _season_total = int(sm.get('episode_count') or 0)
                        except Exception:
                            _season_total = 0
                        try:
                            _metrics_total = int(total_count or 0)
                        except Exception:
                            _metrics_total = 0
                        if _season_total > 0:
                            # seasons 有值则强制使用，避免 stale
                            total_count = _season_total
                        else:
                            # seasons 无值时，回退到 metrics（可能为 0）
                            total_count = _metrics_total
                        # 一致性强化：在“未到刷新时间”时，始终使用按有效日期统计的值覆盖/校正缓存，
                        # 避免出现提前计入当日集数的展示偏差
                        try:
                            _aired_effective = aired_by_show_season.get((int(tmdb_id), latest_sn))
                            if _aired_effective is not None:
                                if not allow_refresh:
                                    # 刷新时间之前：无条件采用有效日期口径
                                    aired_count = _aired_effective
                                else:
                                    # 刷新时间之后：若缓存为非当日或缺失，则采用有效日期口径回填
                                    _ua_date = None
                                    if _updated_at:
                                        _ua_date = datetime.fromtimestamp(int(_updated_at)).strftime('%Y-%m-%d')
                                    if ((_ua_date is None) or (_ua_date != today)):
                                        aired_count = _aired_effective
                        except Exception:
                            pass
                        if aired_count in (None, 0):
                            aired_count = aired_by_show_season.get((int(tmdb_id), latest_sn))
                    else:
                        # 未匹配到季：不计算该任务的季级数据
                        latest_sn = None
                        latest_season_name = ''
                        total_count = 0
                        aired_count = 0
            except Exception:
                pass

            if movie_task:
                # 电影统一用虚拟的单项“第一季”表示。它不受播出日期/时间影响，
                # 否则已转存的电影在未上映或缺少 release_date 时会错误显示为 0%。
                latest_sn = 1
                latest_season_name = '电影'
                total_count = 1
                aired_count = 1

            task_key = (task_name, _task_save_path(t))
            if task_key in transferred_by_task:
                transferred_count = transferred_by_task[task_key]

            # 本季 finale 检测：TMDB 给本季标了「本季大结局」即代表本季总集数已定
            # （大结局集号就是本季最终集数），总集数不再按「在播未知」的临时口径（+）展示。
            season_finale_episode = None
            has_finale = False
            try:
                if tmdb_id and latest_sn and not movie_task:
                    cur.execute(
                        """
                        SELECT MAX(CAST(episode_number AS INTEGER)) FROM episodes
                        WHERE tmdb_id=? AND season_number=? AND LOWER(COALESCE(type, '')) LIKE '%finale%'
                        """,
                        (int(tmdb_id), int(latest_sn))
                    )
                    _finale_row = cur.fetchone()
                    if _finale_row and _finale_row[0] is not None:
                        season_finale_episode = int(_finale_row[0])
                        has_finale = True
            except Exception:
                season_finale_episode = None
                has_finale = False
            # 总集数兜底：季表集数滞后于 finale 标记时，用大结局集号补齐
            try:
                if season_finale_episode and int(total_count or 0) < season_finale_episode:
                    total_count = season_finale_episode
            except Exception:
                pass

            # 将状态本地化：returning_series 用本地已播/总集数判断；其余走静态状态映射表
            try:
                raw = (status or '').strip()
                key = raw.lower().replace(' ', '_')
                if movie_task:
                    status = raw or '电影'
                elif key == 'returning_series':
                    # 新规则：存在 finale 类型 且 已播出集数 ≥ 本季总集数 => 本季终；否则 播出中
                    # finale 检测已前置（has_finale/season_finale_episode），此处直接使用
                    try:
                        aired = int(aired_count or 0)
                        total = int(total_count or 0)
                    except Exception:
                        aired, total = 0, 0

                    status = '本季终' if (has_finale and total > 0 and aired >= total) else '播出中'
                else:
                    # 纯静态映射，不构造 TMDBService（热路径上每个任务都会走到这里）
                    status = localize_show_status(raw)
            except Exception:
                pass

            # 手动已完结只覆盖当前任务，不修改 TMDB 节目本身，也不影响同节目的新季任务。
            if manual_status == 'ended':
                status = '已完结'
                terminal_reason = 'manual_ended'

            terminal_status = bool(
                movie_task
                or status in ('本季终', '已完结', '已取消', '已上映')
                or str(status or '').strip().lower().replace(' ', '_') in ('ended', 'canceled', 'cancelled')
            )
            terminal_task = cached_terminal or manual_status == 'ended' or terminal_status
            if not terminal_reason:
                if manual_status == 'ended':
                    terminal_reason = 'manual_ended'
                elif movie_task:
                    terminal_reason = 'movie'
                elif status == '本季终':
                    terminal_reason = 'season_final'
                elif status in ('已完结', '已取消', '已上映'):
                    terminal_reason = 'ended' if status == '已完结' else 'cancelled'
            raw_status_key = str(status or '').strip().lower().replace(' ', '_')
            is_count_provisional = bool(
                not movie_task
                and not terminal_task
                and status not in ('本季终', '已完结', '已取消')
                and raw_status_key not in ('ended', 'canceled', 'cancelled')
                # TMDB 已给本季标记大结局 → 总集数已定，不再是「在播未知总数」的临时口径
                and not has_finale
            )

            if cached_terminal:
                # 终态快照已经包含稳定的节目状态和当前季统计，跳过本次请求的动态重算结果。
                try:
                    latest_sn = int(display_cache.get('season_number'))
                except (TypeError, ValueError):
                    latest_sn = latest_sn or 1
                latest_season_name = display_cache.get('latest_season_name') or latest_season_name
                status = display_cache.get('matched_status') or status
                total_count = display_cache.get('total_count')
                aired_count = display_cache.get('aired_count')
                is_count_provisional = bool(display_cache.get('is_count_provisional') or 0)
                terminal_task = True
                terminal_reason = display_cache.get('terminal_reason') or terminal_reason or 'terminal'
                t['status_source'] = display_cache.get('status_source') or t.get('status_source') or 'tmdb'

            t['matched_status'] = status
            t['latest_season_name'] = latest_season_name
            t['manual_status'] = manual_status if manual_status == 'ended' else ''
            t['status_source'] = 'manual' if manual_status == 'ended' else ('tmdb' if tmdb_id else '')
            t['is_count_provisional'] = is_count_provisional
            t['is_terminal'] = bool(terminal_task)
            t['refresh_enabled'] = not bool(terminal_task)
            t['terminal_reason'] = terminal_reason

            # 仅在首次识别到终态时写入稳定展示快照；后续请求只读取快照。
            if (not cached_terminal) and tmdb_id and latest_sn:
                source_raw_status = (show_meta.get(int(tmdb_id), {}).get('status') or '')
                status_key = str(source_raw_status or '').strip().lower().replace(' ', '_')
                if manual_status == 'ended':
                    terminal_reason = 'manual_ended'
                elif movie_task:
                    terminal_reason = 'movie'
                elif status in ('已完结', '已取消') or status_key in ('ended', 'canceled', 'cancelled'):
                    terminal_reason = 'ended' if status_key == 'ended' or status == '已完结' else 'cancelled'
                elif status == '本季终':
                    terminal_reason = 'season_final'
                if terminal_reason:
                    try:
                        source_season_name = (season_meta.get((int(tmdb_id), int(latest_sn))) or {}).get('season_name') or ''
                        db.upsert_task_display_cache(
                            task_name,
                            _task_save_path(t),
                            tmdb_id=int(tmdb_id),
                            season_number=int(latest_sn),
                            content_type='movie' if movie_task else (t.get('content_type') or ''),
                            matched_show_name=t.get('matched_show_name') or '',
                            matched_year=t.get('matched_year') or '',
                            latest_season_name=latest_season_name,
                            matched_status=status,
                            total_count=int(total_count or 0),
                            aired_count=int(aired_count or 0),
                            is_terminal=True,
                            terminal_reason=terminal_reason,
                            status_source='manual' if manual_status == 'ended' else 'tmdb',
                            is_count_provisional=False,
                            refresh_enabled=False,
                            source_version=_task_display_source_version(
                                tmdb_id,
                                latest_sn,
                                'movie' if movie_task else (t.get('content_type') or ''),
                                source_raw_status,
                                total_count,
                                source_season_name,
                                manual_status,
                                False,
                            ),
                            finalized_at=int(time.time()),
                            updated_at=int(time.time()),
                        )
                    except Exception:
                        pass

            # 自动终态首次识别后，修正本次响应中的生命周期字段。
            t['is_terminal'] = bool(terminal_task)
            t['refresh_enabled'] = not bool(terminal_task)
            t['terminal_reason'] = terminal_reason

            # 后端兜底：当文件名无集序号但含日期时，尝试用 tmdb_id + season + air_date 推导已转存集数
            # 这样与前端展示口径一致，避免把 transferred_count 误写为 0
            try:
                _effective_transferred = int(transferred_count or 0)
            except Exception:
                _effective_transferred = 0

            # 保护：如果本次解析不到有效集数（_effective_transferred 为 0），
            # 且 metrics 中已经有缓存的 transferred_count > 0，则沿用缓存。
            # 缓存来源有二：转存记录解析（recompute）与保存目录实际文件回填（引擎），
            # 重建任务没有转存记录也能显示真实进度。用户清空/重置文件夹时，
            # 重置流程会删除指标行并触发重算归零，因此无需记录存在性门槛。
            # 缓存值超过已知总集数时视为脏数据（历史误解析/清理任务后串数据），不再粘滞沿用。
            _metrics_row_dirty = False
            try:
                if _cached_transferred not in (None, 0):
                    _dirty_total = int(total_count or 0)
                    if _dirty_total > 0 and int(_cached_transferred) > _dirty_total:
                        _metrics_row_dirty = True
            except Exception:
                _metrics_row_dirty = False
            try:
                if (not _effective_transferred) and (_cached_transferred not in (None, 0)):
                    if not _metrics_row_dirty:
                        _effective_transferred = int(_cached_transferred or 0)
            except Exception:
                pass

            if (not _effective_transferred) and task_name and tmdb_id and latest_sn:
                try:
                    # 取当前任务自己的最近转存记录，解析出日期；同名任务不能共用记录。
                    rdb2 = RecordDB()
                    cur2 = rdb2.conn.cursor()
                    _lt, _best = _latest_transfer_for_task(
                        cur2, t, same_name_counts.get(task_name, 1)
                    )
                    rdb2.close()

                    if _best:
                        _name_wo_ext = os.path.splitext(_best)[0]
                        _processed = process_season_episode_info(_name_wo_ext, task_name)
                        _parsed = TaskExtractor().extract_progress_from_latest_file(_processed)
                        if _parsed and (not _parsed.get('episode_number')) and _parsed.get('air_date'):
                            _air_date = _parsed.get('air_date')
                            # 用 tmdb_id + season + air_date 查找当天对应的最大集号
                            cur.execute(
                                """
                                SELECT MAX(CAST(episode_number AS INTEGER))
                                FROM episodes
                                WHERE tmdb_id = ? AND season_number = ? AND air_date = ?
                                """,
                                (int(tmdb_id), int(latest_sn), _air_date)
                            )
                            _res = cur.fetchone()
                            if _res and _res[0] is not None:
                                _effective_transferred = int(_res[0])
                except Exception:
                    pass

            t['season_counts'] = {
                'transferred_count': _effective_transferred,
                'aired_count': aired_count or 0,
                'total_count': total_count or 0,
                'is_count_provisional': bool(is_count_provisional),
                'is_terminal': bool(terminal_task),
                'manual_status': manual_status if manual_status == 'ended' else '',
                'status_source': t.get('status_source') or '',
            }
            # 写回 season_metrics（以该任务自身匹配到的季号为键；无匹配则跳过）
            # 指标行是脏数据（已转存数超过总集数）时即使是终态任务也允许覆写，让脏值自愈
            try:
                if ((not terminal_task) or _metrics_row_dirty) and tmdb_id and latest_sn:
                    from time import time as _now
                    # 计算进度百分比：以 min(aired, total) 为分母；分母<=0 则为 0
                    try:
                        _trans = int(_effective_transferred or 0)
                        _aired = int(aired_count or 0)
                        _total = int(total_count or 0)
                        denom = min(_aired, _total)
                        progress_pct = (100 * min(_trans, denom) // denom) if denom > 0 else 0
                    except Exception:
                        progress_pct = 0
                    CalendarDB().upsert_season_metrics(int(tmdb_id), int(latest_sn), int(_effective_transferred or 0), int(aired_count or 0), int(total_count or 0), int(progress_pct), int(_now()))
            except Exception:
                pass
            try:
                if ((not terminal_task) or _metrics_row_dirty) and task_name and tmdb_id and latest_sn:
                    from time import time as _now
                    # 同一套百分比口径
                    try:
                        _trans = int(_effective_transferred or 0)
                        _aired = int(aired_count or 0)
                        _total = int(total_count or 0)
                        denom = min(_aired, _total)
                        progress_pct = (100 * min(_trans, denom) // denom) if denom > 0 else 0
                    except Exception:
                        progress_pct = 0
                    CalendarDB().upsert_task_metrics(
                        task_name, int(tmdb_id), int(latest_sn), int(_effective_transferred or 0),
                        int(progress_pct), int(_now()), save_path=_task_save_path(t)
                    )
            except Exception:
                pass
            
            # 补充最新季号给前端（用于下一集查找逻辑）
            if latest_sn:
                t['latest_season_number'] = int(latest_sn)

            # 任务自身声明的季号（任务名 > 保存路径 > 命名模板），不依赖 TMDB 匹配，
            # 供前端在任务列表标注「第N季」，区分同名/同剧的多季任务
            try:
                t['task_season_number'] = TaskExtractor().extract_season_number_from_task({
                    'taskname': t.get('task_name') or t.get('taskname') or '',
                    'savepath': t.get('save_path') or t.get('savepath') or '',
                    'replace': t.get('replace') or '',
                    'episode_naming': t.get('episode_naming') or '',
                })
            except Exception:
                t['task_season_number'] = None

            enriched.append(t)
        return enriched
    except Exception:
        return tasks_info

# 内部：根据任务重新计算转存进度，并写回 metrics 与推送变更。
# task_or_name 可以是完整任务对象；传入同名字符串时会为所有同名任务分别重算。
def recompute_task_metrics_and_notify(task_or_name) -> bool:
    try:
        tasks = (config_data or {}).get('tasklist', []) if isinstance(config_data, dict) else []
        if isinstance(task_or_name, dict):
            tgt = task_or_name
            task_name = _task_name(tgt)
        else:
            task_name = str(task_or_name or '').strip()
            matches = [t for t in tasks if _task_name(t) == task_name]
            if len(matches) > 1:
                return all(recompute_task_metrics_and_notify(t) for t in matches)
            tgt = matches[0] if matches else None
        if not task_name or not tgt:
            return False
        rdb = RecordDB()
        cursor = rdb.conn.cursor()
        same_name_count = sum(1 for task in tasks if _task_name(task) == task_name) or 1
        latest_time, latest_file = _latest_transfer_for_task(cursor, tgt, same_name_count)
        rdb.close()

        ep_no = None
        parsed_air_date = None
        if latest_file:
            try:
                extractor = TaskExtractor()
                # 使用 process_season_episode_info 处理文件名（与 enrich_tasks_with_calendar_meta 保持一致）
                name_wo_ext = os.path.splitext(latest_file)[0]
                processed = process_season_episode_info(name_wo_ext, task_name)
                parsed = extractor.extract_progress_from_latest_file(processed)
                if parsed and parsed.get('episode_number') is not None:
                    ep_no = int(parsed.get('episode_number'))
                elif parsed and parsed.get('air_date'):
                    # 暂存日期，待解析出 tmdb_id 与 season 后据此推导集号
                    parsed_air_date = parsed.get('air_date')
            except Exception:
                ep_no = None

        cal_db = CalendarDB()
        cur = cal_db.conn.cursor()
        # 仅从任务配置解析 tmdb 与季号：强制要求 matched_latest_season_number 存在，否则视为未匹配
        tmdb_id = None
        season_no = None
        movie_task = is_movie_task(tgt) if tgt else False
        if tgt:
            try:
                match = ((tgt.get('calendar_info') or {}).get('match') or {})
            except Exception:
                match = {}
            # tmdb_id 必须来自匹配信息
            try:
                if match.get('tmdb_id'):
                    tmdb_id = int(match.get('tmdb_id'))
            except Exception:
                tmdb_id = None
            # 优先使用任务视图中的有效季号，随后回退到匹配信息中的季号。
            try:
                season_value = tgt.get('matched_latest_season_number') or match.get('latest_season_number')
                if season_value is not None:
                    v = int(season_value)
                    if v > 0:
                        season_no = v
            except Exception:
                season_no = None
        # 未匹配则跳过
        if tmdb_id is None or season_no is None or int(season_no) <= 0:
            return False

        from time import time as _now
        now_ts = int(_now())
        if movie_task:
            # 电影只有一个内容项，不能依赖文件名中的集号推算进度。
            transferred = 1 if latest_time else 0
            progress_pct = 100 if transferred else 0
            cal_db.upsert_season_metrics(tmdb_id, season_no, transferred, 1, 1, progress_pct, now_ts)
            cal_db.upsert_task_metrics(
                task_name, tmdb_id, season_no, transferred, progress_pct, now_ts,
                save_path=_task_save_path(tgt)
            )
            try:
                notify_calendar_changed('transfer_update')
            except Exception:
                pass
            return True

        # 若仅有日期但无集号，尝试用 tmdb_id + season + air_date 推导集号
        if ep_no is None and parsed_air_date:
            try:
                cur.execute(
                    """
                    SELECT MAX(CAST(episode_number AS INTEGER))
                    FROM episodes
                    WHERE tmdb_id = ? AND season_number = ? AND air_date = ?
                    """,
                    (int(tmdb_id), int(season_no), parsed_air_date)
                )
                _row = cur.fetchone()
                if _row and _row[0] is not None:
                    ep_no = int(_row[0])
            except Exception:
                pass

        # 更新 task_metrics 的 transferred_count
        if ep_no is not None:
            cal_db.upsert_task_metrics(
                task_name, tmdb_id, season_no, ep_no, None, now_ts,
                save_path=_task_save_path(tgt)
            )

        # 读取 season_metrics/或动态计算，写回 progress_pct
        try:
            # 获取 aired/total
            metrics = cal_db.get_season_metrics(tmdb_id, season_no) or {}
            aired = metrics.get('aired_count')
            total = metrics.get('total_count')
            if aired in (None, 0) or total in (None, 0):
                # 动态回退：使用 is_episode_aired 逐集判断计算已播出集数（考虑播出时间）
                # 修复：不再使用简单的日期比较，而是逐集调用 is_episode_aired 判断是否已播出
                try:
                    from zoneinfo import ZoneInfo as _ZoneInfo
                    local_tz = _ZoneInfo(_get_local_timezone())
                    now_local_dt = datetime.now(local_tz)
                except Exception:
                    now_local_dt = datetime.now()
                aired = compute_aired_count_by_episode_check(tmdb_id, season_no, now_local_dt)
                cur.execute('SELECT episode_count FROM seasons WHERE tmdb_id=? AND season_number=?', (tmdb_id, season_no))
                row2 = cur.fetchone()
                total = int((row2 or [0])[0]) if row2 else 0
            trans = int(ep_no or 0)
            denom = min(int(aired or 0), int(total or 0))
            progress_pct = (100 * min(trans, denom) // denom) if denom > 0 else 0
            # 更新 season_metrics 时，需要传入 transferred_count（已转存集数），不能传 None
            cal_db.upsert_season_metrics(tmdb_id, season_no, trans, aired, total, progress_pct, now_ts)
            cal_db.upsert_task_metrics(
                task_name, tmdb_id, season_no, trans, progress_pct, now_ts,
                save_path=_task_save_path(tgt)
            )
        except Exception:
            pass

        try:
            notify_calendar_changed('transfer_update')
        except Exception:
            pass
        return True
    except Exception:
        return False


def register_metrics_sync_routes(app):
    @app.route('/api/calendar/metrics/sync_task', methods=['POST'])
    def api_sync_task_metrics():
        try:
            data = request.get_json(silent=True) or {}
            task_name = data.get('task_name') or request.args.get('task_name')
            save_path = normalize_save_path(data.get('save_path') or request.args.get('save_path') or '')
            target = next(
                (
                    task for task in ((config_data or {}).get('tasklist', []) if isinstance(config_data, dict) else [])
                    if _task_name(task) == str(task_name or '').strip()
                    and (not save_path or _task_save_path(task) == save_path)
                ),
                None,
            )
            if save_path and target is None:
                return jsonify({"success": False, "message": "任务路径已变更"})
            ok = recompute_task_metrics_and_notify(target or task_name)
            return jsonify({'success': bool(ok)})
        except Exception as e:
            return jsonify({'success': False, 'message': str(e)})

def process_season_episode_info(filename, task_name=None):
    """
    处理文件名中的季数和集数信息

    Args:
        filename: 文件名（不含扩展名）
        task_name: 可选的任务名称，用于判断是否已包含季数信息

    Returns:
        处理后的显示名称
    """

    def task_contains_season_info(task_name):
        """
        判断任务名称中是否包含季数信息
        """
        if not task_name:
            return False

        # 清理任务名称中的连续空格和特殊符号
        clean_name = task_name.replace('\u3000', ' ').replace('\t', ' ')
        clean_name = re.sub(r'\s+', ' ', clean_name).strip()

        # 匹配常见的季数格式
        season_patterns = [
            r'^(.*?)[\s\.\-_]+S\d+$',  # 黑镜 - S07、折腰.S01、音你而来-S02
            r'^(.*?)[\s\.\-_]+Season\s*\d+$',  # 黑镜 - Season 1
            r'^(.*?)\s+S\d+$',  # 快乐的大人 S02
            r'^(.*?)[\s\.\-_]+S\d+E\d+$',  # 处理 S01E01 格式
            r'^(.*?)\s+第\s*\d+\s*季$',  # 处理 第N季 格式
            r'^(.*?)[\s\.\-_]+第\s*\d+\s*季$',  # 处理 - 第N季 格式
            r'^(.*?)\s+第[一二三四五六七八九十零]+季$',  # 处理 第一季、第二季 格式
            r'^(.*?)[\s\.\-_]+第[一二三四五六七八九十零]+季$',  # 处理 - 第一季、- 第二季 格式
        ]

        for pattern in season_patterns:
            if re.match(pattern, clean_name, re.IGNORECASE):
                return True

        return False

    # 匹配 SxxExx 格式（不区分大小写）
    # 支持 S1E1, S01E01, s13e10, S100E1000 等格式
    season_episode_match = re.search(r'[Ss](\d+)[Ee](\d+)', filename)
    if season_episode_match:
        season = season_episode_match.group(1).zfill(2)  # 确保两位数
        episode = season_episode_match.group(2).zfill(2)  # 确保两位数

        # 如果任务名称中已包含季数信息，只显示集数
        if task_contains_season_info(task_name):
            return f"E{episode}"
        else:
            return f"S{season}E{episode}"

    # 匹配只有 Exx 或 EPxx 格式（不区分大小写）
    # 支持 E1, E01, EP1, EP01, e10, ep10, E1000 等格式
    episode_only_match = re.search(r'[Ee][Pp]?(\d+)', filename)
    if episode_only_match:
        episode = episode_only_match.group(1).zfill(2)  # 确保两位数
        return f"E{episode}"

    # 整段文件名为纯数字时视为集号（例如尚未重命名为 E29 的 29.mkv），与 extract_progress 逻辑一致
    _pure_digit = re.fullmatch(r'(\d{1,4})', filename.strip())
    if _pure_digit:
        _n = int(_pure_digit.group(1))
        if 1 <= _n <= 9999:
            episode = str(_n).zfill(2)
            return f"E{episode}"

    # 如果没有匹配到季数集数信息，检查是否需要去除与任务名称相同的前缀
    if task_name:
        task_name_clean = task_name.strip()

        # 首先尝试完整任务名匹配
        if filename.startswith(task_name_clean):
            # 去除任务名前缀
            remaining = filename[len(task_name_clean):].strip()

            # 如果剩余部分以常见分隔符开头，也去除分隔符
            separators = [' - ', ' · ', '.', '_', '-', ' ']
            for sep in separators:
                if remaining.startswith(sep):
                    remaining = remaining[len(sep):].strip()
                    break

            # 如果剩余部分不为空，返回剩余部分；否则返回原文件名
            return remaining if remaining else filename

        # 如果完整任务名不匹配，尝试提取剧名部分进行匹配
        # 匹配常见的季数格式，提取剧名部分
        season_patterns = [
            r'^(.*?)[\s\.\-_]+S\d+$',  # 你好，星期六 - S04
            r'^(.*?)[\s\.\-_]+Season\s*\d+$',  # 黑镜 - Season 1
            r'^(.*?)\s+S\d+$',  # 快乐的大人 S02
            r'^(.*?)[\s\.\-_]+S\d+E\d+$',  # 处理 S01E01 格式
            r'^(.*?)\s+第\s*\d+\s*季$',  # 处理 第N季 格式
            r'^(.*?)[\s\.\-_]+第\s*\d+\s*季$',  # 处理 - 第N季 格式
            r'^(.*?)\s+第[一二三四五六七八九十零]+季$',  # 处理 第一季、第二季 格式
            r'^(.*?)[\s\.\-_]+第[一二三四五六七八九十零]+季$',  # 处理 - 第一季、- 第二季 格式
        ]

        for pattern in season_patterns:
            match = re.match(pattern, task_name_clean, re.IGNORECASE)
            if match:
                show_name = match.group(1).strip()
                # 去除末尾可能残留的分隔符
                show_name = re.sub(r'[\s\.\-_]+$', '', show_name)

                # 检查文件名是否以剧名开头
                if filename.startswith(show_name):
                    # 去除剧名前缀
                    remaining = filename[len(show_name):].strip()

                    # 如果剩余部分以常见分隔符开头，也去除分隔符
                    separators = [' - ', ' · ', '.', '_', '-', ' ']
                    for sep in separators:
                        if remaining.startswith(sep):
                            remaining = remaining[len(sep):].strip()
                            break

                    # 如果剩余部分不为空，返回剩余部分；否则返回原文件名
                    return remaining if remaining else filename

    # 如果没有匹配到季数集数信息，且没有找到相同前缀，返回原文件名
    return filename

# 导入拼音排序工具
from utils.pinyin_sort import get_filename_pinyin_sort_key


def get_app_ver():
    BUILD_SHA = os.environ.get("BUILD_SHA", "")
    BUILD_TAG = os.environ.get("BUILD_TAG", "")
    if BUILD_TAG[:1] == "v":
        return BUILD_TAG
    elif BUILD_SHA:
        return f"{BUILD_TAG}({BUILD_SHA[:7]})"
    else:
        return "dev"


# 文件路径
PYTHON_PATH = "python3" if os.path.exists("/usr/bin/python3") else "python"
SCRIPT_PATH = os.environ.get("SCRIPT_PATH", "./quark_auto_save.py")
CONFIG_PATH = os.environ.get("CONFIG_PATH", "./config/quark_config.json")
PLUGIN_FLAGS = os.environ.get("PLUGIN_FLAGS", "")
DEBUG = os.environ.get("DEBUG", "false").lower() == "true"
# 从环境变量获取端口，默认为5005
PORT = int(os.environ.get("PORT", "5005"))
LOG_DIR = os.path.join(parent_dir, "config", "logs")
LOG_FILE_PATH = os.path.join(LOG_DIR, "runtime.log")
MAX_RUNTIME_LOG_LINES = 2000
# 运行日志尾部倒读的块大小：256KB 约 3400 行，一次读块通常就能覆盖一天的日志窗口
_RUNTIME_LOG_TAIL_CHUNK = 256 * 1024
RUNTIME_LOG_PATTERN = re.compile(
    r'^\[(?P<timestamp>\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\[(?P<level>[A-Z]+)\]\s?(?P<message>.*)$'
)
# 字节级时间戳正则：倒读时直接在 bytes 上判断时间，避免整行 decode 与 strptime 的开销
_RUNTIME_LOG_TS_BYTES = re.compile(rb'^\[(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})\]')
os.makedirs(LOG_DIR, exist_ok=True)

config_data = {}
task_plugins_config_default = {}

# 文件列表缓存
file_list_cache = {}
cache_lock = Lock()
# 总览分享验链：同一时刻只跑一轮，避免任务列表重复进入时叠打夸克接口
_overview_share_refresh_lock = Lock()

# 默认性能参数（如果配置中没有设置）
DEFAULT_PERFORMANCE_CONFIG = {
    "api_page_size": 200,
    "cache_expire_time": 30
}

def get_performance_config():
    """获取性能配置参数"""
    try:
        if config_data and "file_performance" in config_data:
            perf_config = config_data["file_performance"]
            # 确保所有值都是整数类型
            result = {}
            for key, default_value in DEFAULT_PERFORMANCE_CONFIG.items():
                try:
                    result[key] = int(perf_config.get(key, default_value))
                except (ValueError, TypeError):
                    result[key] = default_value
            return result
    except Exception as e:
        print(f"获取性能配置失败: {e}")
    return DEFAULT_PERFORMANCE_CONFIG

def cleanup_expired_cache():
    """清理所有过期缓存"""
    current_time = time.time()
    perf_config = get_performance_config()
    cache_expire_time = perf_config.get("cache_expire_time", 30)

    with cache_lock:
        expired_keys = [k for k, (_, t) in file_list_cache.items() if current_time - t > cache_expire_time]
        for k in expired_keys:
            del file_list_cache[k]
        return len(expired_keys)

app = Flask(__name__)
app.config["APP_VERSION"] = get_app_ver()
app.secret_key = "ca943f6db6dd34823d36ab08d8d6f65d"
try:
    register_metrics_sync_routes(app)
except Exception:
    pass
app.config["SESSION_COOKIE_NAME"] = "QUARK_AUTO_SAVE_X_SESSION"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=31)
# 配置会话 cookie 以确保持久化
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# SESSION_COOKIE_SECURE 将通过 before_request 钩子动态设置，以同时支持 HTTP 和 HTTPS
app.json.ensure_ascii = False
app.json.sort_keys = False
app.jinja_env.variable_start_string = "[["
app.jinja_env.variable_end_string = "]]"

# 注册 AVIF MIME 类型，确保静态路由能正确返回 Content-Type
try:
    import mimetypes
    mimetypes.add_type('image/avif', '.avif')
except Exception:
    pass

# ---- Aired count safeguard: 极简按需校正 ----
def _aired_stamp_path():
    try:
        return os.path.abspath(os.path.join(app.root_path, '..', 'config', '.aired_done'))
    except Exception:
        return '.aired_done'

def _read_aired_effective_stamp():
    try:
        p = _aired_stamp_path()
        if os.path.exists(p):
            with open(p, 'r', encoding='utf-8') as f:
                return (f.read() or '').strip()
    except Exception:
        pass
    return ''

def _write_aired_effective_stamp(effective_date_str: str):
    try:
        p = _aired_stamp_path()
        with open(p, 'w', encoding='utf-8') as f:
            f.write(str(effective_date_str or ''))
    except Exception:
        pass

def ensure_today_aired_done_if_due_once(trigger_reason: str = ''):
    """仅在需要时、且至多每日一次按需补算。无定时轮询，无高频检查。"""
    global _aired_on_demand_checked_date
    try:
        # 直接使用今天的日期作为标记（现在集的播出日期已经是本地日期，不需要通过播出集数刷新时间限制）
        from datetime import datetime as _dt
        now = _dt.now()
        today = now.strftime('%Y-%m-%d')
        # 进程内已检查过今日，直接跳过
        if _aired_on_demand_checked_date == today:
            return
        # 仅当已过刷新时间时才允许补算（避免提前）
        perf = config_data.get('performance', {}) if isinstance(config_data, dict) else {}
        time_str = perf.get('aired_refresh_time', '00:00')
        try:
            hh, mm = [int(x) for x in time_str.split(':')]
            allow = (now.hour > hh) or (now.hour == hh and now.minute >= mm)
        except Exception:
            allow = True
        if not allow:
            # 未到刷新点，不做任何事
            return
        # 已记录的上次完成日期
        stamped = _read_aired_effective_stamp()
        if stamped != today:
            # 需要补算一次
            logging.debug(f"检测到当日尚未生效（触发:{trigger_reason or 'on_demand'}），执行一次补偿刷新…")
            recompute_all_seasons_aired_daily()
            # 成功后 recompute 内部会写 stamp；此处将进程内记为已检查，避免多次触发
            _aired_on_demand_checked_date = today
        else:
            # 已完成，标记今日已检查，避免重复
            _aired_on_demand_checked_date = today
    except Exception:
        pass


def _is_after_refresh_time(now_dt):
    try:
        perf = config_data.get('performance', {}) if isinstance(config_data, dict) else {}
        time_str = perf.get('aired_refresh_time', '00:00')
        hh, mm = [int(x) for x in time_str.split(':')]
        return (now_dt.hour > hh) or (now_dt.hour == hh and now_dt.minute >= mm)
    except Exception:
        return True

def _is_today_aired_done() -> bool:
    try:
        from datetime import datetime as _dt
        now = _dt.now()
        if not _is_after_refresh_time(now):
            return False
        # 直接使用今天的日期作为标记（现在集的播出日期已经是本地日期，不需要通过播出集数刷新时间限制）
        today = now.strftime('%Y-%m-%d')
        stamped = _read_aired_effective_stamp()
        return stamped == today
    except Exception:
        return False


def _schedule_aired_retry_in(minutes_delay: int = 10):
    try:
        from datetime import datetime as _dt, timedelta as _td
        # 移除已有的重试任务，避免重复堆积
        try:
            scheduler.remove_job('daily_aired_retry')
        except Exception:
            pass
        run_at = _dt.now() + _td(minutes=max(1, int(minutes_delay)))
        scheduler.add_job(
            func=lambda: recompute_all_seasons_aired_daily(),
            trigger=DateTrigger(run_date=run_at),
            id='daily_aired_retry',
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        if scheduler.state == 0:
            scheduler.start()
        logging.debug(f"已安排播出集数补偿重试任务，时间 {run_at.strftime('%Y-%m-%d %H:%M')}" )
    except Exception as e:
        logging.warning(f"安排播出集数补偿重试任务失败: {e}")

def _schedule_show_retry_in(tmdb_id: int, minutes_delay: int = 10):
    """为单个节目安排播出进度刷新重试任务"""
    try:
        from datetime import datetime as _dt, timedelta as _td
        job_id = f'show_aired_retry_{tmdb_id}'
        # 移除已有的重试任务，避免重复堆积
        try:
            scheduler.remove_job(job_id)
        except Exception:
            pass
        run_at = _dt.now() + _td(minutes=max(1, int(minutes_delay)))
        scheduler.add_job(
            func=lambda _tid=int(tmdb_id): recompute_show_aired_progress(_tid),
            trigger=DateTrigger(run_date=run_at),
            id=job_id,
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        if scheduler.state == 0:
            scheduler.start()
        logging.debug(f"已安排节目播出进度补偿重试任务 tmdb_id={tmdb_id}，时间 {run_at.strftime('%Y-%m-%d %H:%M')}" )
    except Exception as e:
        logging.warning(f"安排节目播出进度补偿重试任务失败 tmdb_id={tmdb_id}: {e}")

# 是否为 Flask 主服务进程（仅该进程输出某些提示）
IS_FLASK_SERVER_PROCESS = False

scheduler = BackgroundScheduler(
    job_defaults={
        # 允许在系统唤醒后补偿执行全部错过的任务
        "misfire_grace_time": None,
        # 休眠期间即便错过多次触发，也仅补偿执行一次，避免堆积
        "coalesce": True,
    }
)

# 定时任务进程/线程跟踪：用于检测和清理未完成的任务
_crontab_task_process = None  # 定时运行全部任务的进程对象
_calendar_refresh_thread = None  # 追剧日历自动刷新的线程对象
_emby_refresh_thread = None  # Emby 媒体库缓存自动刷新的线程对象
_feiniu_refresh_thread = None  # 飞牛影视媒体库缓存自动刷新的线程对象
# 记录每日任务上次生效的时间，避免重复日志
_daily_aired_last_time_str = None
_calendar_refresh_last_interval = None
_emby_refresh_last_interval = None
_feiniu_refresh_last_interval = None
_last_crontab = None
_last_crontab_delay = None
_aired_on_demand_checked_date = None  # 本进程内，当天是否已进行过一次按需检查
logging.basicConfig(
    level=logging.DEBUG if DEBUG else logging.INFO,
    format="[%(asctime)s][%(levelname)s] %(message)s",
    datefmt="%m-%d %H:%M:%S",
)
# 降低第三方网络库的重试噪音：将 urllib3/requests 的日志调为 ERROR，并把"Retrying ..."消息降级为 DEBUG
try:
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    logging.getLogger("requests").setLevel(logging.ERROR)

    class _RetryWarningToDebug(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            try:
                msg = str(record.getMessage())
                if "Retrying (Retry(" in msg or "Retrying (" in msg:
                    # 将此条记录的等级降到 DEBUG
                    record.levelno = logging.DEBUG
                    record.levelname = "DEBUG"
            except Exception:
                pass
            return True

    _urllib3_logger = logging.getLogger("urllib3.connectionpool")
    _urllib3_logger.addFilter(_RetryWarningToDebug())
except Exception:
    pass
# 添加过滤器，过滤HTTP访问日志（格式：IP - - [时间] "METHOD /path HTTP/1.1" 状态码）
class _HTTPAccessLogFilter(logging.Filter):
    """过滤HTTP访问日志，避免输出到日志文件"""
    # 明文端口收到 TLS 握手 / 非 HTTP 字节时，http.server 会以 400 记录：
    #   code 400, message Bad request version ('À\x13À')
    #   code 400, message Bad HTTP/0.9 request type ('\x16\x03\x01...')
    #   code 400, message Bad request syntax ('\x16\x03\x01...')
    # 这类记录来自协议错配或端口扫描，不含任何业务信息，不应写入运行日志。
    _BAD_REQUEST_RE = re.compile(
        r'code 400, message Bad (request version|request syntax|HTTP/0\.9 request type)'
    )

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = str(record.getMessage())
            # 匹配HTTP访问日志格式：IP - - [时间] "METHOD /path HTTP/1.1" 状态码
            if re.match(r'^\d+\.\d+\.\d+\.\d+\s+-\s+-\s+\[.*?\]\s+"(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+.*?\s+HTTP/1\.\d"\s+\d+', msg):
                return False  # 过滤掉HTTP访问日志
            if self._BAD_REQUEST_RE.search(msg):
                return False  # 过滤掉协议错配产生的 400 坏请求记录
        except Exception:
            pass
        return True

# 过滤werkzeug日志输出（包括HTTP访问日志）
# 无论是否DEBUG模式，都禁用werkzeug的访问日志，只保留ERROR级别以上的日志
_werkzeug_logger = logging.getLogger("werkzeug")
_werkzeug_logger.setLevel(logging.ERROR)
# 将过滤器添加到werkzeug日志记录器，过滤HTTP访问日志
try:
    _werkzeug_logger.addFilter(_HTTPAccessLogFilter())
except Exception:
    pass

# 将过滤器也添加到根日志记录器，确保所有HTTP访问日志都被过滤
try:
    _root_logger = logging.getLogger()
    _root_logger.addFilter(_HTTPAccessLogFilter())
except Exception:
    pass

# 静音 APScheduler 的普通信息日志，避免 "Adding job tentatively" 等噪音
try:
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
except Exception:
    pass

# 统一所有已有处理器（包括 werkzeug、apscheduler）的日志格式
_root_logger = logging.getLogger()
_standard_formatter = logging.Formatter(
    fmt="[%(asctime)s][%(levelname)s] %(message)s",
    datefmt="%m-%d %H:%M:%S",
)
for _handler in list(_root_logger.handlers):
    try:
        _handler.setFormatter(_standard_formatter)
    except Exception:
        pass

for _name in ("werkzeug", "apscheduler", "gunicorn.error", "gunicorn.access"):
    _logger = logging.getLogger(_name)
    for _handler in list(_logger.handlers):
        try:
            _handler.setFormatter(_standard_formatter)
        except Exception:
            pass

# 写入运行日志文件，便于前端实时查看
try:
    _runtime_log_handler = RotatingFileHandler(
        LOG_FILE_PATH,
        maxBytes=5 * 1024 * 1024,
        backupCount=2,
        encoding="utf-8"
    )
    _runtime_log_handler.setFormatter(_standard_formatter)
    _root_logger.addHandler(_runtime_log_handler)
except Exception as e:
    logging.warning(f"初始化运行日志文件处理器失败: {e}")


# ---------------------------------------------------------------------------
# 修复后自动重跑：用户换掉失效/出错的分享链接并保存时，后台立刻跑一次该任务
# ---------------------------------------------------------------------------
# 换链保存后任务本身已经从「待处理」里消失，若只等定时任务，用户会以为没生效。
# 这里在保存落盘后异步跑一次单任务（复用 /run_script_now 的 TASKLIST 通道），
# 结果通过 running log + SSE 回传，页面上「待处理」数字会随之收敛。
_auto_rerun_lock = Lock()
_auto_rerun_pending = {}   # 任务名 -> {task, reason, original_index}：同一任务只保留一次待跑
_auto_rerun_thread = None


def _task_needs_auto_rerun(task_name, save_path=None, now=None):
    """该任务是否仍有未解决的运行期错误（换链后自动重跑只针对这些任务）。"""
    try:
        db = CalendarDB()
        try:
            rows = db.get_task_errors() or []
        finally:
            try:
                db.close()
            except Exception:
                pass
    except Exception as exc:
        logging.debug(f"自动重跑：读取任务错误登记失败: {exc}")
        return False
    name = str(task_name or "").strip()
    if not name:
        return False
    want_path = normalize_save_path(save_path or "")
    for row in rows:
        if str(row.get("taskname") or "").strip() != name:
            continue
        row_path = normalize_save_path(row.get("save_path") or "")
        # 路径为空的历史行：任务名唯一时同样算未解决
        if not want_path or not row_path or row_path == want_path:
            return True
    return False


def _build_single_task_payload(task):
    """构造 TASKLIST 环境变量用的单任务载荷（与 /run_script_now 同口径）。"""
    if not isinstance(task, dict):
        return None
    payload = {k: v for k, v in task.items() if k not in ("runweek", "enddate")}
    if not (payload.get("taskname") or payload.get("task_name")):
        return None
    return payload


def _run_single_task_once(task, reason="", original_index=None):
    """同步跑一次单任务（阻塞到子进程结束），日志走运行日志。

    这是自动重跑的最小实现：不做重试，失败由下一轮登记继续提示。
    """
    payload = _build_single_task_payload(task)
    if not payload:
        logging.warning(f"自动重跑跳过：任务数据不完整（{reason}）")
        return False
    task_name = payload.get("taskname") or payload.get("task_name") or ""
    process_env = os.environ.copy()
    process_env["PYTHONIOENCODING"] = "utf-8"
    process_env["TASKLIST"] = json.dumps([payload], ensure_ascii=False)
    # 单任务重跑要忽略执行周期/进度限制，否则刚修好的任务可能又被周期挡回去
    process_env["IGNORE_EXECUTION_RULES"] = "1"
    if original_index is not None:
        process_env["ORIGINAL_TASK_INDEX"] = str(original_index)
    command = [PYTHON_PATH, "-u", SCRIPT_PATH, CONFIG_PATH]
    logging.info(f"🔄 自动重跑任务 [{task_name}]（{reason or '换链修复'}）")
    last_was_empty = False
    process = None
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=process_env,
        )
        for line in iter(process.stdout.readline, ""):
            stripped_line = line.rstrip()
            is_empty = not stripped_line
            if is_empty and last_was_empty:
                continue
            if is_empty:
                logging.info("")
                last_was_empty = True
            else:
                _log_subprocess_line(stripped_line)
                last_was_empty = False
        returncode = process.wait()
        if returncode == 0:
            logging.info(f">>> 自动重跑任务 [{task_name}] 执行成功")
        else:
            logging.warning(f">>> 自动重跑任务 [{task_name}] 执行完成但返回非零退出码: {returncode}")
        return returncode == 0
    except Exception as exc:
        logging.warning(f">>> 自动重跑任务 [{task_name}] 执行异常: {exc}")
        return False
    finally:
        try:
            if process is not None and process.stdout is not None:
                process.stdout.close()
        except Exception:
            pass
        # 无论成功失败都通知前端刷新「待处理」数字
        try:
            notify_calendar_changed('manual_task_completed')
        except Exception:
            pass


def _detect_shareurl_fixed_tasks(old_task_map_snapshot):
    """找出「这次保存换了分享链接、且原本确实待处理」的任务。

    判定条件（都要满足才算修好，避免用户顺手换个链接就平白跑一次转存）：
      - 旧链接与新链接都存在且不同；
      - 旧链接当时被判失效（shareurl_ban），或该任务仍挂着运行期错误登记。

    返回任务 dict 列表，并顺手清掉这些任务的历史错误登记——
    换链本身就是「用户已修复」，总览不必等任务跑完才收敛。
    """
    try:
        old_map = old_task_map_snapshot or {}
    except Exception:
        return []
    if not old_map:
        return []
    current_tasks = [t for t in (config_data.get("tasklist") or []) if isinstance(t, dict)]
    current_by_name = {}
    for task in current_tasks:
        name = (task.get("taskname") or task.get("task_name") or "").strip()
        if name:
            current_by_name[name] = task
    fixed = []
    cleared = 0
    for name, info in old_map.items():
        task = current_by_name.get(name)
        if not task:
            continue  # 任务被删掉了，交给删除清理流程
        new_url = (task.get("shareurl") or "").strip()
        old_url = (info.get("shareurl") or "").strip()
        if not old_url or not new_url or old_url == new_url:
            continue
        save_path = task.get("savepath") or task.get("save_path") or ""
        was_banned = bool(str(info.get("shareurl_ban") or "").strip())
        has_error = _task_needs_auto_rerun(name, save_path)
        if not (was_banned or has_error):
            continue
        fixed.append(task)
        try:
            db = CalendarDB()
            try:
                cleared += int(db.clear_task_error(name, save_path=save_path or None) or 0)
            finally:
                try:
                    db.close()
                except Exception:
                    pass
        except Exception as exc:
            logging.debug(f"换链后清除任务错误登记失败（{name}）: {exc}")
    if cleared:
        try:
            notify_calendar_changed("task_error")
        except Exception:
            pass
    return fixed


def _auto_rerun_worker():
    """后台线程：串行消费待重跑任务，避免同时起多个子进程打爆夸克接口。"""
    global _auto_rerun_thread
    while True:
        with _auto_rerun_lock:
            if not _auto_rerun_pending:
                _auto_rerun_thread = None
                return
            name = next(iter(_auto_rerun_pending))
            item = _auto_rerun_pending.pop(name)
        try:
            _run_single_task_once(
                item.get("task"), reason=item.get("reason"), original_index=item.get("original_index")
            )
        except Exception as exc:
            logging.warning(f"自动重跑任务 [{name}] 失败: {exc}")


def _schedule_task_auto_rerun(tasks, reason="换链修复", delay_seconds=0.0, require_pending=True):
    """把任务排进自动重跑队列（同一任务名去重，后到的覆盖先到的）。

    tasks: 单个任务 dict 或任务列表。
    require_pending=True 时只把「仍有未解决错误」的任务排进去，
    避免用户改无关配置也被重跑；换链路径已在保存时判定过，传 False 跳过二次过滤
    （那时错误登记刚被清掉，再查一定是空的）。
    """
    global _auto_rerun_thread
    candidates = tasks if isinstance(tasks, (list, tuple)) else [tasks]
    queued = 0
    for task in candidates:
        payload = _build_single_task_payload(task)
        if not payload:
            continue
        name = payload.get("taskname") or payload.get("task_name")
        save_path = payload.get("savepath") or payload.get("save_path") or ""
        if require_pending and not _task_needs_auto_rerun(name, save_path):
            continue
        try:
            original_index = None
            for idx, item in enumerate(config_data.get("tasklist") or []):
                if (item.get("taskname") or item.get("task_name")) == name:
                    original_index = idx + 1
                    break
        except Exception:
            original_index = None
        with _auto_rerun_lock:
            _auto_rerun_pending[name] = {
                "task": payload,
                "reason": reason,
                "original_index": original_index,
            }
            queued += 1
        if not _auto_rerun_thread:
            def _start(delay=delay_seconds):
                global _auto_rerun_thread
                if delay and delay > 0:
                    time.sleep(delay)
                with _auto_rerun_lock:
                    if _auto_rerun_thread:
                        return
                    _auto_rerun_thread = Thread(target=_auto_rerun_worker, daemon=True)
                    thread = _auto_rerun_thread
                thread.start()
            Thread(target=_start, daemon=True).start()
    if queued:
        logging.info(f"已排队 {queued} 个任务等待自动重跑（{reason}）")
    return queued


def _log_subprocess_line(stripped_line: str) -> None:
    """将子进程 stdout 按 [LEVEL] 前缀分级写入日志（与 quark_auto_save 的 logging 格式对齐）。"""
    if stripped_line.startswith("[DEBUG]"):
        logging.debug(stripped_line[7:].lstrip())
    elif stripped_line.startswith("[WARNING]"):
        logging.warning(stripped_line[9:].lstrip())
    elif stripped_line.startswith("[ERROR]"):
        logging.error(stripped_line[7:].lstrip())
    else:
        logging.info(stripped_line)


def _parse_runtime_log_line(line: str, include_raw: bool = False) -> dict:
    """解析单行日志文本，提取时间、级别与内容。

    include_raw=False（默认）时不再返回与 message 完全重复的 raw 字段，
    以精简响应体积；仅在解析失败（message 无法从行内容里拆出来）时保留 raw，
    保证前端 getRuntimeLogText 的兜底路径不退化。
    """
    text = (line or "").rstrip("\n")
    entry = {
        "timestamp": "",
        "level": "INFO",
        "message": text
    }
    if not text:
        # 空行也保留 raw，前端兜底逻辑依赖它判断原文
        entry["raw"] = text
        return entry
    match = RUNTIME_LOG_PATTERN.match(text.strip())
    if match:
        entry["timestamp"] = match.group("timestamp")
        entry["level"] = match.group("level")
        entry["message"] = match.group("message")
    if include_raw or not match:
        entry["raw"] = text
    return entry


def _parse_runtime_ts(ts: str, current_year: int, now: datetime):
    """MM-DD HH:MM:SS -> datetime；跨年（解析结果晚于 now）回退一年；失败返回 None"""
    try:
        month = int(ts[0:2])
        day = int(ts[3:5])
        hour = int(ts[6:8])
        minute = int(ts[9:11])
        second = int(ts[12:14])
        parsed = datetime(current_year, month, day, hour, minute, second)
    except (ValueError, TypeError, IndexError):
        return None
    if parsed > now:
        # 跨年：日志时间比当前还晚，说明属于上一年
        try:
            parsed = datetime(current_year - 1, month, day, hour, minute, second)
        except (ValueError, TypeError):
            return None
    return parsed


def _runtime_log_line_time(raw_line: bytes, current_year: int, now: datetime):
    """字节行 -> datetime；无时间戳或解析失败返回 None（不参与时间窗口判断）。"""
    if not raw_line.startswith(b"["):
        # 与 str 侧保持一致：_parse_runtime_log_line 会先 strip 再匹配
        raw_line = raw_line.lstrip()
        if not raw_line:
            return None
    match = _RUNTIME_LOG_TS_BYTES.match(raw_line)
    if not match:
        return None
    # group(0) 形如 b'[MM-DD HH:MM:SS]'，去掉方括号即时间戳
    return _parse_runtime_ts(match.group(0)[1:-1].decode("ascii", "ignore"), current_year, now)


def _read_runtime_log_tail(time_threshold: datetime, current_year: int, now: datetime):
    """从日志文件尾部按块倒读，返回时间窗口内的原始字节行（保持文件顺序）。

    倒读流程：
      1. 二进制模式打开，seek(0, 2) 取文件大小，从尾部向前按 _RUNTIME_LOG_TAIL_CHUNK 读块；
      2. 每块 split(b"\\n")，块首可能是被边界截断的半行，留给下一轮（更靠前的块）拼接；
      3. 用字节级正则快速取时间戳，一旦块内出现早于 time_threshold 的行即停止向前读；
      4. 停止后统一 decode（utf-8 + errors="replace"），多字节字符不会被块边界切断
         （0x0A 不会出现在 UTF-8 多字节序列中，因此逐行 decode 与整体 decode 等价）。

    Returns:
        (byte_lines, reached_start)：byte_lines 为按文件顺序（旧 -> 新）的字节行，
        reached_start 表示是否已读到文件头（未命中窗口边界）。
    """
    collected = []  # 逆序收集的字节行（最新在前）
    remainder = b""
    reached_start = False
    hit_boundary = False

    with open(LOG_FILE_PATH, "rb") as fp:
        fp.seek(0, os.SEEK_END)
        position = fp.tell()
        while position > 0:
            read_size = min(_RUNTIME_LOG_TAIL_CHUNK, position)
            position -= read_size
            fp.seek(position)
            block = fp.read(read_size)
            if remainder:
                block += remainder
                remainder = b""
            parts = block.split(b"\n")
            if position > 0:
                # 块首半行不完整，交给更靠前的块拼接
                remainder = parts[0]
                parts = parts[1:]
            if parts and parts[-1] == b"":
                # 块以换行结尾时最后一个元素是空串
                parts.pop()
            for raw_line in reversed(parts):
                if not raw_line:
                    continue
                if raw_line.endswith(b"\r"):
                    raw_line = raw_line[:-1]
                    if not raw_line:
                        continue
                line_time = _runtime_log_line_time(raw_line, current_year, now)
                if line_time is not None and line_time < time_threshold:
                    hit_boundary = True
                    break
                collected.append(raw_line)
            if hit_boundary:
                break
        else:
            reached_start = True

    collected.reverse()
    return collected, reached_start


def _build_runtime_log_entries(lines, include_raw: bool = False) -> list:
    """把日志行文本转成响应条目，并生成只由内容决定的稳定 id。

    id = f"{content_hash}:{n}"：
      - content_hash 由行内容 md5 得到，与行序号无关；
      - n 是同一内容**在它之后**（更新的方向）还出现过几次，从 0 开始计数。

    n 之所以从尾部往前数，是因为窗口是从尾部开始截取的：窗口向前滑动只会丢掉更旧的行，
    不会改变任何存活行「后面还有几条相同内容」。若从前往后数，窗口丢掉一条重复行就会让
    后面所有同内容的行编号整体前移，id 照样漂移（实测窗口内 45% 的行是重复内容，
    这种漂移会波及上千行）。从尾部计数后，存活行 id 在窗口滑动时严格不变，
    前端 Vue 的 :key 复用才能真正生效。
    """
    logs = []
    seen = {}
    for line in reversed(lines):
        entry = _parse_runtime_log_line(line, include_raw=include_raw)
        content_hash = hashlib.md5(line.encode("utf-8", "ignore")).hexdigest()
        occurrence = seen.get(content_hash, 0)
        seen[content_hash] = occurrence + 1
        entry["id"] = f"{content_hash}:{occurrence}"
        logs.append(entry)
    logs.reverse()
    return logs


def get_recent_runtime_logs(limit: int = None, days: float = None,
                            max_lines: int = None, include_raw: bool = False):
    """获取最近的运行日志行。

    Args:
        limit: 按条数限制，默认 None（不使用条数限制）
        days: 按时间范围限制（天数），默认 None（不使用时间限制）
              如果同时指定 limit 和 days，优先使用 days 参数
        max_lines: 最多返回多少条（取最新的 N 条），默认 None 表示不限制；
                   days 分支会先取窗口内全部日志算出 total，再裁剪到最新 max_lines 条
        include_raw: 是否在每行都携带 raw 字段，默认 False（解析失败的异常行始终保留 raw）

    Returns:
        (logs, truncated, total) 三元组：
            logs      日志条目列表（按文件顺序，旧 -> 新）
            truncated 是否因 max_lines 上限被裁剪
            total     裁剪前的完整条数
    """
    if not os.path.exists(LOG_FILE_PATH):
        return [], False, 0

    now = datetime.now()
    current_year = now.year

    # 如果指定了 days 参数，按时间范围筛选（尾部倒读，命中窗口边界即停）
    if days is not None:
        try:
            days_float = float(days)
            if days_float <= 0:
                days_float = 1.0  # 默认1天
        except (ValueError, TypeError):
            days_float = 1.0

        # 计算时间阈值（当前时间往前推指定天数）
        time_threshold = now - timedelta(days=days_float)

        try:
            byte_lines, _reached_start = _read_runtime_log_tail(
                time_threshold, current_year, now
            )
        except Exception as exc:
            logging.warning(f"读取运行日志失败: {exc}")
            return [], False, 0

        total = len(byte_lines)
        # 读完后统一 decode，避免块边界切断多字节字符
        text_lines = [item.decode("utf-8", "replace") for item in byte_lines]
        if max_lines is not None and max_lines > 0 and total > max_lines:
            text_lines = text_lines[-max_lines:]
            truncated = True
        else:
            truncated = False
        return _build_runtime_log_entries(text_lines, include_raw=include_raw), truncated, total

    # 如果指定了 limit 参数，按条数限制（保持向后兼容）
    if limit is not None:
        try:
            limit_int = int(limit)
        except (ValueError, TypeError):
            limit_int = 600
        limit_int = max(100, min(limit_int, MAX_RUNTIME_LOG_LINES))

        lines = deque(maxlen=limit_int)
        try:
            with open(LOG_FILE_PATH, "r", encoding="utf-8", errors="replace") as fp:
                for raw_line in fp:
                    lines.append(raw_line.rstrip("\n"))
        except Exception as exc:
            logging.warning(f"读取运行日志失败: {exc}")
            return [], False, 0

        text_lines = list(lines)
        total = len(text_lines)
        if max_lines is not None and max_lines > 0 and total > max_lines:
            text_lines = text_lines[-max_lines:]
            truncated = True
        else:
            truncated = False
        return _build_runtime_log_entries(text_lines, include_raw=include_raw), truncated, total

    # 如果两个参数都没有指定，返回所有日志（不推荐，但保持兼容性）
    text_lines = []
    try:
        with open(LOG_FILE_PATH, "r", encoding="utf-8", errors="replace") as fp:
            for raw_line in fp:
                line = raw_line.rstrip("\n")
                if not line:
                    continue
                text_lines.append(line)
    except Exception as exc:
        logging.warning(f"读取运行日志失败: {exc}")
        return [], False, 0

    total = len(text_lines)
    if max_lines is not None and max_lines > 0 and total > max_lines:
        text_lines = text_lines[-max_lines:]
        truncated = True
    else:
        truncated = False

    return _build_runtime_log_entries(text_lines, include_raw=include_raw), truncated, total


# --------- 每日任务：在用户设置的刷新时间重算所有季的已播出集数并更新进度 ---------
def recompute_all_seasons_aired_daily():
    logging.info(">>> 开始执行播出集数自动刷新")
    try:
        from time import time as _now
        now_ts = int(_now())

        # 当前本地时间（用于精确“是否已播出”判断）
        try:
            from zoneinfo import ZoneInfo as _ZoneInfo
            local_tz = _get_local_timezone()
            now_local_dt = datetime.now(_ZoneInfo(local_tz))
        except Exception:
            now_local_dt = datetime.now()

        cal_db = CalendarDB()
        cur = cal_db.conn.cursor()
        # 遍历本地所有季
        cur.execute('SELECT tmdb_id, season_number, episode_count FROM seasons')
        rows = cur.fetchall() or []
        for tmdb_id, season_no, total in rows:
            try:
                tmdb_id_i = int(tmdb_id)
                season_no_i = int(season_no)
                total_i = int(total or 0)

                show = cal_db.get_show(tmdb_id_i) or {}
                if show.get('content_type') == 'movie':
                    metrics = cal_db.get_season_metrics(tmdb_id_i, season_no_i) or {}
                    transferred_i = min(1, int(metrics.get('transferred_count') or 0))
                    progress_pct = 100 if transferred_i else 0
                    cal_db.upsert_season_metrics(
                        tmdb_id_i,
                        season_no_i,
                        transferred_i,
                        1,
                        1,
                        progress_pct,
                        now_ts,
                    )
                    continue

                # 逐集判断是否已播出（优先使用 Trakt 本地时间，其次节目级本地时间，最后 TMDB 日期）
                aired_i = 0
                cur.execute(
                    """
                    SELECT episode_number FROM episodes
                    WHERE tmdb_id=? AND season_number=?
                    """,
                    (tmdb_id_i, season_no_i),
                )
                for (ep_no,) in cur.fetchall() or []:
                    try:
                        if is_episode_aired(tmdb_id_i, season_no_i, int(ep_no), now_local_dt):
                            aired_i += 1
                    except Exception:
                        continue

                # 取已转存集数用于计算进度
                metrics = cal_db.get_season_metrics(tmdb_id_i, season_no_i) or {}
                transferred_i = int(metrics.get('transferred_count') or 0)
                denom = min(int(aired_i or 0), int(total_i or 0))
                progress_pct = (100 * min(transferred_i, denom) // denom) if denom > 0 else 0
                # 写回缓存：仅更新 aired/total/progress_pct 与时间戳
                cal_db.upsert_season_metrics(tmdb_id_i, season_no_i, None, aired_i, total_i, progress_pct, now_ts)
            except Exception:
                continue
        # 成功后写入当日完成标记（使用 stamp 文件，避免引入 DB 结构变更）
        try:
            # 直接使用今天的日期作为标记（现在集的播出日期已经是本地日期，不需要通过播出集数刷新时间限制）
            from datetime import datetime as _dt
            today = _dt.now().strftime('%Y-%m-%d')
            _write_aired_effective_stamp(today)
        except Exception:
            pass
        try:
            notify_calendar_changed('daily_aired_update')
        except Exception:
            pass
        # 验证当日是否已生效，成功则清理重试任务；否则安排下一次补偿重试
        try:
            if _is_today_aired_done():
                try:
                    scheduler.remove_job('daily_aired_retry')
                except Exception:
                    pass
            else:
                _schedule_aired_retry_in(10)
        except Exception:
            pass
        logging.info(">>> 播出集数自动刷新执行成功")
    except Exception as e:
        logging.warning(f">>> 播出集数自动刷新执行异常: {e}")
        # 发生异常也安排一次补偿重试
        try:
            _schedule_aired_retry_in(10)
        except Exception:
            pass


def recompute_show_aired_progress(tmdb_id: int, now_local_dt=None, season_number: int = None, episode_number: int = None):
    """按节目维度重算播出/进度，供按播出时间触发与补偿使用
    
    Args:
        tmdb_id: 节目ID
        now_local_dt: 当前本地时间，可选
        season_number: 季号，可选。如果提供，只刷新指定的季
        episode_number: 集号，可选。如果提供，日志中会显示集号信息
    """
    try:
        from time import time as _now
        now_ts = int(_now())
        try:
            from zoneinfo import ZoneInfo as _ZoneInfo
            local_tz = _ZoneInfo(_get_local_timezone())
            if now_local_dt is None:
                now_local_dt = datetime.now(local_tz)
        except Exception:
            if now_local_dt is None:
                now_local_dt = datetime.now()

        cal_db = CalendarDB()
        cur = cal_db.conn.cursor()
        try:
            movie_show = cal_db.get_show(int(tmdb_id)) or {}
            if movie_show.get('content_type') == 'movie':
                for task_name in cal_db.get_bound_tasks_for_show(int(tmdb_id)):
                    recompute_task_metrics_and_notify(task_name)
                return
        except Exception:
            pass
        # 获取节目名称（用于日志，仅影响可读性）
        show_name = str(tmdb_id)
        try:
            cur.execute("SELECT name FROM shows WHERE tmdb_id=? LIMIT 1", (int(tmdb_id),))
            row = cur.fetchone()
            if row and row[0]:
                show_name = str(row[0])
        except Exception:
            pass
        
        # 如果指定了季号，只处理该季；否则处理所有季
        if season_number is not None:
            cur.execute(
                "SELECT season_number, episode_count FROM seasons WHERE tmdb_id=? AND season_number=?",
                (int(tmdb_id), int(season_number)),
            )
        else:
            cur.execute(
                "SELECT season_number, episode_count FROM seasons WHERE tmdb_id=?",
                (int(tmdb_id),),
            )
        rows = cur.fetchall() or []
        for season_no, total in rows:
            try:
                season_no_i = int(season_no)
                total_i = int(total or 0)
                
                # 构建日志显示名称：如果提供了集号，在日志中显示集号
                log_name = f"{show_name} · 第 {season_no_i} 季"
                if episode_number is not None:
                    log_name = f"{show_name} · 第 {season_no_i} 季 · 第 {int(episode_number)} 集"
                
                try:
                    logging.info(f">>> 开始执行 [{log_name}] 播出状态刷新任务")
                except Exception:
                    pass
                aired_i = 0
                cur.execute(
                    """
                    SELECT episode_number FROM episodes
                    WHERE tmdb_id=? AND season_number=?
                    """,
                    (int(tmdb_id), season_no_i),
                )
                for (ep_no,) in cur.fetchall() or []:
                    try:
                        if is_episode_aired(int(tmdb_id), season_no_i, int(ep_no), now_local_dt):
                            aired_i += 1
                    except Exception:
                        continue
                metrics = cal_db.get_season_metrics(int(tmdb_id), season_no_i) or {}
                transferred_i = int(metrics.get('transferred_count') or 0)
                denom = min(int(aired_i or 0), int(total_i or 0))
                progress_pct = (100 * min(transferred_i, denom) // denom) if denom > 0 else 0
                cal_db.upsert_season_metrics(int(tmdb_id), season_no_i, None, aired_i, total_i, progress_pct, now_ts)
                try:
                    logging.info(f">>> [{log_name}] 播出状态刷新任务执行成功")
                except Exception:
                    pass
            except Exception:
                continue
        try:
            notify_calendar_changed('aired_on_demand')
        except Exception:
            pass
        # 成功后清理该节目的重试任务
        try:
            job_id = f'show_aired_retry_{int(tmdb_id)}'
            scheduler.remove_job(job_id)
        except Exception:
            pass
    except Exception as e:
        logging.warning(f">>> 剧集播出状态刷新执行异常 tmdb_id={tmdb_id}: {e}")
        # 发生异常也安排一次补偿重试
        try:
            _schedule_show_retry_in(int(tmdb_id), minutes_delay=10)
        except Exception:
            pass


def _build_episode_local_air_dt(tmdb_id, air_datetime_local, air_date_local, air_date, db=None):
    """
    根据本地播出时间字段和兜底配置生成本地播出 datetime
    返回 (datetime_or_none, used_time_str_or_none)，用于上层判断是否与全局刷新时间重叠

    db: 可复用的 CalendarDB 连接（调用方若已持有则传入，避免每集新建连接）
    """
    try:
        from zoneinfo import ZoneInfo as _ZoneInfo
        local_tz = _ZoneInfo(_get_local_timezone())
    except Exception:
        local_tz = None

    try:
        if air_datetime_local:
            dt = datetime.fromisoformat(str(air_datetime_local))
            if dt.tzinfo is None and local_tz:
                dt = dt.replace(tzinfo=local_tz)
            return dt, None
    except Exception:
        pass

    date_str = (air_date_local or air_date or '').strip()
    if not date_str:
        return None, None
    try:
        date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
    except Exception:
        return None, None

    schedule = _get_show_air_schedule_cached(tmdb_id, db)
    perf = config_data.get('performance', {}) if isinstance(config_data, dict) else {}
    fallback_time = (schedule.get("local_air_time") or perf.get("aired_refresh_time") or "00:00").strip()
    try:
        hh, mm = [int(x) for x in str(fallback_time).split(":")]
    except Exception:
        hh, mm = 0, 0
    try:
        dt = datetime.combine(date_obj, datetime.min.time()).replace(hour=hh, minute=mm, second=0)
        if local_tz:
            dt = dt.replace(tzinfo=local_tz)
        return dt, fallback_time
    except Exception:
        return None, fallback_time


def schedule_airtime_based_refresh_jobs(days_back: int = 2, days_forward: int = 14, tmdb_id: int = None):
    """
    为每个节目按本地播出时间调度单节目刷新，含错过补偿：
    - 未来的播出时间：注册 DateTrigger，确保到点立即重算
    - 已经过期但当天未刷新：立即重算一次补偿
    """
    try:
        try:
            from zoneinfo import ZoneInfo as _ZoneInfo
            local_tz = _ZoneInfo(_get_local_timezone())
            now_local = datetime.now(local_tz)
        except Exception:
            local_tz = None
            now_local = datetime.now()

        cal_db = CalendarDB()
        cur = cal_db.conn.cursor()
        base_sql = """
            SELECT tmdb_id, season_number, episode_number, air_datetime_local, air_date_local, air_date
            FROM episodes
            WHERE ((air_datetime_local IS NOT NULL AND air_datetime_local != '')
               OR (air_date_local IS NOT NULL AND air_date_local != '')
               OR (air_date IS NOT NULL AND air_date != ''))
        """
        params = []
        if tmdb_id is not None:
            base_sql += " AND tmdb_id = ?"
            params.append(int(tmdb_id))
        cur.execute(base_sql, params)
        rows = cur.fetchall() or []
        if not rows:
            return

        # 全局播出集数刷新时间，用于与节目级时间对比，避免重复调度
        perf = config_data.get('performance', {}) if isinstance(config_data, dict) else {}
        global_refresh_time = (perf.get('aired_refresh_time') or "00:00").strip()

        # 清理旧的播出时间调度，避免单一 job 覆盖多集
        try:
            _removed = 0
            prefix = f"aired_refresh_{int(tmdb_id)}_" if tmdb_id is not None else "aired_refresh_"
            for _job in scheduler.get_jobs():
                try:
                    if str(getattr(_job, "id", "")).startswith(prefix):
                        scheduler.remove_job(_job.id)
                        _removed += 1
                except Exception:
                    continue
            if _removed > 0:
                if tmdb_id is None:
                    logging.debug(f"已清理 {_removed} 个过期的剧集播出状态刷新任务")
                else:
                    logging.debug(f"已清理 {_removed} 个过期的剧集播出状态刷新任务 (tmdb_id={int(tmdb_id)})")
        except Exception:
            pass

        min_date = (now_local.date() - timedelta(days=max(0, days_back))).isoformat()
        max_date = (now_local.date() + timedelta(days=max(0, days_forward))).isoformat()
        # 用于记录需要补偿刷新的节目，key 为 tmdb_id，value 为最早需要补偿的播出时间
        shows_need_catch = {}
        scheduled = 0
        
        # 预加载所有季的刷新时间戳与当前已播集数，用于检查是否已经刷新过
        season_refresh_times = {}
        try:
            cur.execute('SELECT tmdb_id, season_number, updated_at, aired_count FROM season_metrics')
            for tid, sn, ua, ac in (cur.fetchall() or []):
                key = (int(tid), int(sn))
                if ua:
                    season_refresh_times[key] = {"updated_at": int(ua), "aired_count": 0 if ac is None else int(ac)}
        except Exception:
            pass
        
        for tmdb_id, season_number, episode_number, air_dt_local, air_date_local, air_date in rows:
            target_dt, used_time = _build_episode_local_air_dt(
                tmdb_id, air_dt_local, air_date_local, air_date, db=cal_db
            )
            if not target_dt:
                continue
            # 若使用的播出时间与全局刷新时间相同，则交由全局任务处理，避免重复调度
            try:
                if used_time and str(used_time).strip() == global_refresh_time:
                    continue
            except Exception:
                pass
            try:
                d_str = target_dt.date().isoformat()
                if d_str < min_date or d_str > max_date:
                    continue
            except Exception:
                pass

            job_id = f"aired_refresh_{tmdb_id}_{season_number}_{episode_number}_{target_dt.strftime('%Y%m%d%H%M')}"

            # 对于已过期的播出时间，检查是否需要补偿刷新
            if target_dt <= now_local:
                tmdb_id_i = int(tmdb_id)
                season_no_i = int(season_number)
                
                # 检查该季是否已经刷新过（通过 season_metrics 的 updated_at 和已播集数）
                need_refresh = True
                try:
                    refresh_info = season_refresh_times.get((tmdb_id_i, season_no_i)) or {}
                    refresh_ts = refresh_info.get("updated_at")
                    aired_cached = refresh_info.get("aired_count")
                    # 将播出时间转换为时间戳进行比较
                    target_ts = int(target_dt.timestamp())
                    if refresh_ts:
                        # 如果刷新时间晚于播出时间，且已播集数已覆盖该集，则视为已刷新
                        if refresh_ts >= target_ts and aired_cached is not None:
                            try:
                                if int(aired_cached) >= int(episode_number):
                                    need_refresh = False
                            except Exception:
                                need_refresh = False
                except Exception:
                    # 检查失败，保守处理：执行补偿刷新
                    pass
                
                if need_refresh:
                    # 记录需要补偿的节目，并记录最早需要补偿的播出时间（用于日志）
                    if tmdb_id_i not in shows_need_catch:
                        shows_need_catch[tmdb_id_i] = target_dt
                    elif target_dt < shows_need_catch[tmdb_id_i]:
                        shows_need_catch[tmdb_id_i] = target_dt
                continue

            # 未来的播出时间：注册 DateTrigger
            try:
                _tmdb_id = int(tmdb_id)
                _season_no = int(season_number)
                _ep_no = int(episode_number)
                scheduler.add_job(
                    func=lambda _tid=_tmdb_id, _sn=_season_no, _ep=_ep_no: recompute_show_aired_progress(_tid, season_number=_sn, episode_number=_ep),
                    trigger=DateTrigger(run_date=target_dt),
                    id=job_id,
                    replace_existing=True,
                    coalesce=True,
                    max_instances=1,
                    misfire_grace_time=None,
                )
                scheduled += 1
            except Exception as _e:
                logging.debug(f"安排剧集播出状态刷新失败 tmdb_id={tmdb_id}: {_e}")
                continue

        # 执行补偿刷新：对于需要补偿的节目，立即刷新
        if shows_need_catch:
            for tid, earliest_dt in shows_need_catch.items():
                try:
                    logging.debug(f"补偿刷新节目 tmdb_id={tid}，最早错过播出时间: {earliest_dt.strftime('%Y-%m-%d %H:%M')}")
                    recompute_show_aired_progress(int(tid), now_local_dt=now_local)
                except Exception as _e:
                    logging.debug(f"补偿刷新失败 tmdb_id={tid}: {_e}")

        if scheduler.state == 0:
            scheduler.start()
        if scheduled > 0:
            logging.debug(f"已更新 {scheduled} 个剧集播出状态刷新任务")
    except Exception as e:
        logging.warning(f"按播出时间调度刷新失败: {e}")


def _trigger_airtime_reschedule(reason: str = "", tmdb_id: int = None):
    """统一包装，便于在数据更新后重新计算播出时间调度"""
    try:
        schedule_airtime_based_refresh_jobs(tmdb_id=tmdb_id)
        if reason:
            if tmdb_id is None:
                logging.debug(f"已重新安排剧集播出状态刷新任务，原因: {reason}")
            else:
                logging.debug(f"已重新安排剧集播出状态刷新任务，原因: {reason}, tmdb_id={int(tmdb_id)}")
    except Exception as e:
        logging.debug(f"重新安排剧集播出状态刷新任务失败({reason}): {e}")


def restart_daily_aired_update_job():
    try:
        global _daily_aired_last_time_str
        try:
            scheduler.remove_job('daily_aired_update')
        except Exception:
            pass
        # 从配置读取刷新时间，默认 00:00
        perf = config_data.get('performance', {}) if isinstance(config_data, dict) else {}
        time_str = perf.get('aired_refresh_time', '00:00')
        # 解析时间格式 HH:MM
        try:
            parts = time_str.split(':')
            if len(parts) == 2:
                hour = int(parts[0])
                minute = int(parts[1])
                if 0 <= hour <= 23 and 0 <= minute <= 59:
                    trigger = CronTrigger(hour=hour, minute=minute)
                else:
                    trigger = CronTrigger(hour=0, minute=0)
                    hour, minute = 0, 0
            else:
                trigger = CronTrigger(hour=0, minute=0)
                hour, minute = 0, 0
        except Exception:
            trigger = CronTrigger(hour=0, minute=0)
            hour, minute = 0, 0
        scheduler.add_job(
            recompute_all_seasons_aired_daily,
            trigger=trigger,
            id='daily_aired_update',
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=None
        )
        if scheduler.state == 0:
            scheduler.start()
        # 友好提示：每日任务已启动（仅在时间变化时输出，且仅在 Flask 主进程中打印，避免子进程噪音）
        try:
            if IS_FLASK_SERVER_PROCESS:
                _time_str = f"{hour:02d}:{minute:02d}"
                if _daily_aired_last_time_str != _time_str:
                    logging.info(f"已启动播出集数自动刷新，时间 {_time_str}")
                    _daily_aired_last_time_str = _time_str
        except Exception:
            pass
    except Exception as e:
        logging.warning(f"启动播出集数自动刷新失败: {e}")


# --------- 自动清理已完成任务（可选，默认关闭） ---------

def _auto_cleanup_completed_enabled():
    """读取「自动清理已完成任务」开关；宽容解析 enabled/true/1/on 等写法。"""
    try:
        task_settings = config_data.get('task_settings', {}) if isinstance(config_data, dict) else {}
        value = task_settings.get('auto_cleanup_completed_tasks', 'disabled')
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ('enabled', 'true', '1', 'on', 'yes')
    except Exception:
        return False


def _auto_cleanup_completed_days():
    """读取保留天数（默认 7，范围 1-365）。"""
    try:
        task_settings = config_data.get('task_settings', {}) if isinstance(config_data, dict) else {}
        days = int(task_settings.get('auto_cleanup_completed_days') or 7)
    except (TypeError, ValueError):
        days = 7
    return max(1, min(365, days))


def _is_task_completed_for_cleanup(task, cal_task, status_override_map, display_cache_map):
    """与任务列表「已完成」状态筛选同口径：
    状态为本季终/已完结/已取消/已上映（含手动「标记为已完结」）且转存进度 >= 100%。
    判定只读本地数据库（总览统计的轻量索引），不做网络请求。
    """
    try:
        if not isinstance(task, dict) or task.get('skip_calendar') is True:
            # 一次性任务有自己的完成即删流程，不参与自动清理
            return False
        status = resolve_task_status(task, cal_task)
        task_name = _task_name(task)
        save_path = _task_save_path(task)
        override = (status_override_map or {}).get((task_name, save_path))
        display_cache = (display_cache_map or {}).get((task_name, save_path)) or {}
        cache_season = display_cache.get('season_number')
        try:
            cache_season = int(cache_season) if cache_season not in (None, '') else None
        except (TypeError, ValueError):
            cache_season = None
        tmdb_id = (cal_task or {}).get('match_tmdb_id')
        # 手动「标记为已完结」优先，与任务列表页展示口径一致
        if _valid_task_status_override(override, tmdb_id, cache_season):
            status = '已完结'
        season_counts = (cal_task or {}).get('season_counts') or task.get('season_counts')
        progress = progress_from_season_counts(season_counts)
        return is_task_completed_by_status_and_progress(status, progress, season_counts)
    except Exception:
        return False


def auto_cleanup_completed_tasks_job():
    """每天凌晨自动清理「已完成」状态持续超过保留天数的任务。

    判定口径与任务列表「已完成」筛选一致；首次满足条件时在任务对象上记录
    completion_time，持续满 N 天才删除，中途不再满足（续追新季、进度回落）
    会清除标记重新计时。删除时同步清理日历数据，并通知已打开的前端刷新。
    """
    try:
        if not _auto_cleanup_completed_enabled():
            return
        if _crontab_task_process is not None:
            logging.info("自动清理已完成任务：转存任务运行中，本轮跳过")
            return
        tasklist = config_data.get('tasklist') or []
        if not tasklist:
            return
        days = _auto_cleanup_completed_days()
        now = int(time.time())
        threshold = days * 86400
        try:
            calendar_by_name, _complete_by_name = load_overview_calendar_index(tasklist)
        except Exception as e:
            logging.warning(f"自动清理已完成任务：读取任务指标失败: {e}")
            return
        status_override_map = {}
        display_cache_map = {}
        try:
            cal_db = CalendarDB()
            try:
                status_override_map = cal_db.get_task_status_override_map()
                display_cache_map = cal_db.get_task_display_cache_map()
            finally:
                try:
                    cal_db.close()
                except Exception:
                    pass
        except Exception:
            status_override_map = {}
            display_cache_map = {}

        to_delete = []
        dirty = False
        for task in tasklist:
            if not isinstance(task, dict):
                continue
            # calendar_by_name 由 load_overview_calendar_index 按 task_display_name 建键，查找需同键
            lookup_name = task_display_name(task)
            cal_task = calendar_by_name.get(lookup_name) if lookup_name else None
            completed = _is_task_completed_for_cleanup(task, cal_task, status_override_map, display_cache_map)
            marked = task.get('completion_time')
            if completed:
                try:
                    marked_at = int(marked) if marked not in (None, '') else None
                except (TypeError, ValueError):
                    marked_at = None
                if marked_at is not None and now - marked_at >= threshold:
                    to_delete.append(task)
                elif marked_at is None:
                    task['completion_time'] = now
                    dirty = True
            elif marked not in (None, ''):
                try:
                    del task['completion_time']
                except KeyError:
                    pass
                dirty = True

        if not to_delete and not dirty:
            return

        deleted_names = []
        if to_delete:
            deleted_ids = {id(t) for t in to_delete}
            remaining = [t for t in tasklist if id(t) not in deleted_ids]
            deleted_names = [n for n in (task_display_name(t) for t in to_delete) if n]
            # 先从任务列表移除再按 tmdb_id 清理日历数据；
            # force=False 会自动保护仍被其他任务引用的共享剧集
            tmdb_ids = set()
            for t in to_delete:
                cal = t.get('calendar_info') or {}
                tmdb_id = (cal.get('match') or {}).get('tmdb_id') or cal.get('tmdb_id')
                if tmdb_id:
                    try:
                        tmdb_ids.add(int(tmdb_id))
                    except (TypeError, ValueError):
                        continue
            config_data['tasklist'] = remaining
            for tmdb_id in tmdb_ids:
                try:
                    purge_calendar_by_tmdb_id_internal(tmdb_id, force=False)
                except Exception as e:
                    logging.warning(f"自动清理已完成任务：清理日历数据失败 tmdb_id={tmdb_id}: {e}")
            # 任务级数据（指标/终态快照/手动状态/转存记录）一并清理，
            # 避免残留数据被同名/同路径的新任务继承（进度串数据）
            for t in to_delete:
                try:
                    _purge_task_state_safe(
                        task_display_name(t),
                        t.get('savepath') or t.get('save_path') or '',
                        remaining_tasks=remaining,
                    )
                except Exception:
                    pass

        try:
            Config.write_json(CONFIG_PATH, config_data)
        except Exception as e:
            logging.warning(f"自动清理已完成任务：写入配置失败: {e}")
            return

        if to_delete:
            preview = '、'.join(deleted_names[:10])
            if len(deleted_names) > 10:
                preview += f' 等 {len(deleted_names)} 个'
            logging.info(f"自动清理已完成任务：已删除 {len(to_delete)} 个（{preview}）")
            # 与保存配置后的后台清理链一致：清孤儿数据/海报并刷新日历缓存
            try:
                valid_pairs = collect_referenced_seasons(config_data.get('tasklist') or [])
                valid_names = [
                    n for n in (task_display_name(t) for t in (config_data.get('tasklist') or []))
                    if n
                ]
                CalendarDB().cleanup_orphan_data(
                    valid_pairs, valid_names,
                    keep_tmdb_ids=_matched_tmdb_ids(config_data.get('tasklist') or []),
                )
            except Exception as e:
                logging.warning(f"自动清理已完成任务：清理孤儿数据失败: {e}")
            try:
                cleanup_orphaned_posters()
            except Exception:
                pass
            try:
                clear_all_calendar_cache()
            except Exception:
                pass
            try:
                # 已打开的前端页面通过现有 SSE 自动重拉任务列表
                notify_calendar_changed('task_updated')
            except Exception:
                pass
        else:
            logging.debug("自动清理已完成任务：本轮仅记录完成时间标记")
    except Exception as e:
        logging.warning(f"自动清理已完成任务异常: {e}")


def restart_auto_cleanup_completed_job():
    """按配置注册/移除「自动清理已完成任务」每日任务（凌晨 4:00，避开 0 点的日历刷新高峰）。"""
    try:
        try:
            scheduler.remove_job('auto_cleanup_completed_tasks')
        except Exception:
            pass
        if not _auto_cleanup_completed_enabled():
            return
        scheduler.add_job(
            auto_cleanup_completed_tasks_job,
            trigger=CronTrigger(hour=4, minute=0),
            id='auto_cleanup_completed_tasks',
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=None,
        )
        if scheduler.state == 0:
            scheduler.start()
        if IS_FLASK_SERVER_PROCESS:
            logging.info(f"已启动自动清理已完成任务，每天 04:00 检查，保留 {_auto_cleanup_completed_days()} 天")
    except Exception as e:
        logging.warning(f"启动自动清理已完成任务失败: {e}")


# 应用启动时注册每日任务
try:
    restart_daily_aired_update_job()
    restart_auto_cleanup_completed_job()
    # 启动时做一次极简按需补偿检查（仅一次）
    ensure_today_aired_done_if_due_once('startup')
    # 启动时同步一次播出时间触发调度，确保新一集能按播出时间刷新
    _trigger_airtime_reschedule('startup')
    # 取消低频健康检查方案，改为失败后按需重试调度
except Exception:
    pass

# 缓存目录：放在 /app/config/cache 下，用户无需新增映射
CACHE_DIR = os.path.abspath(os.path.join(app.root_path, '..', 'config', 'cache'))
CACHE_IMAGES_DIR = os.path.join(CACHE_DIR, 'images')
os.makedirs(CACHE_IMAGES_DIR, exist_ok=True)


# --------- 追剧日历：SSE 事件中心，用于实时通知前端 DB 变化 ---------
calendar_subscribers = set()

_TASK_DISPLAY_CACHE_INVALIDATION_REASONS = {
    'task_updated',
    'edit_metadata',
    'daily_aired_update',
    'aired_on_demand',
    'bootstrap',
    'refresh_latest_season',
    'refresh_episode',
    'refresh_season',
    'refresh_show',
    'auto_refresh',
    'status_updated',
    'aired_refresh_time_changed',
    'update_airtime',
    'trakt_airtime_synced',
    'purge_tmdb',
    'purge_by_task',
    'purge_orphans',
    'task_status_override',
}


def invalidate_task_display_cache(reason='', task_name=None, save_path=None, tmdb_id=None):
    """失效任务列表稳定展示快照；转存事件只更新动态 task_metrics，不清除终态快照。"""
    try:
        db = CalendarDB()
        if task_name is not None:
            db.delete_task_display_cache(task_name, save_path=save_path)
        elif tmdb_id is not None:
            db.delete_task_display_cache(tmdb_id=tmdb_id)
        elif reason in _TASK_DISPLAY_CACHE_INVALIDATION_REASONS:
            db.delete_task_display_cache()
        db.close()
    except Exception as e:
        logging.debug(f'失效任务列表展示快照失败 reason={reason}: {e}')

# 上次通过 /update 保存进来的任务列表指纹（只取决于客户端提交的数据，
# 不受服务端元数据增强影响），用于判断本次保存是否真的改了任务数据
_LAST_SAVED_TASKLIST_SIGNATURE = None


def _tasklist_signature(tasks):
    """任务列表的轻量指纹。

    保存配置时用它判断「任务数据是否真的变了」：没变就不清日历/任务列表缓存，
    避免每次点保存都把前端逼到 3~4 秒的冷启动路径。
    """
    try:
        items = []
        for t in tasks or []:
            t = t or {}
            cal = t.get('calendar_info') or {}
            match = cal.get('match') or {}
            extracted = cal.get('extracted') or {}
            items.append((
                t.get('taskname') or t.get('task_name') or '',
                t.get('savepath') or '',
                t.get('shareurl') or '',
                t.get('content_type') or '',
                match.get('tmdb_id'),
                match.get('latest_season_number'),
                extracted.get('content_type') or '',
                bool(t.get('skip_calendar')),
            ))
        return hashlib.md5(json.dumps(items, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()
    except Exception:
        return None


def notify_calendar_changed(reason: str = ""):
    try:
        # 如果是会影响任务列表数据或剧集数据的变更，清除所有缓存，确保数据实时更新
        # 包括：转存相关、元数据编辑、任务配置变更、剧集数据刷新、记录删除等
        if reason in ('transfer_update', 'transfer_record_created', 'transfer_record_updated', 
                     'batch_rename_completed', 'crontab_task_completed', 'manual_task_completed',
                     'edit_metadata', 'daily_aired_update', 'aired_on_demand', 'bootstrap', 
                     'refresh_latest_season', 'refresh_episode', 'refresh_season', 'refresh_show', 
                     'auto_refresh', 'status_updated', 'aired_refresh_time_changed', 'update_airtime',
                      'trakt_airtime_synced', 'purge_tmdb', 'purge_by_task', 'purge_orphans',
                      'delete_records', 'reset_folder', 'task_updated', 'task_status_override'):
            try:
                clear_all_calendar_cache()
            except Exception:
                pass
        if reason in _TASK_DISPLAY_CACHE_INVALIDATION_REASONS:
            invalidate_task_display_cache(reason=reason)
        
        for q in list(calendar_subscribers):
            try:
                q.put_nowait({'type': 'calendar_changed', 'reason': reason})
            except Exception:
                pass
    except Exception:
        pass

@app.route('/api/calendar/notify', methods=['POST'])
def api_calendar_notify():
    """供内部脚本调用的简易通知入口：通过 HTTP 触发日历/任务列表 SSE 事件"""
    try:
        data = request.get_json(silent=True) or {}
        reason = data.get('reason') or ''
        notify_calendar_changed(reason)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


@app.route('/api/calendar/task_status_override', methods=['POST'])
def calendar_task_status_override():
    """设置或清除任务级手动已完结状态。任务是单季的，新季由新任务独立处理。"""
    if not is_login():
        return jsonify({'success': False, 'message': '未登录'})
    try:
        data = request.get_json(silent=True) or {}
        tasks = config_data.get('tasklist', []) if isinstance(config_data, dict) else []
        task_name = str(data.get('task_name') or '').strip()
        task_index = data.get('task_index')
        target, locate_error = resolve_task_for_edit(tasks, task_name, task_index)
        if not target:
            return jsonify({'success': False, 'message': locate_error or '未找到任务'})

        resolved_name = _task_name(target)
        save_path = _task_save_path(target)
        calendar_info = target.get('calendar_info') or {}
        match = calendar_info.get('match') or {}
        legacy_match = target.get('match') if isinstance(target.get('match'), dict) else {}
        tmdb_id = (
            match.get('tmdb_id')
            or calendar_info.get('tmdb_id')
            or legacy_match.get('tmdb_id')
            or target.get('match_tmdb_id')
            or target.get('tmdb_id')
        )
        season_number = (
            target.get('matched_latest_season_number')
            or match.get('latest_season_number')
            or legacy_match.get('latest_season_number')
            or calendar_info.get('latest_season_number')
        )
        try:
            tmdb_id = int(tmdb_id) if tmdb_id else None
            season_number = int(season_number) if season_number else None
        except (TypeError, ValueError):
            tmdb_id = None
            season_number = None
        if not tmdb_id or not season_number:
            return jsonify({'success': False, 'message': '任务尚未匹配 TMDB 节目或季'})

        requested_status = data.get('status')
        if requested_status is None or str(requested_status).strip().lower() in ('', 'auto', 'none', 'null'):
            CalendarDB().delete_task_status_override(resolved_name, save_path=save_path)
            manual_status = ''
            message = '已恢复自动判断'
        elif str(requested_status).strip().lower() in ('ended', '已完结'):
            CalendarDB().upsert_task_status_override(
                resolved_name,
                save_path,
                tmdb_id=tmdb_id,
                season_number=season_number,
                status_override='ended',
                note=str(data.get('note') or '').strip(),
                updated_at=int(time.time()),
            )
            manual_status = 'ended'
            message = '已手动标记为已完结'
        else:
            return jsonify({'success': False, 'message': '只支持“已完结”或恢复自动判断'})

        invalidate_task_display_cache(task_name=resolved_name, save_path=save_path)
        notify_calendar_changed('task_status_override')
        return jsonify({
            'success': True,
            'message': message,
            'task_name': resolved_name,
            'save_path': save_path,
            'tmdb_id': tmdb_id,
            'season_number': season_number,
            'manual_status': manual_status,
            'is_terminal': bool(manual_status),
            'refresh_enabled': not bool(manual_status),
        })
    except Exception as e:
        logging.warning(f'设置任务手动终结状态失败: {e}')
        return jsonify({'success': False, 'message': f'设置失败: {str(e)}'})

@app.route('/api/calendar/stream')
def calendar_stream():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    # 在首个建立 SSE 的入口处触发一次极简按需检查（无需全局每请求检查）
    try:
        ensure_today_aired_done_if_due_once('calendar_stream')
    except Exception:
        pass

    def event_stream():
        q = Queue()
        calendar_subscribers.add(q)
        try:
            # 连接建立后立即发一条心跳，便于前端立刻触发一次检查
            yield "event: ping\n" "data: connected\n\n"
            import time as _t
            last_heartbeat = _t.time()
            while True:
                try:
                    item = q.get(timeout=15)
                    yield f"event: calendar_changed\n" f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
                except Exception:
                    # 心跳
                    now = _t.time()
                    if now - last_heartbeat >= 15:
                        last_heartbeat = now
                        yield "event: ping\n" "data: keepalive\n\n"
        except GeneratorExit:
            pass
        finally:
            try:
                calendar_subscribers.discard(q)
            except Exception:
                pass

    return Response(stream_with_context(event_stream()), content_type='text/event-stream;charset=utf-8')

def gen_md5(string):
    md5 = hashlib.md5()
    md5.update(string.encode("utf-8"))
    return md5.hexdigest()


# WebUI 登录防暴力破解：15 分钟内同一 IP 失败 5 次则锁定 15 分钟
LOGIN_MAX_FAILURES = 5
LOGIN_FAILURE_WINDOW_SECONDS = 15 * 60
LOGIN_LOCKOUT_SECONDS = 15 * 60
_login_guard_lock = Lock()
_login_guard_by_ip = {}


def get_client_ip():
    """获取客户端 IP（支持反向代理 X-Forwarded-For）"""
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        ip = forwarded.split(",")[0].strip()
        if ip:
            return ip
    return request.remote_addr or "unknown"


def _login_guard_prune_entry(entry, now):
    """清理过期失败记录与已结束的锁定"""
    window_start = now - LOGIN_FAILURE_WINDOW_SECONDS
    entry["failures"] = [t for t in (entry.get("failures") or []) if t >= window_start]
    if float(entry.get("locked_until") or 0) <= now:
        entry["locked_until"] = 0


def _login_guard_cleanup_stale(now):
    """移除无失败记录且未锁定的 IP 条目，避免内存长期增长"""
    stale_ips = []
    for ip, entry in _login_guard_by_ip.items():
        _login_guard_prune_entry(entry, now)
        if not entry["failures"] and float(entry.get("locked_until") or 0) <= now:
            stale_ips.append(ip)
    for ip in stale_ips:
        del _login_guard_by_ip[ip]


def check_login_lockout(ip):
    """若 IP 处于锁定状态，返回 (True, 剩余秒数)；否则 (False, 0)"""
    now = time.time()
    with _login_guard_lock:
        entry = _login_guard_by_ip.get(ip)
        if not entry:
            return False, 0
        _login_guard_prune_entry(entry, now)
        locked_until = float(entry.get("locked_until") or 0)
        if locked_until > now:
            return True, int(locked_until - now + 0.999)
        return False, 0


def clear_login_attempts(ip):
    """登录成功后清除该 IP 的失败记录"""
    with _login_guard_lock:
        _login_guard_by_ip.pop(ip, None)


def record_login_failure(ip):
    """
    记录一次登录失败。
    返回 (是否已锁定, 剩余锁定秒数, 当前窗口内失败次数)
    """
    now = time.time()
    with _login_guard_lock:
        entry = _login_guard_by_ip.setdefault(ip, {"failures": [], "locked_until": 0})
        _login_guard_prune_entry(entry, now)
        entry["failures"].append(now)
        fail_count = len(entry["failures"])
        if fail_count >= LOGIN_MAX_FAILURES:
            entry["locked_until"] = now + LOGIN_LOCKOUT_SECONDS
            remain = LOGIN_LOCKOUT_SECONDS
            logging.info(
                f">>> 登录 IP {ip} 连续失败 {fail_count} 次，已锁定 {remain // 60} 分钟"
            )
            _login_guard_cleanup_stale(now)
            return True, remain, fail_count
        _login_guard_cleanup_stale(now)
        return False, 0, fail_count


def login_lockout_message(remain_seconds):
    """生成锁定提示文案"""
    minutes = max(1, (remain_seconds + 59) // 60)
    return f"登录尝试次数过多，请 {minutes} 分钟后再试"


def get_login_token():
    username = config_data["webui"]["username"]
    password = config_data["webui"]["password"]
    return gen_md5(f"token{username}{password}+-*/")[8:24]


def is_login():
    login_token = get_login_token()
    if session.get("token") == login_token or request.args.get("token") == login_token:
        return True
    else:
        return False
DEFAULT_REFRESH_SECONDS = 21600
DEFAULT_EMBY_REFRESH_SECONDS = 21600
DEFAULT_FEINIU_REFRESH_SECONDS = 21600

# 豆瓣图片代理全局并发限制，避免瞬时高并发触发远端限流/断连
DOUBAN_PROXY_MAX_CONCURRENCY = 15
_douban_proxy_semaphore = Semaphore(DOUBAN_PROXY_MAX_CONCURRENCY)



# 设置icon 及缓存静态映射
@app.route("/favicon.ico")
def favicon():
    return send_from_directory(
        os.path.join(app.root_path, "static", "images"),
        "favicon.ico",
        mimetype="image/vnd.microsoft.icon",
    )

# ---------------------------------------------------------------------------
# PWA（Progressive Web App）支持
# ---------------------------------------------------------------------------
# Service Worker 逻辑结构版本：改动 sw.js 的缓存策略时 +1，
# 缓存名随版本变化，发版后浏览器会自动重建整套缓存。
PWA_SCHEMA_VERSION = 15
# PWA 静态资源目录（manifest / sw.js 模板 / 离线页）
PWA_DIR = os.path.join(app.root_path, "static", "pwa")


def _pwa_cache_version():
    """缓存版本号：应用版本 + PWA schema 版本。"""
    return f"{app.config.get('APP_VERSION', 'dev')}-pwa{PWA_SCHEMA_VERSION}"


def _pwa_precache_urls():
    """预缓存清单：固定静态资源 + 当前 Vite 构建产物。

    构建产物带内容哈希且随发版变化，这里实时读取 manifest，
    保证离线可用的应用壳始终与线上版本一致。
    """
    urls = [
        "/static/pwa/offline.html",
        "/manifest.webmanifest",
        "/static/images/pwa/icon-192.png",
        "/static/images/pwa/icon-512.png",
        "/static/images/pwa/maskable-512.png",
        "/static/images/apple-touch-icon.png",
        "/static/css/main.css",
        "/static/css/bootstrap.min.css",
        "/static/css/bootstrap-icons.subset.css",
        "/static/css/fonts/bootstrap-icons.woff2",
        "/static/js/axios.min.js",
        "/static/js/bootstrap.bundle.min.js",
        "/static/js/jquery-3.5.1.slim.min.js",
        "/static/js/sort_file_by_name.js",
    ]
    try:
        manifest_path = os.path.join(
            app.root_path, "static", "dist", ".vite", "manifest.json"
        )
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.loads(f.read())
        for value in manifest.values():
            if not isinstance(value, dict):
                continue
            for key in ("file", "css", "assets"):
                item = value.get(key)
                if isinstance(item, str) and item:
                    urls.append("/static/dist/" + item.lstrip("/"))
                elif isinstance(item, list):
                    for sub in item:
                        if isinstance(sub, str) and sub:
                            urls.append("/static/dist/" + sub.lstrip("/"))
    except Exception:
        # 前端尚未构建：只保留固定静态资源，不影响安装
        pass
    # 去重并保持顺序
    seen = set()
    result = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            result.append(url)
    return result


@app.route("/manifest.webmanifest")
def pwa_manifest():
    """PWA Manifest：未登录也必须可访问，否则浏览器无法安装应用。"""
    response = send_from_directory(
        PWA_DIR,
        "manifest.webmanifest",
        mimetype="application/manifest+json",
    )
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/sw.js")
def pwa_service_worker():
    """Service Worker 脚本：从静态模板读取，注入缓存版本与预缓存清单。

    必须放在站点根路径，才能让作用域覆盖整站（配合 Service-Worker-Allowed 头）。
    """
    try:
        with open(os.path.join(PWA_DIR, "sw.js"), "r", encoding="utf-8") as f:
            source = f.read()
    except Exception:
        # 模板缺失时返回最小可用脚本，避免前端注册报错
        source = "self.addEventListener('install', () => self.skipWaiting());"
    source = source.replace("__CACHE_VERSION__", _pwa_cache_version())
    source = source.replace("__PRECACHE_URLS__", json.dumps(_pwa_precache_urls()))
    source = source.replace("__OFFLINE_URL__", "/static/pwa/offline.html")
    response = Response(source, content_type="application/javascript; charset=utf-8")
    # 允许该脚本注册为根作用域的 Service Worker
    response.headers["Service-Worker-Allowed"] = "/"
    # 脚本本身不缓存，保证浏览器能及时拿到新版本
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/service-worker.js")
def pwa_service_worker_alias():
    """兼容早期命名的别名：脚本最终仍由根路径提供，作用域保持 /。"""
    return redirect(url_for("pwa_service_worker"))



# 静态资源强缓存：所有 /static/* 均通过带版本号的 URL 引用，
# 内容变更时由模板中的 ?v= 参数负责穿透缓存。
@app.after_request
def add_static_cache_headers(response):
    try:
        # 开发模式（版本号为 dev）保留 Flask 默认的 no-cache，方便调试时即时生效；
        # 正式版本通过版本号穿透缓存。
        if app.config.get("APP_VERSION") == "dev":
            return response
        if request.method == "GET" and request.path.startswith("/static/"):
            # 覆盖 Werkzeug 对静态文件的默认 no-cache：JS/CSS/字体通过带版本号
            # 的 URL 引用，可长期缓存；图片等未版本化资源仅短期缓存。
            if request.path.endswith((".css", ".js", ".woff", ".woff2", ".ttf")):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "public, max-age=86400"
    except Exception:
        pass
    return response


# HTML 页面始终重新校验：避免浏览器缓存旧模板（其中可能引用已删除的脚本）导致白屏
@app.after_request
def add_html_no_cache_headers(response):
    try:
        if (response.content_type or "").startswith("text/html"):
            # no-store：彻底禁止浏览器与中间代理缓存旧版 HTML
            response.headers["Cache-Control"] = "no-store"
    except Exception:
        pass
    return response


# gzip 压缩：直接运行（开发环境/容器）时无反向代理，压缩大文本响应
# 可显著降低 JS/CSS/HTML/JSON 的传输体积与首屏时间。
@app.after_request
def compress_text_response(response):
    try:
        if request.method == "HEAD":
            return response
        if response.status_code != 200:
            return response
        # Range 请求与流式响应不压缩
        if getattr(request, "range", None):
            return response
        content_type = (response.content_type or "").split(";")[0].strip().lower()
        if "text/event-stream" in content_type:
            return response
        compressible = content_type.startswith("text/") or content_type in (
            "application/javascript",
            "application/json",
            "application/xml",
            "image/svg+xml",
        )
        if not compressible:
            return response
        if response.direct_passthrough:
            if not isinstance(response.response, FileWrapper):
                # 仅压缩本地文件响应；SSE/远程代理等流式响应保持直通，避免整段缓冲
                return response
            # 文件响应（send_file）处于直通模式，先冻结为序列以便读取压缩
            response.make_sequence()
        body = response.get_data()
        if not body or len(body) < 1024:
            return response
        if "gzip" not in request.headers.get("Accept-Encoding", ""):
            return response
        compressed = gzip.compress(body, compresslevel=6)
        if len(compressed) >= len(body):
            return response  # 压缩无收益时保持原样
        response.set_data(compressed)
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Content-Length"] = str(len(compressed))
        vary = response.headers.get("Vary")
        response.headers["Vary"] = (vary + ", Accept-Encoding") if vary else "Accept-Encoding"
    except Exception:
        pass
    return response


# 将 /cache/images/* 映射到宿主缓存目录，供前端访问
@app.route('/cache/images/<path:filename>')
def serve_cache_images(filename):
    resp = send_from_directory(CACHE_IMAGES_DIR, filename)
    try:
        # 启用长期缓存：依赖前端通过 `?t=` 穿透参数在变更时刷新
        # 说明：图片文件名稳定且内容稳定，正常情况应命中浏览器缓存；
        # 当用户主动更换海报时，前端会为该节目生成新的时间戳参数，形成新的 URL，从而触发重新下载。
        resp.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
        # 清理可能的历史字段（部分代理可能保留）
        resp.headers.pop('Pragma', None)
        resp.headers.pop('Expires', None)
    except Exception:
        pass
    return resp


# 登录页面
@app.route("/login", methods=["GET", "POST"])
def login():
    client_ip = get_client_ip()

    def _render_lockout():
        locked, remain = check_login_lockout(client_ip)
        if locked:
            return render_template(
                "login.html", message=login_lockout_message(remain), locked=True
            )
        return None

    if request.method == "POST":
        lock_resp = _render_lockout()
        if lock_resp:
            logging.info(f">>> 登录被拒绝：IP {client_ip} 处于锁定状态")
            return lock_resp

        username = config_data["webui"]["username"]
        password = config_data["webui"]["password"]
        input_username = request.form.get("username")
        input_password = request.form.get("password")

        def _login_fail(message, log_msg=None):
            if log_msg:
                logging.info(log_msg)
            is_locked, remain, fail_count = record_login_failure(client_ip)
            if is_locked:
                return render_template(
                    "login.html",
                    message=login_lockout_message(remain),
                    locked=True,
                )
            # 渐进延迟，拖慢自动化暴力尝试
            delay = min(fail_count, 5)
            if delay > 0:
                time.sleep(delay)
            return render_template("login.html", message=message)

        # 验证用户名和密码
        if not input_username or not input_password:
            return _login_fail(
                "用户名和密码不能为空",
                ">>> 登录失败：用户名或密码为空",
            )
        if username != input_username:
            return _login_fail(
                "用户名或密码错误",
                f">>> 登录失败：用户名错误 {input_username}",
            )
        if password != input_password:
            return _login_fail(
                "用户名或密码错误",
                f">>> 用户 {input_username} 登录失败：密码错误",
            )

        clear_login_attempts(client_ip)
        logging.info(f">>> 用户 {username} 登录成功")
        session.permanent = True
        session["token"] = get_login_token()
        return redirect(url_for("index"))

    if is_login():
        return redirect(url_for("index"))
    lock_resp = _render_lockout()
    if lock_resp:
        return lock_resp
    return render_template("login.html", error=None)


# 确保已登录用户的会话保持永久状态，并动态设置 cookie secure 标志
@app.before_request
def make_session_permanent():
    """确保已登录用户的会话保持永久状态，并根据请求协议动态设置 secure 标志"""
    if session.get("token"):
        session.permanent = True
    
    # 动态检测是否使用 HTTPS（支持反向代理场景）
    is_secure = False
    if request.is_secure:
        # 直接使用 HTTPS
        is_secure = True
    elif request.headers.get('X-Forwarded-Proto') == 'https':
        # 通过反向代理使用 HTTPS（如 Nginx、Apache 等）
        is_secure = True
    elif request.headers.get('X-Forwarded-Scheme') == 'https':
        # 另一种常见的代理头
        is_secure = True
    
    # 动态设置 SESSION_COOKIE_SECURE，让 Flask 自动处理 cookie 的 secure 标志
    app.config["SESSION_COOKIE_SECURE"] = is_secure


# 退出登录
@app.route("/logout")
def logout():
    session.pop("token", None)
    return redirect(url_for("login"))


# 管理页面
def _frontend_scripts():
    """生成前端模块脚本标签。

    - FRONTEND_DEV=1 时使用 Vite 开发服务器（HMR）。
    - 生产环境读取 Vite 构建清单，引用带哈希的产物（长缓存）。
    """
    if os.environ.get("FRONTEND_DEV", "").lower() in ("1", "true", "yes"):
        return (
            '<script type="module" src="http://localhost:5173/@vite/client"></script>\n'
            '  <script type="module" src="http://localhost:5173/src/main.js"></script>'
        )
    try:
        manifest_path = os.path.join(
            app.root_path, "static", "dist", ".vite", "manifest.json"
        )
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.loads(f.read())
        # 兼容 HTML 入口与纯 JS 入口：取 manifest 中标记为 isEntry 的产物
        entry = next((v for v in manifest.values() if isinstance(v, dict) and v.get("isEntry")), None)
        js_file = (entry or {}).get("file") or ""
        if not js_file:
            raise ValueError("manifest 缺少入口文件")
        styles = [f'<link rel="stylesheet" href="/static/dist/{css}">' for css in entry.get("css", [])]
        script = f'<script type="module" crossorigin src="/static/dist/{js_file}"></script>'
        return "\n  ".join([*styles, script])
    except Exception:
        return (
            "<!-- 前端尚未构建：请进入 frontend/ 执行 npm install && npm run build -->"
        )


@app.route("/")
def index():
    if not is_login():
        return redirect(url_for("login"))
    return render_template(
        "index.html",
        version=app.config["APP_VERSION"],
        plugin_flags=PLUGIN_FLAGS,
        frontend_scripts=_frontend_scripts(),
    )


# 已移除图片代理逻辑（测试版不再需要跨域代理）


# 获取配置数据
@app.route("/data")
def get_data():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    data = Config.read_json(CONFIG_PATH)
    # 确保有秒级刷新默认值（不做迁移逻辑）
    perf = data.get('performance') if isinstance(data, dict) else None
    if not isinstance(perf, dict):
        data['performance'] = {
            'calendar_refresh_interval_seconds': DEFAULT_REFRESH_SECONDS,
            'aired_refresh_time': '00:00',
            'cloud_unarchive_timeout_seconds': 100,
            'backup_enabled': True,
            'backup_max_count': 4,
            'emby_library_refresh_interval_seconds': DEFAULT_EMBY_REFRESH_SECONDS,
            'feiniu_library_refresh_interval_seconds': DEFAULT_FEINIU_REFRESH_SECONDS,
        }
    else:
        if 'calendar_refresh_interval_seconds' not in perf:
            data['performance']['calendar_refresh_interval_seconds'] = DEFAULT_REFRESH_SECONDS
        if 'aired_refresh_time' not in perf:
            data['performance']['aired_refresh_time'] = '00:00'
        if 'cloud_unarchive_timeout_seconds' not in perf or perf.get('cloud_unarchive_timeout_seconds') in [None, ""]:
            data['performance']['cloud_unarchive_timeout_seconds'] = 100
        if 'backup_enabled' not in perf:
            data['performance']['backup_enabled'] = True
        if 'backup_max_count' not in perf:
            data['performance']['backup_max_count'] = 4
        if 'emby_library_refresh_interval_seconds' not in perf:
            data['performance']['emby_library_refresh_interval_seconds'] = DEFAULT_EMBY_REFRESH_SECONDS
        if 'feiniu_library_refresh_interval_seconds' not in perf:
            data['performance']['feiniu_library_refresh_interval_seconds'] = DEFAULT_FEINIU_REFRESH_SECONDS

    # 任务设置：自动清理已完成任务默认值（默认关闭，保留 7 天）
    task_settings = data.get('task_settings') if isinstance(data, dict) else None
    if not isinstance(task_settings, dict):
        data['task_settings'] = task_settings = {}
    if 'auto_cleanup_completed_tasks' not in task_settings:
        data['task_settings']['auto_cleanup_completed_tasks'] = 'disabled'
    if 'auto_cleanup_completed_days' not in task_settings or task_settings.get('auto_cleanup_completed_days') in [None, ""]:
        data['task_settings']['auto_cleanup_completed_days'] = 7

    # 确保海报语言有默认值
    if 'poster_language' not in data:
        data['poster_language'] = 'zh-CN'

    # 初始化追剧日历时区模式（原始时区 / 本地时区）
    if 'calendar_timezone_mode' not in data:
        data['calendar_timezone_mode'] = 'original'
    # 初始化本地时区（用于 Trakt 播出时间转换与本地时间判断）
    if 'local_timezone' not in data:
        # 默认按照北京时间处理，也支持用户后续在配置文件中手动修改
        data['local_timezone'] = 'Asia/Shanghai'

    # 初始化 Trakt 配置
    if 'trakt' not in data or not isinstance(data.get('trakt'), dict):
        data['trakt'] = {'client_id': ''}
    else:
        data['trakt'].setdefault('client_id', '')

    # 处理插件配置中的多账号支持字段，将数组格式转换为逗号分隔的字符串用于显示
    if "plugins" in data:
        # 处理Plex的quark_root_path
        if "plex" in data["plugins"] and "quark_root_path" in data["plugins"]["plex"]:
            data["plugins"]["plex"]["quark_root_path"] = format_array_config_for_display(
                data["plugins"]["plex"]["quark_root_path"]
            )

        # 处理AList的storage_id
        if "alist" in data["plugins"] and "storage_id" in data["plugins"]["alist"]:
            data["plugins"]["alist"]["storage_id"] = format_array_config_for_display(
                data["plugins"]["alist"]["storage_id"]
            )

    # 初始化插件配置模式（如果不存在）
    if "plugin_config_mode" not in data:
        data["plugin_config_mode"] = {
            "aria2": "independent",
            "alist_strm_gen": "independent",
            "emby": "independent"
        }
    
    # 初始化全局插件配置（如果不存在）
    if "global_plugin_config" not in data:
        data["global_plugin_config"] = {
            "aria2": {
                "auto_download": True,
                "pause": False,
                "auto_delete_quark_files": False
            },
            "alist_strm_gen": {
                "auto_gen": True
            },
            "emby": {
                "try_match": True,
                "media_id": ""
            }
        }

    # 初始化推送通知类型配置（如果不存在）
    if "push_notify_type" not in data:
        data["push_notify_type"] = "full"

    # 初始化TMDB配置（如果不存在）
    if "tmdb_api_key" not in data:
        data["tmdb_api_key"] = ""

    # 初始化GitHub访问令牌（如果不存在；用于新版检测接口避免限流，可留空）
    if "github_token" not in data:
        data["github_token"] = ""

    # 初始化搜索来源默认结构
    if "source" not in data or not isinstance(data.get("source"), dict):
        data["source"] = {}
    # CloudSaver 默认字段
    data["source"].setdefault("cloudsaver", {"server": "", "username": "", "password": "", "token": ""})
    # PanSou 默认字段
    data["source"].setdefault("pansou", {"server": "https://so.252035.xyz"})

    # 旧版升级：打开 Web 时若配置仍缺字段则自动补全并写回（服务未重启时也能迁移）
    if migrate_task_share_metadata_fields(data, fetch_author=False):
        Config.write_json(CONFIG_PATH, data)
        global config_data
        config_data = data
        data = {**data, "tasklist": [dict(task) for task in data.get("tasklist") or []]}
    if _tasklist_needs_share_author_migration(data):
        start_share_author_metadata_migration_background()

    # 发送webui信息，但不发送密码原文
    data["webui"] = {
        "username": config_data["webui"]["username"],
        "password": config_data["webui"]["password"]
    }
    data["api_token"] = get_login_token()
    data["task_plugins_config_default"] = task_plugins_config_default
    task_settings["transfer_classification"] = normalize_transfer_classification(task_settings.get("transfer_classification"))
    _attach_transfer_destinations(data)
    return jsonify({"success": True, "data": data})


def sync_task_plugins_config():
    """同步更新所有任务的插件配置
    
    1. 检查每个任务的插件配置
    2. 如果插件配置不存在，使用默认配置
    3. 如果插件配置存在但缺少新的配置项，添加默认值
    4. 保留原有的自定义配置
    5. 只处理已启用的插件（通过PLUGIN_FLAGS检查）
    6. 清理被禁用插件的配置
    7. 应用全局插件配置（如果启用）
    """
    global config_data, task_plugins_config_default
    
    # 如果没有任务列表，直接返回
    if not config_data.get("tasklist"):
        return
        
    # 获取禁用的插件列表
    disabled_plugins = set()
    if PLUGIN_FLAGS:
        disabled_plugins = {name.lstrip('-') for name in PLUGIN_FLAGS.split(',')}
    
    # 获取插件配置模式
    plugin_config_mode = config_data.get("plugin_config_mode", {})
    global_plugin_config = config_data.get("global_plugin_config", {})
        
    # 遍历所有任务
    for task in config_data["tasklist"]:
        # 确保任务有addition字段
        if "addition" not in task:
            task["addition"] = {}
            
        # 清理被禁用插件的配置
        for plugin_name in list(task["addition"].keys()):
            if plugin_name in disabled_plugins:
                del task["addition"][plugin_name]
            
        # 遍历所有插件的默认配置
        for plugin_name, default_config in task_plugins_config_default.items():
            # 跳过被禁用的插件
            if plugin_name in disabled_plugins:
                continue
            
            # 检查是否使用全局配置模式
            if plugin_name in plugin_config_mode and plugin_config_mode[plugin_name] == "global":
                # 使用全局配置
                if plugin_name in global_plugin_config:
                    task["addition"][plugin_name] = global_plugin_config[plugin_name].copy()
                else:
                    task["addition"][plugin_name] = default_config.copy()
            else:
                # 使用独立配置
                if plugin_name not in task["addition"]:
                    task["addition"][plugin_name] = default_config.copy()
                else:
                    # 如果任务中有该插件的配置，检查是否有新的配置项
                    current_config = task["addition"][plugin_name]
                    # 确保current_config是字典类型
                    if not isinstance(current_config, dict):
                        # 如果不是字典类型，使用默认配置
                        task["addition"][plugin_name] = default_config.copy()
                        continue
                        
                    # 遍历默认配置的每个键值对
                    for key, default_value in default_config.items():
                        if key not in current_config:
                            current_config[key] = default_value


def parse_comma_separated_config(value):
    """解析逗号分隔的配置字符串为数组"""
    if isinstance(value, str) and value.strip():
        # 分割字符串，去除空白字符
        items = [item.strip() for item in value.split(',') if item.strip()]
        # 如果只有一个项目，返回字符串（向后兼容）
        return items[0] if len(items) == 1 else items
    return value

def format_array_config_for_display(value):
    """将数组配置格式化为逗号分隔的字符串用于显示"""
    if isinstance(value, list):
        return ', '.join(value)
    return value

# 更新数据
@app.route("/update", methods=["POST"])
@_transfer_file_operation
def update():
    global config_data
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"success": False, "message": "配置格式无效"}), 400
    old_tasks = list(config_data.get("tasklist") or [])
    try:
        if "task_settings" in payload:
            settings = payload["task_settings"]
            if not isinstance(settings, dict):
                raise ValueError("任务设置格式无效")
            prior = (config_data.get("task_settings") or {}).get("transfer_classification")
            if "transfer_classification" in settings:
                settings["transfer_classification"] = normalize_transfer_classification(settings["transfer_classification"], strict=True)
            elif prior is not None:
                settings["transfer_classification"] = prior
        if "tasklist" in payload:
            tasks = payload["tasklist"]
            if not isinstance(tasks, list) or any(not isinstance(task, dict) for task in tasks):
                raise ValueError("任务列表格式无效")
            previous = {_task_path_key(task): task for task in old_tasks}
            new_keys = [_task_path_key(task) for task in tasks]
            rdb = RecordDB()
            try:
                if any(key in previous and new_keys.count(key) != 1 for key in rdb.get_task_transfer_moves()):
                    raise ValueError("请先在「文件整理」核验目录移动，再删除任务或修改任务名称、原保存路径")
            finally:
                rdb.close()
            for task in tasks:
                task.pop("transfer_destination", None)
                task.pop("_task_save_path", None)
                prior = previous.get(_task_path_key(task), {}).get("transfer_classification")
                if "transfer_classification" in task:
                    task["transfer_classification"] = normalize_task_classification(
                        task["transfer_classification"], _task_save_path(task), strict=True,
                    )
                elif prior is not None:
                    task["transfer_classification"] = prior
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    # 只比较"客户端提交的任务数据"：只有用户真的改了任务才清缓存，
    # 服务端补元数据造成的差异不会误判（否则每次保存前端刷新都会走冷启动）
    global _LAST_SAVED_TASKLIST_SIGNATURE
    _incoming_tasks = payload.get("tasklist")
    incoming_tasklist_signature = _tasklist_signature(_incoming_tasks) if _incoming_tasks is not None else None
    # 保存前先记录旧任务名与其 tmdb 绑定，用于自动清理
    old_task_map = {}
    for t in old_tasks:
        name = t.get("taskname") or t.get("task_name") or ""
        cal = (t.get("calendar_info") or {})
        match = (cal.get("match") or {})
        if name:
            old_task_map[name] = {
                "tmdb_id": match.get("tmdb_id") or cal.get("tmdb_id"),
                "save_path": t.get("savepath") or t.get("save_path") or "",
                # 记下旧链接：保存时换了链接说明用户自己修了失效/出错的分享
                "shareurl": (t.get("shareurl") or "").strip(),
                "shareurl_ban": t.get("shareurl_ban"),
            }
    
    # 记录旧的海报语言设置
    old_poster_language = config_data.get('poster_language', 'zh-CN')
    # 记录旧的播出集数刷新时间设置
    old_perf = config_data.get('performance', {}) if isinstance(config_data, dict) else {}
    old_aired_refresh_time = old_perf.get('aired_refresh_time', '00:00')
    # 记录旧的 Trakt Client ID，用于判断是否首次配置
    old_trakt_client_id = ''
    try:
        old_trakt_client_id = (config_data.get("trakt", {}) or {}).get("client_id", "") or ""
        old_trakt_client_id = str(old_trakt_client_id).strip()
    except Exception:
        old_trakt_client_id = ''
    dont_save_keys = ["task_plugins_config_default", "api_token"]
    for key, value in payload.items():
        if key not in dont_save_keys:
            if key == "webui":
                # 更新 webui 凭据（禁止保存空用户名或密码）
                username = str(value.get("username", "") or "").strip()
                password = str(value.get("password", "") or "").strip()
                if not username and not password:
                    return jsonify({"success": False, "message": "用户名和密码不能为空"})
                if not username:
                    return jsonify({"success": False, "message": "用户名不能为空"})
                if not password:
                    return jsonify({"success": False, "message": "密码不能为空"})
                config_data["webui"]["username"] = username
                config_data["webui"]["password"] = password
            elif key == "plugins":
                # 处理插件配置中的多账号支持字段
                if "plex" in value and "quark_root_path" in value["plex"]:
                    value["plex"]["quark_root_path"] = parse_comma_separated_config(
                        value["plex"]["quark_root_path"]
                    )

                if "alist" in value and "storage_id" in value["alist"]:
                    value["alist"]["storage_id"] = parse_comma_separated_config(
                        value["alist"]["storage_id"]
                    )

                config_data.update({key: value})
            elif key == "tmdb_api_key":
                # 更新TMDB API密钥
                config_data[key] = value
            elif key == "github_token":
                # 更新GitHub访问令牌（去除首尾空白）
                config_data[key] = (value or '').strip()
            elif key == "trakt":
                # 更新 Trakt 配置，仅接收 client_id 字段，其它字段忽略
                if not isinstance(value, dict):
                    value = {}
                trakt_cfg = config_data.get("trakt") if isinstance(config_data.get("trakt"), dict) else {}
                trakt_cfg["client_id"] = (value.get("client_id") or "").strip()
                config_data["trakt"] = trakt_cfg
            else:
                config_data.update({key: value})
    
    # 同步更新任务的插件配置
    sync_task_plugins_config()
    
    # 记录新的 Trakt Client ID
    try:
        new_trakt_client_id = (config_data.get("trakt", {}) or {}).get("client_id", "") or ""
        new_trakt_client_id = str(new_trakt_client_id).strip()
    except Exception:
        new_trakt_client_id = ''
    
    # 保存配置的执行步骤，异步执行
    try:
        prev_tmdb = (config_data.get('tmdb_api_key') or '').strip()
        new_tmdb = None
        for key, value in request.json.items():
            if key == 'tmdb_api_key':
                new_tmdb = (value or '').strip()
                break
    except Exception:
        prev_tmdb, new_tmdb = '', None

    import threading
    def _post_update_tasks(old_task_map_snapshot, prev_tmdb_value, new_tmdb_value, old_poster_lang, old_aired_refresh_time_value, prev_trakt_client_id_value, new_trakt_client_id_value):
        # 记录本次保存是否真的产生了数据变更（决定要不要清日历缓存）
        changed_in_thread = False
        # 检查海报语言设置是否改变
        new_poster_language = config_data.get('poster_language', 'zh-CN')
        if old_poster_lang != new_poster_language:
            try:
                # 清空现有海报
                clear_all_posters()
                # 重新下载所有海报
                redownload_all_posters()
                changed_in_thread = True
            except Exception as e:
                logging.error(f"重新下载海报失败: {e}")
        
        # 检查播出集数刷新时间是否改变
        new_perf = config_data.get('performance', {}) if isinstance(config_data, dict) else {}
        new_aired_refresh_time = new_perf.get('aired_refresh_time', '00:00')
        if old_aired_refresh_time_value != new_aired_refresh_time:
            try:
                # 立即重新计算所有已播出集数，使用新的刷新时间设置
                recompute_all_seasons_aired_daily()
                changed_in_thread = True
                # 通知前端日历数据已更新
                notify_calendar_changed('aired_refresh_time_changed')
                logging.info(f"播出集数刷新时间已更改 ({old_aired_refresh_time_value} -> {new_aired_refresh_time})，已重新计算已播出集数")
            except Exception as e:
                logging.warning(f"重新计算已播出集数失败: {e}")
        
        # 保存配置后补任务元数据：延后几秒再跑，避免和保存响应、前端刷任务列表抢资源
        try:
            schedule_calendar_info_ensure('config_updated')
        except Exception as e:
            logging.warning(f"调度日历元数据补全失败: {e}")

        # 在清理逻辑之前，先同步数据库绑定关系到任务配置
        try:
            if sync_task_config_with_database_bindings():
                changed_in_thread = True
        except Exception as e:
            logging.warning(f"同步任务配置失败: {e}")
        
        # 同步内容类型数据
        try:
            if sync_content_type_between_config_and_database():
                changed_in_thread = True
        except Exception as e:
            logging.warning(f"同步内容类型失败: {e}")

        # 基于任务变更进行自动清理：删除的任务、或 tmdb 绑定变更的旧绑定
        try:
            current_tasks = config_data.get('tasklist', [])
            current_map = {}
            for t in current_tasks:
                name = t.get('taskname') or t.get('task_name') or ''
                cal = (t.get('calendar_info') or {})
                match = (cal.get('match') or {})
                if name:
                    current_map[name] = {
                        'tmdb_id': match.get('tmdb_id') or cal.get('tmdb_id')
                    }
            # 被删除的任务
            for name, info in (old_task_map_snapshot or {}).items():
                if name not in current_map:
                    tid = info.get('tmdb_id')
                    if tid:
                        purge_calendar_by_tmdb_id_internal(int(tid))
                        changed_in_thread = True
                    # 任务级数据（指标/终态快照/手动状态/转存记录）一并清理，
                    # 避免残留数据被同名/同路径的新任务继承（进度串数据）
                    try:
                        _purge_task_state_safe(name, info.get('save_path'), remaining_tasks=current_tasks)
                    except Exception:
                        pass
            # 绑定变更：旧与新 tmdb_id 不同，清理旧的
            for name, info in (old_task_map_snapshot or {}).items():
                if name in current_map:
                    old_tid = info.get('tmdb_id')
                    new_tid = current_map[name].get('tmdb_id')
                    if old_tid and old_tid != new_tid:
                        purge_calendar_by_tmdb_id_internal(int(old_tid))
                        changed_in_thread = True
        except Exception as e:
            logging.warning(f"自动清理本地日历缓存失败: {e}")

        # 基于最新任务映射清理孤儿 metrics/seasons（避免残留）
        try:
            tasks = config_data.get('tasklist', [])
            valid_names = []
            valid_pairs = []
            for t in tasks:
                name = t.get('taskname') or t.get('task_name') or ''
                cal = (t.get('calendar_info') or {})
                match = (cal.get('match') or {})
                tid = match.get('tmdb_id') or cal.get('tmdb_id')
                sn = match.get('latest_season_number') or cal.get('latest_season_number')
                if name:
                    valid_names.append(name)
                if tid and sn:
                    try:
                        valid_pairs.append((int(tid), int(sn)))
                    except Exception:
                        pass
            try:
                from app.sdk.db import CalendarDB as _CalDB
                _cal = _CalDB()
                try:
                    if _cal.cleanup_orphan_data(
                        valid_pairs, valid_names, keep_tmdb_ids=_matched_tmdb_ids(tasks)
                    ):
                        changed_in_thread = True
                    # 按名清扫无法识别同名多季/改路径任务的旧行，这里按 (name, path) 精确兜底
                    try:
                        if _cal.cleanup_orphan_task_paths(
                            [(_task_name(t), _task_save_path(t)) for t in tasks if _task_name(t)]
                        ):
                            changed_in_thread = True
                    except Exception:
                        pass
                finally:
                    try:
                        _cal.close()
                    except Exception:
                        pass
                # 清理孤立数据后，也清理可能残留的孤立海报文件
                try:
                    cleanup_orphaned_posters()
                except Exception:
                    pass
            except Exception:
                pass
        except Exception as e:
            logging.warning(f"自动清理孤儿季与指标失败: {e}")


        # 只有本次保存真的改动了数据才清缓存；没有变化时保持缓存热态，
        # 前端保存后的任务列表刷新就不必再走一次 3~4 秒的冷启动
        if changed_in_thread:
            try:
                clear_all_calendar_cache()
            except Exception as e:
                logging.debug(f"清除缓存失败（不影响功能）: {e}")
        else:
            logging.debug("本次保存未产生日历数据变更，跳过缓存清理")

        # 根据最新性能配置重启自动刷新任务
        try:
            restart_calendar_refresh_job()
        except Exception as e:
            logging.warning(f"重启追剧日历自动刷新任务失败: {e}")
        
        # 根据最新性能配置重启 Emby 媒体库自动拉取任务
        try:
            restart_emby_refresh_job()
        except Exception as e:
            logging.warning(f"重启 Emby 媒体库自动拉取任务失败: {e}")

        # 根据最新性能配置重启飞牛影视媒体库自动拉取任务
        try:
            restart_feiniu_refresh_job()
        except Exception as e:
            logging.warning(f"重启飞牛影视媒体库自动拉取任务失败: {e}")
        
        # 根据最新性能配置重启已播出集数更新任务
        try:
            restart_daily_aired_update_job()
        except Exception as e:
            logging.warning(f"重启已播出集数更新任务失败: {e}")

        # 根据最新任务设置重启自动清理已完成任务
        try:
            restart_auto_cleanup_completed_job()
        except Exception as e:
            logging.warning(f"重启自动清理已完成任务失败: {e}")

        # 若首次配置 Trakt Client ID，则为所有节目补齐播出时间
        try:
            if (not prev_trakt_client_id_value) and new_trakt_client_id_value:
                logging.info("首次配置 Trakt Client ID，开始全量同步节目播出时间")
                sync_trakt_airtime_for_all_shows()
        except Exception as e:
            logging.warning(f"首次配置 Trakt 播出时间同步失败: {e}")

        # 如果 TMDB API 从无到有，自动执行一次 bootstrap
        # 其余情况下新增任务的处理由保存流程末尾统一触发（见下方 process_new_tasks_async 线程），
        # 这里不再重复调用，避免同一批任务被处理两次。
        try:
            if (prev_tmdb_value == '' or prev_tmdb_value is None) and new_tmdb_value and new_tmdb_value != '':
                success, msg = do_calendar_bootstrap()
                logging.info(f"首次配置 TMDB API，自动初始化: {success}, {msg}")
        except Exception as e:
            logging.warning(f"自动初始化 bootstrap 失败: {e}")

    # 换链修复的自动重跑必须等配置落盘、reload_tasks 之后才启动，
    # 否则子进程读到的是旧链接（下面 reload_tasks 成功分支里统一触发）。

    
    # 确保性能配置包含秒级字段
    if not isinstance(config_data.get('performance'), dict):
        config_data['performance'] = {
            'calendar_refresh_interval_seconds': DEFAULT_REFRESH_SECONDS,
            'aired_refresh_time': '00:00',
            'cloud_unarchive_timeout_seconds': 100,
            'emby_library_refresh_interval_seconds': DEFAULT_EMBY_REFRESH_SECONDS,
            'feiniu_library_refresh_interval_seconds': DEFAULT_FEINIU_REFRESH_SECONDS,
        }
    else:
        config_data['performance'].setdefault('calendar_refresh_interval_seconds', DEFAULT_REFRESH_SECONDS)
        config_data['performance'].setdefault('aired_refresh_time', '00:00')
        if config_data['performance'].get('cloud_unarchive_timeout_seconds') in [None, ""]:
            config_data['performance']['cloud_unarchive_timeout_seconds'] = 100
        config_data['performance'].setdefault('backup_enabled', True)
        config_data['performance'].setdefault('backup_max_count', 4)
        config_data['performance'].setdefault('emby_library_refresh_interval_seconds', DEFAULT_EMBY_REFRESH_SECONDS)
        config_data['performance'].setdefault('feiniu_library_refresh_interval_seconds', DEFAULT_FEINIU_REFRESH_SECONDS)
    with Config.locked_file(CONFIG_PATH):
        try:
            on_disk = Config.read_json(CONFIG_PATH)
        except FileNotFoundError:
            on_disk = {}
        current_tasks = {_task_path_key(task): task for task in on_disk.get("tasklist") or []}
        for task in config_data.get("tasklist") or []:
            current = current_tasks.get(_task_path_key(task))
            if current is None:
                continue
            if str(task.get("shareurl") or "").strip() == str(current.get("shareurl") or "").strip():
                for field in ("shareurl_ban", "last_run_time"):
                    if field in current:
                        task[field] = current[field]
            else:
                task.pop("shareurl_ban", None)
        Config._replace_json(CONFIG_PATH, config_data)
        try:
            _sync_transfer_task_keys(old_tasks, config_data.get("tasklist") or [])
        except Exception:
            logging.exception("同步任务实际目录状态失败")
    threading.Thread(target=_post_update_tasks, args=(old_task_map, prev_tmdb, new_tmdb, old_poster_language, old_aired_refresh_time, old_trakt_client_id, new_trakt_client_id), daemon=True).start()
    # 更新session token，确保当前会话在用户名密码更改后仍然有效
    session["token"] = get_login_token()
    # 重新加载任务
    if reload_tasks():
        # 通知前端热更新：任务数据有变化才清日历/任务列表缓存，
        # 没变化时只推送轻量通知（避免每次保存都把前端打进冷启动）
        try:
            tasklist_changed = (
                incoming_tasklist_signature is None
                or incoming_tasklist_signature != _LAST_SAVED_TASKLIST_SIGNATURE
            )
            notify_calendar_changed('task_updated' if tasklist_changed else 'config_saved')
            _LAST_SAVED_TASKLIST_SIGNATURE = incoming_tasklist_signature
        except Exception:
            pass
        
        # 立即启动新任务的异步处理，不等待
        threading.Thread(target=process_new_tasks_async, daemon=True).start()

        # 用户换掉失效/出错的分享链接：这里识别出来，在后台自动跑一次该任务。
        # 换链后任务立刻从「待处理」消失，只等定时任务的话用户会以为修复没生效。
        auto_rerun_tasks = []
        try:
            auto_rerun_tasks = _detect_shareurl_fixed_tasks(old_task_map)
        except Exception as e:
            logging.warning(f"识别换链修复任务失败: {e}")
        if auto_rerun_tasks:
            try:
                _schedule_task_auto_rerun(
                    auto_rerun_tasks,
                    reason="换链修复后自动重跑",
                    delay_seconds=2.0,
                    require_pending=False,
                )
            except Exception as e:
                logging.warning(f"安排换链任务自动重跑失败: {e}")

        logging.info(">>> 配置更新成功")
        return jsonify({
            "success": True,
            "message": "配置更新成功",
            "auto_rerun_tasks": [t.get("taskname") or t.get("task_name") for t in auto_rerun_tasks],
        })
    else:
        logging.info(">>> 配置更新失败")
        return jsonify({"success": False, "message": "配置更新失败"})


# 新版检测代理：前端带令牌时经此接口请求GitHub（避免API限流），无令牌时前端仍直连GitHub
@app.route("/api/check_update")
def api_check_update():
    try:
        token = (config_data.get('github_token') or '').strip()
        headers = {'Accept': 'application/vnd.github+json'}
        if token:
            headers['Authorization'] = f'Bearer {token}'
        resp = requests.get(
            'https://api.github.com/repos/sisheng36/quark-auto-save-x/tags',
            headers=headers,
            timeout=8
        )
        try:
            return jsonify(resp.json()), resp.status_code
        except Exception:
            return jsonify({'error': 'invalid response'}), resp.status_code
    except Exception as e:
        return jsonify({'error': str(e)}), 502


# 处理运行脚本请求
@app.route("/run_script_now", methods=["POST"])
def run_script_now():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    tasklist = request.json.get("tasklist", [])
    command = [PYTHON_PATH, "-u", SCRIPT_PATH, CONFIG_PATH]
    logging.info(
        f">>> 开始执行手动运行任务 [{tasklist[0].get('taskname') if len(tasklist)>0 else 'ALL'}]"
    )

    def generate_output():
        # 全局变量：跟踪上一次输出是否是空行
        last_was_empty = False
        
        # 设置环境变量
        process_env = os.environ.copy()
        process_env["PYTHONIOENCODING"] = "utf-8"
        if tasklist:
            process_env["TASKLIST"] = json.dumps(tasklist, ensure_ascii=False)
            # 添加原始任务索引的环境变量
            if len(tasklist) == 1:
                # 单任务手动运行：前端传入 original_index，用于日志展示
                if 'original_index' in request.json:
                    process_env["ORIGINAL_TASK_INDEX"] = str(request.json['original_index'])
                # 单任务手动运行应忽略执行周期和任务进度限制（包括自动模式下进度100%也要执行）
                process_env["IGNORE_EXECUTION_RULES"] = "1"
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=process_env,
        )
        try:
            for line in iter(process.stdout.readline, ""):
                stripped_line = line.strip()
                # 检查是否是空行
                is_empty = not stripped_line
                
                # 如果是空行且上一次也是空行，跳过本次输出
                if is_empty and last_was_empty:
                    continue
                
                # 输出日志（空行也输出，但避免连续空行）
                if is_empty:
                    logging.info("")
                    last_was_empty = True
                else:
                    _log_subprocess_line(stripped_line)
                    last_was_empty = False
                
                yield f"data: {line}\n\n"
            yield "data: [DONE]\n\n"
        finally:
            process.stdout.close()
            process.wait()
            # 结束通知：仅在正常退出时记录成功日志，非零退出码记录警告
            try:
                task_name = tasklist[0].get('taskname') if len(tasklist) > 0 else 'ALL'
            except Exception:
                task_name = 'ALL'
            if process.returncode == 0:
                logging.info(f">>> 手动运行任务 [{task_name}] 执行成功")
                # 手动运行任务完成后，清除缓存以确保前端能获取到最新的已转存数
                try:
                    notify_calendar_changed('manual_task_completed')
                except Exception:
                    pass
            else:
                logging.warning(f">>> 手动运行任务 [{task_name}] 执行完成但返回非零退出码: {process.returncode}")

    return Response(
        stream_with_context(generate_output()),
        content_type="text/event-stream;charset=utf-8",
    )


@app.route("/api/runtime_logs")
def api_runtime_logs():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    # 优先使用 days 参数（按时间范围），如果没有则使用 limit 参数（按条数，保持向后兼容）
    days = request.args.get("days")
    limit = request.args.get("limit")

    # max_lines：最多返回多少条（取最新 N 条）。不传则不裁剪，此时 total 与 logs 条数相等；
    # 传了才会出现 truncated=True（logs 只剩最新 N 条，total 仍是裁剪前的完整条数）
    max_lines = request.args.get("max_lines")
    if max_lines is not None:
        try:
            max_lines_int = int(max_lines)
        except (ValueError, TypeError):
            max_lines_int = None
        if max_lines_int is not None and max_lines_int > 0:
            max_lines = max_lines_int
        else:
            max_lines = None
    else:
        max_lines = None

    if days is not None:
        try:
            days_float = float(days)
            logs, truncated, total = get_recent_runtime_logs(
                days=days_float, max_lines=max_lines
            )
        except (ValueError, TypeError):
            # 如果 days 参数无效，回退到 limit 参数
            limit = limit or 600
            logs, truncated, total = get_recent_runtime_logs(
                limit=limit, max_lines=max_lines
            )
    else:
        # 如果没有 days 参数，使用 limit 参数（保持向后兼容）
        limit = limit or 600
        logs, truncated, total = get_recent_runtime_logs(
            limit=limit, max_lines=max_lines
        )

    return jsonify({
        "success": True,
        "logs": logs,
        "truncated": truncated,
        "total": total,
    })


# -------------------- 追剧日历：任务提取与匹配辅助 --------------------
def purge_calendar_by_tmdb_id_internal(tmdb_id: int, force: bool = False) -> bool:
    """内部工具：按 tmdb_id 清理 shows/seasons/episodes，并尝试删除本地海报文件
    :param force: True 时无视是否仍被其他任务引用，强制删除
    """
    try:
        # 若仍有其他任务引用同一 tmdb_id，则（默认）跳过删除以避免误删共享资源；带 force 则继续
        if not force:
            try:
                tasks = config_data.get('tasklist', [])
                for t in tasks:
                    cal = (t.get('calendar_info') or {})
                    match = (cal.get('match') or {})
                    bound = match.get('tmdb_id') or cal.get('tmdb_id')
                    if bound and int(bound) == int(tmdb_id):
                        # 获取海报文件名用于日志提示
                        try:
                            db = CalendarDB()
                            show = db.get_show(int(tmdb_id))
                            poster_path = show.get('poster_local_path', '') if show else ''
                            if poster_path and poster_path.startswith('/cache/images/'):
                                poster_filename = poster_path.replace('/cache/images/', '')
                            else:
                                poster_filename = f"poster_{tmdb_id}"
                        except Exception:
                            poster_filename = f"poster_{tmdb_id}"
                        logging.debug(f"跳过清理海报文件 {poster_filename}（仍被其他任务引用）")
                        return True
            except Exception:
                pass
        db = CalendarDB()
        # 删除数据库前，尝试删除本地海报文件
        try:
            show = db.get_show(int(tmdb_id))
            poster_rel = (show or {}).get('poster_local_path') or ''
            if poster_rel and poster_rel.startswith('/cache/images/'):
                fname = poster_rel.replace('/cache/images/', '')
                fpath = os.path.join(CACHE_IMAGES_DIR, fname)
                if os.path.exists(fpath):
                    os.remove(fpath)
        except Exception as e:
            logging.warning(f"删除海报文件失败: {e}")
        db.delete_show(int(tmdb_id))
        return True
    except Exception as e:
        logging.warning(f"内部清理失败 tmdb_id={tmdb_id}: {e}")
        return False


def purge_orphan_calendar_shows_internal() -> int:
    """删除未被任何任务引用的 shows（连带 seasons/episodes 与海报），返回清理数量"""
    try:
        tasks = config_data.get('tasklist', [])
        referenced = set()
        for t in tasks:
            cal = (t.get('calendar_info') or {})
            match = (cal.get('match') or {})
            tid = match.get('tmdb_id') or cal.get('tmdb_id')
            if tid:
                try: referenced.add(int(tid))
                except Exception: pass
        db = CalendarDB()
        cur = db.conn.cursor()
        try:
            cur.execute('SELECT tmdb_id FROM shows')
            ids = [int(r[0]) for r in cur.fetchall()]
        except Exception:
            ids = []
        removed = 0
        for tid in ids:
            if tid not in referenced:
                if purge_calendar_by_tmdb_id_internal(int(tid), force=True):
                    removed += 1
        return removed
    except Exception:
        return 0
def sync_content_type_between_config_and_database() -> bool:
    """同步任务配置和数据库之间的内容类型数据。
    确保两个数据源的 content_type 保持一致。
    """
    try:
        from app.sdk.db import CalendarDB
        cal_db = CalendarDB()
        
        tasks = config_data.get('tasklist', [])
        changed = False
        synced_count = 0
        
        for task in tasks:
            task_name = task.get('taskname') or task.get('task_name') or ''
            if not task_name:
                continue
                
            # 获取任务配置中的内容类型（优先使用 task.content_type，其次使用 extracted.content_type）
            cal = task.get('calendar_info') or {}
            extracted = cal.get('extracted') or {}
            config_content_type = task.get('content_type') or extracted.get('content_type', '')
            
            # 通过任务名称查找绑定的节目
            bound_show = cal_db.get_show_by_task_name(task_name)
            
            if bound_show:
                # 任务已绑定到数据库中的节目
                tmdb_id = bound_show['tmdb_id']
                db_content_type = bound_show.get('content_type', '')
                
                # 如果数据库中没有内容类型，但任务配置中有，则同步到数据库
                if not db_content_type and config_content_type:
                    cal_db.update_show_content_type(tmdb_id, config_content_type)
                    changed = True
                    synced_count += 1
                    logging.debug(f"同步内容类型到数据库 - 任务: '{task_name}', 类型: '{config_content_type}', tmdb_id: {tmdb_id}")
                
                # 若两边不一致：以任务配置优先，同步到数据库
                elif db_content_type and config_content_type and db_content_type != config_content_type:
                    cal_db.update_show_content_type(tmdb_id, config_content_type)
                    changed = True
                    synced_count += 1
                    logging.debug(f"覆盖数据库内容类型为任务配置值 - 任务: '{task_name}', 配置: '{config_content_type}', 原DB: '{db_content_type}', tmdb_id: {tmdb_id}")
                # 如果数据库有类型但任务配置没有，则回填到配置
                elif db_content_type and not config_content_type:
                    # 同时设置到 task.content_type 和 extracted.content_type，保持数据一致性
                    task['content_type'] = db_content_type
                    if 'calendar_info' not in task:
                        task['calendar_info'] = {}
                    if 'extracted' not in task['calendar_info']:
                        task['calendar_info']['extracted'] = {}
                    task['calendar_info']['extracted']['content_type'] = db_content_type
                    changed = True
                    synced_count += 1
                    logging.debug(f"同步内容类型到任务配置 - 任务: '{task_name}', 类型: '{db_content_type}', tmdb_id: {tmdb_id}")
            else:
                # 任务没有绑定到数据库中的节目，但任务配置中有内容类型
                # 这种情况需要先通过 TMDB 匹配建立绑定关系，然后同步内容类型
                if config_content_type:
                    # 检查任务是否有 TMDB 匹配信息
                    match = cal.get('match') or {}
                    tmdb_id = match.get('tmdb_id')
                    
                    if tmdb_id:
                        # 任务有 TMDB 匹配信息，检查数据库中是否有对应的节目
                        show = cal_db.get_show(tmdb_id)
                        if show:
                            # 节目存在，建立绑定关系并设置内容类型
                            cal_db.bind_task_to_show(tmdb_id, task_name)
                            cal_db.update_show_content_type(tmdb_id, config_content_type)
                            changed = True
                            synced_count += 1
                            logging.debug(f"建立绑定关系并同步内容类型 - 任务: '{task_name}', 类型: '{config_content_type}', tmdb_id: {tmdb_id}")
                        else:
                            logging.debug(f"任务配置中的 TMDB ID 在数据库中不存在 - 任务: '{task_name}', tmdb_id: {tmdb_id}")
        
        if changed:
            logging.debug(f"内容类型同步完成，共同步了 {synced_count} 个任务")
            Config.write_json(CONFIG_PATH, config_data)
            
        return changed
        
    except Exception as e:
        logging.debug(f"内容类型同步失败: {e}")
        return False

def chosen_season_number(task, seasons) -> int:
    """任务自己的季优先；提取不到时才用最新已播季。"""
    aired = pick_latest_aired_season_number(seasons)
    return choose_match_season(task, aired or None)


def show_season_for_upsert(tmdb_id, candidate=None) -> int:
    """节目表只能存一个季号时，保留各任务季号里的较大值。"""
    return show_latest_season_number(config_data.get('tasklist') or [], tmdb_id, candidate)


def keep_seasons_for_show(tmdb_id, extra=None):
    """清理季数据时，保留仍被任一任务引用的季，以及本次正在写入的季。"""
    keep = [
        season
        for show_id, season in collect_referenced_seasons(config_data.get('tasklist') or [])
        if int(show_id) == int(tmdb_id)
    ]
    try:
        extra_season = int(extra) if extra else None
    except (TypeError, ValueError):
        extra_season = None
    if extra_season and extra_season > 0 and extra_season not in keep:
        keep.append(extra_season)
    return keep


def _ensure_season_metadata(cal_db, tmdb_service, tmdb_id, season_number) -> str:
    """任务季在本地没有季数据时补拉。已有季名称和集数则直接返回。"""
    tmdb_id = int(tmdb_id)
    season_number = int(season_number)
    try:
        existing = cal_db.get_season(tmdb_id, season_number) or {}
    except Exception:
        existing = {}
    if existing and int(existing.get('episode_count') or 0) > 0 and (existing.get('season_name') or '').strip():
        return existing.get('season_name') or ''
    if not tmdb_service:
        return (existing.get('season_name') or '') if existing else ''

    season = tmdb_service.get_tv_show_episodes(tmdb_id, season_number) or {}
    episodes = season.get('episodes') or []
    raw_name = season.get('name') or ''
    try:
        season_name = tmdb_service.process_season_name(raw_name) if raw_name else ''
    except Exception:
        season_name = raw_name
    if not season_name:
        season_name = f'第{season_number}季'

    from time import time as _now
    now_ts = int(_now())
    valid_eps = []
    for ep in episodes:
        try:
            episode_number = int(ep.get('episode_number') or 0)
        except (TypeError, ValueError):
            continue
        if episode_number <= 0:
            continue
        valid_eps.append(episode_number)
        cal_db.upsert_episode(
            tmdb_id=tmdb_id,
            season_number=season_number,
            episode_number=episode_number,
            name=ep.get('name') or '',
            overview=ep.get('overview') or '',
            air_date=ep.get('air_date') or '',
            runtime=ep.get('runtime'),
            ep_type=(ep.get('episode_type') or ep.get('type')),
            updated_at=now_ts,
        )
    if episodes:
        try:
            cal_db.prune_season_episodes_not_in(tmdb_id, season_number, valid_eps)
        except Exception:
            pass
        try:
            update_episodes_air_date_local(cal_db, tmdb_id, season_number, episodes)
        except Exception:
            pass
    episode_count = len(valid_eps) if episodes else int(existing.get('episode_count') or 0)
    cal_db.upsert_season(
        tmdb_id,
        season_number,
        episode_count,
        f'/tv/{tmdb_id}/season/{season_number}',
        season_name,
    )
    return season_name


def reconcile_task_seasons(tasks=None, tmdb_service=None, cal_db=None) -> bool:
    """名称或路径能提取出季号、且用户没有手动锁定时，把错误的最新季改回该季。

    季号未变但本地缺该季数据行（如曾被孤儿清理误删）时也会触发补拉，
    避免任务列表显示 0/0 直到下轮定时刷新才恢复。
    """
    if tasks is None:
        tasks = config_data.get('tasklist', []) or []
    changed = False
    to_fetch = []
    seen_pairs = set()
    opened_db = None
    if cal_db is None:
        opened_db = CalendarDB()
        cal_db = opened_db
    for task in tasks:
        if not isinstance(task, dict) or task.get('skip_calendar') is True:
            continue
        try:
            if is_movie_task(task):
                continue
        except Exception:
            pass
        corrected = correct_stored_season(task)
        if corrected:
            changed = True
        match = (task.get('calendar_info') or {}).get('match') or {}
        tmdb_id = match.get('tmdb_id')
        season_number = match.get('latest_season_number')
        if not (tmdb_id and season_number):
            continue
        try:
            pair = (int(tmdb_id), int(season_number))
        except (TypeError, ValueError):
            continue
        if pair in seen_pairs:
            continue
        if corrected:
            seen_pairs.add(pair)
            to_fetch.append(pair)
            continue
        # 季号未变但本地缺该季数据行 → 立即补拉（一次性行为：拉取后会写入季行）
        try:
            if not cal_db.get_season(pair[0], pair[1]):
                seen_pairs.add(pair)
                to_fetch.append(pair)
        except Exception:
            pass
    if changed:
        try:
            Config.write_json(CONFIG_PATH, config_data)
        except Exception as e:
            logging.warning(f"保存纠正后的任务季号失败: {e}")
        try:
            clear_calendar_tasks_cache()
        except Exception:
            pass
    try:
        if not to_fetch:
            return changed
        if tmdb_service is None:
            api_key = (config_data.get('tmdb_api_key') or '').strip()
            if api_key:
                try:
                    tmdb_service = TMDBService(api_key, get_poster_language_setting())
                except Exception:
                    tmdb_service = None
        if not tmdb_service:
            return changed
        seen = set()
        touched_shows = set()
        for tmdb_id, season_number in to_fetch:
            key = (tmdb_id, season_number)
            if key in seen:
                continue
            seen.add(key)
            touched_shows.add(tmdb_id)
            try:
                _ensure_season_metadata(cal_db, tmdb_service, tmdb_id, season_number)
            except Exception as e:
                logging.debug(f"补拉任务季元数据失败 tmdb_id={tmdb_id} season={season_number}: {e}")
        for tmdb_id in touched_shows:
            try:
                cal_db.update_show_latest_season_number(int(tmdb_id), int(show_season_for_upsert(tmdb_id)))
            except Exception:
                pass
    finally:
        if opened_db is not None:
            try:
                opened_db.close()
            except Exception:
                pass
    return changed


def sync_task_config_with_database_bindings() -> bool:
    """双向同步任务配置和数据库之间的 TMDB 匹配信息。
    确保两个数据源的 TMDB 绑定关系保持一致。
    """
    try:
        from app.sdk.db import CalendarDB
        cal_db = CalendarDB()
        
        tasks = config_data.get('tasklist', [])
        changed = False
        synced_count = 0
        
        for task in tasks:
            task_name = task.get('taskname') or task.get('task_name') or ''
            if not task_name:
                continue
                
            # 获取任务配置中的 TMDB 匹配信息
            cal = task.get('calendar_info') or {}
            match = cal.get('match') or {}
            config_tmdb_id = match.get('tmdb_id')
            
            # 通过任务名称查找数据库中的绑定关系
            bound_show = cal_db.get_show_by_task_name(task_name)
            db_tmdb_id = bound_show['tmdb_id'] if bound_show else None
            
            # 双向同步逻辑
            if config_tmdb_id and not db_tmdb_id:
                # 任务配置中有 TMDB ID，但数据库中没有绑定关系 → 同步到数据库
                # 首先检查该 TMDB ID 对应的节目是否存在
                show = cal_db.get_show(config_tmdb_id)
                if show:
                    # 节目存在，建立绑定关系
                    cal_db.bind_task_to_show(config_tmdb_id, task_name)
                    changed = True
                    synced_count += 1
                    logging.debug(f"同步绑定关系到数据库 - 任务: '{task_name}', tmdb_id: {config_tmdb_id}, 节目: '{show.get('name', '')}'")
                else:
                    logging.debug(f"任务配置中的 TMDB ID 在数据库中不存在 - 任务: '{task_name}', tmdb_id: {config_tmdb_id}")
                    
            elif db_tmdb_id and not config_tmdb_id:
                # 数据库中有绑定关系，但任务配置中没有 TMDB ID → 同步到任务配置
                show = cal_db.get_show(db_tmdb_id)
                if show:
                    # 确保 calendar_info 结构存在
                    if 'calendar_info' not in task:
                        task['calendar_info'] = {}
                    if 'match' not in task['calendar_info']:
                        task['calendar_info']['match'] = {}
                    
                    # 同步数据库信息到任务配置。季号用任务自己的，不用节目级最新季。
                    latest_season_number = season_when_filling_binding(task, show.get('latest_season_number', 1))
                    task['calendar_info']['match'].update({
                        'tmdb_id': db_tmdb_id,
                        'matched_show_name': show.get('name', ''),
                        'matched_year': show.get('year', ''),
                        'latest_season_fetch_url': f"/tv/{db_tmdb_id}/season/{latest_season_number}",
                        'latest_season_number': latest_season_number
                    })
                    
                    changed = True
                    synced_count += 1
                    logging.debug(f"同步 TMDB 匹配信息到任务配置 - 任务: '{task_name}', tmdb_id: {db_tmdb_id}, 节目: '{show.get('name', '')}'")
                    
            elif (
                config_tmdb_id
                and db_tmdb_id
                and config_tmdb_id != db_tmdb_id
                and binding_sync_should_overwrite_season(config_tmdb_id, db_tmdb_id)
            ):
                # 两个数据源都有 TMDB ID，但不一致 → 以数据库为准（因为数据库是权威数据源）
                # TMDB ID 已经一致时不会进入这里，避免用节目级最新季覆盖任务季号。
                show = cal_db.get_show(db_tmdb_id)
                if show:
                    # 确保 calendar_info 结构存在
                    if 'calendar_info' not in task:
                        task['calendar_info'] = {}
                    if 'match' not in task['calendar_info']:
                        task['calendar_info']['match'] = {}
                    
                    # 以数据库为准更新节目，季号仍优先任务自己的季。
                    latest_season_number = season_when_filling_binding(task, show.get('latest_season_number', 1))
                    task['calendar_info']['match'].update({
                        'tmdb_id': db_tmdb_id,
                        'matched_show_name': show.get('name', ''),
                        'matched_year': show.get('year', ''),
                        'latest_season_fetch_url': f"/tv/{db_tmdb_id}/season/{latest_season_number}",
                        'latest_season_number': latest_season_number
                    })
                    
                    changed = True
                    synced_count += 1
                    logging.debug(f"统一 TMDB 匹配信息（以数据库为准） - 任务: '{task_name}', 原配置: {config_tmdb_id}, 数据库: {db_tmdb_id}, 节目: '{show.get('name', '')}'")
        
        if changed:
            logging.debug(f"TMDB 匹配信息双向同步完成，共同步了 {synced_count} 个任务")
            Config.write_json(CONFIG_PATH, config_data)
            
        return changed
        
    except Exception as e:
        logging.debug(f"TMDB 匹配信息同步失败: {e}")
        return False

# —— 日历元数据补全：延后 + 单飞 + 限流 ——
# 保存配置后补 TMDB 匹配是纯后台工作，没必要和「保存响应 + 前端刷任务列表」抢资源：
# 延后几秒再跑、同一时刻只跑一个、单次有时间/请求预算；失败的任务短期不再重试。
_CALENDAR_ENSURE_LOCK = Lock()
_CALENDAR_ENSURE_TIMER = None
_CALENDAR_ENSURE_RUNNING = False
_CALENDAR_ENSURE_PENDING = False
_CALENDAR_ENSURE_DELAY_SECONDS = 6
_CALENDAR_ENSURE_BUDGET_SECONDS = 25
_CALENDAR_ENSURE_MAX_NETWORK_TASKS = 30
_MATCH_RETRY_BLOCK = {}
_MATCH_RETRY_BLOCK_SECONDS = 6 * 3600


def _match_retry_key(task):
    cal = (task or {}).get('calendar_info') or {}
    extracted = cal.get('extracted') or {}
    return (
        (task or {}).get('taskname') or (task or {}).get('task_name') or '',
        (task or {}).get('savepath') or '',
        extracted.get('show_name') or '',
    )


def _match_retry_blocked(task, force=False):
    """拉取失败的任务在冷却期内不再重复请求 TMDB（原来每次保存都会重试一遍）。"""
    if force:
        return False
    expire = _MATCH_RETRY_BLOCK.get(_match_retry_key(task))
    return bool(expire and expire > time.time())


def _mark_match_retry(task, failed):
    key = _match_retry_key(task)
    if failed:
        _MATCH_RETRY_BLOCK[key] = time.time() + _MATCH_RETRY_BLOCK_SECONDS
    else:
        _MATCH_RETRY_BLOCK.pop(key, None)


def schedule_calendar_info_ensure(reason='update', delay=None):
    """延后 + 单飞地执行日历元数据补全；重复调用只会排队一次。

    Returns:
        bool: 本次是否成功排队（已有任务在跑或已排队时返回 False）
    """
    global _CALENDAR_ENSURE_TIMER, _CALENDAR_ENSURE_PENDING, _CALENDAR_ENSURE_RUNNING
    wait = _CALENDAR_ENSURE_DELAY_SECONDS if delay is None else delay
    with _CALENDAR_ENSURE_LOCK:
        if _CALENDAR_ENSURE_RUNNING:
            _CALENDAR_ENSURE_PENDING = True
            return False
        if _CALENDAR_ENSURE_TIMER is not None:
            return False

        def _fire():
            global _CALENDAR_ENSURE_TIMER, _CALENDAR_ENSURE_PENDING, _CALENDAR_ENSURE_RUNNING
            with _CALENDAR_ENSURE_LOCK:
                _CALENDAR_ENSURE_TIMER = None
                _CALENDAR_ENSURE_RUNNING = True
            try:
                ensure_calendar_info_for_tasks(
                    budget_seconds=_CALENDAR_ENSURE_BUDGET_SECONDS,
                    max_network_tasks=_CALENDAR_ENSURE_MAX_NETWORK_TASKS,
                )
            except Exception as e:
                logging.warning(f"日历元数据补全失败({reason}): {e}")
            finally:
                with _CALENDAR_ENSURE_LOCK:
                    _CALENDAR_ENSURE_RUNNING = False
                    rerun = _CALENDAR_ENSURE_PENDING
                    _CALENDAR_ENSURE_PENDING = False
            if rerun:
                schedule_calendar_info_ensure(reason=f'{reason}-rerun')

        timer = Timer(wait, _fire)
        timer.daemon = True
        _CALENDAR_ENSURE_TIMER = timer
        timer.start()
        return True


def _calendar_ensure_budget_exhausted(deadline, network_used, max_network_tasks):
    """单次元数据补全是否已超出时间/请求预算（超出则本轮停止，剩余任务下次继续）。"""
    if deadline and time.time() > deadline:
        logging.info("日历元数据补全达到时间预算，剩余任务下次继续")
        return True
    if max_network_tasks is not None and network_used >= max_network_tasks:
        logging.info("日历元数据补全达到单次请求预算，剩余任务下次继续")
        return True
    return False


def ensure_calendar_info_for_tasks(force: bool = False, budget_seconds=None, max_network_tasks=None) -> bool:
    """为所有任务确保存在 calendar_info.extracted 与 calendar_info.match 信息。
    - extracted: 从任务保存路径/名称提取的剧名、年份、类型（只在缺失时提取）
    - match: 使用 TMDB 进行匹配（只在缺失时匹配）

    force: 忽略「已匹配 / 冷却期」限制做全量刷新（bootstrap、手动刷新元数据用）
    budget_seconds: 单次运行的时间预算（None = 不限制），到点即停、剩余任务下次继续
    max_network_tasks: 单次运行最多处理多少个需要联网（TMDB）的任务
    """
    tasks = config_data.get('tasklist', [])
    if not tasks:
        return

    extractor = TaskExtractor()
    tmdb_api_key = config_data.get('tmdb_api_key', '')
    poster_language = get_poster_language_setting()
    tmdb_service = TMDBService(tmdb_api_key, poster_language) if tmdb_api_key else None

    changed = False
    movie_db = None
    # 简单去重缓存，避免同一名称/年份重复请求 TMDB
    search_cache = {}
    details_cache = {}
    # 单次运行的预算：到点或超出请求数就停，剩余任务留给下一次（避免一次后台补全跑几分钟）
    deadline = (time.time() + budget_seconds) if budget_seconds else None
    network_used = 0
    for task in tasks:
        # 跳过标记为无需参与日历匹配的任务
        if task.get('skip_calendar') is True:
            continue
        task_name = task.get('taskname') or task.get('task_name') or ''
        save_path = task.get('savepath', '')

        cal = task.get('calendar_info') or {}
        extracted = cal.get('extracted') or {}

        # 电影有独立的 TMDB API 与完成度口径，不能进入后面的 TV 匹配分支。
        # 同时在这里迁移历史上被错误降级为 other、但保存路径明确是电影目录的任务。
        if is_movie_task(task):
            info = extractor.extract_show_info_from_path(save_path)
            movie_name = extracted.get('show_name') or info.get('show_name') or task_name
            movie_year = extracted.get('year') or info.get('year') or ''
            if task.get('content_type') != 'movie':
                task['content_type'] = 'movie'
                changed = True
            if (
                extracted.get('content_type') != 'movie'
                or extracted.get('show_name') != movie_name
                or extracted.get('year') != movie_year
            ):
                extracted.update({
                    'show_name': movie_name,
                    'year': movie_year,
                    'content_type': 'movie',
                })
                cal['extracted'] = extracted
                changed = True
            task['calendar_info'] = cal

            if tmdb_service and movie_name:
                # 已匹配的电影不再每次保存都重跑 TMDB（一次保存 54 部电影 ≈ 60 秒）；
                # 只有缺匹配或显式 force 时才请求，并遵守冷却期与单次预算。
                movie_match = (cal.get('match') or {}).get('tmdb_id')
                if force or not movie_match:
                    if _match_retry_blocked(task, force):
                        continue
                    if _calendar_ensure_budget_exhausted(deadline, network_used, max_network_tasks):
                        break
                    network_used += 1
                    if movie_db is None:
                        movie_db = CalendarDB()
                    try:
                        ok = process_movie_task_async(task, tmdb_service, movie_db)
                    except Exception as e:
                        ok = False
                        logging.warning(f"电影元数据补全失败: task={task_name}, err={e}")
                    matched_now = bool(((task.get('calendar_info') or {}).get('match') or {}).get('tmdb_id'))
                    _mark_match_retry(task, failed=not matched_now)
                    if ok:
                        changed = True
            continue

        # 提取 extracted（仅在缺失时）
        need_extract = not extracted or not extracted.get('show_name')
        if need_extract:
            info = extractor.extract_show_info_from_path(save_path)
            # 优先使用任务已有的 content_type（从创建位置判定），如果没有则使用从保存路径判定的类型
            existing_content_type = task.get('content_type') or extracted.get('content_type') or info.get('type', 'other')
            # 剧名兜底：保存路径可能只有季目录（如 末日地堡/Season 03），
            # extract_show_info_from_path 已跳过季目录段；若仍提取为空，
            # 回退到任务名（任务名通常就是明确的剧名）。
            path_show_name = info.get('show_name', '') or ''
            task_show_name = extractor.extract_show_name_from_taskname(task_name) or ''
            extracted = {
                'show_name': path_show_name or task_show_name or task_name,
                'year': info.get('year', ''),
                'content_type': existing_content_type,
            }
            cal['extracted'] = extracted
            changed = True

        # 匹配 TMDB（仅在缺失时）；命中冷却期或超出单次预算则跳过，剩余任务下次继续
        match = cal.get('match') or {}
        if (tmdb_service and not match.get('tmdb_id') and extracted.get('show_name')
                and not _match_retry_blocked(task, force)):
            if _calendar_ensure_budget_exhausted(deadline, network_used, max_network_tasks):
                break
            network_used += 1
            try:
                key = (extracted.get('show_name') or '', extracted.get('year') or '')
                if key in search_cache:
                    search = search_cache[key]
                else:
                    search = tmdb_service.search_tv_show(extracted.get('show_name'), extracted.get('year') or None)
                    search_cache[key] = search
                if search and search.get('id'):
                    tmdb_id = search['id']
                    if tmdb_id in details_cache:
                        details = details_cache[tmdb_id]
                    else:
                        details = tmdb_service.get_tv_show_details(tmdb_id) or {}
                        details_cache[tmdb_id] = details
                    seasons = details.get('seasons', [])
                    logging.debug(f"TMDB季数数据: {seasons}")
                    latest_season_number = chosen_season_number(task, seasons)
                    logging.debug(f"任务匹配季数: {latest_season_number}")

                    # 使用新的方法获取中文标题，支持从别名中获取中国地区的别名
                    chinese_title = tmdb_service.get_chinese_title_with_fallback(tmdb_id, extracted.get('show_name', ''))
                    
                    cal['match'] = {
                        'matched_show_name': chinese_title,
                        'matched_year': (details.get('first_air_date') or '')[:4],
                        'tmdb_id': tmdb_id,
                        'latest_season_number': latest_season_number,
                        'latest_season_fetch_url': f"/tv/{tmdb_id}/season/{latest_season_number}",
                    }
                    changed = True
                    _mark_match_retry(task, failed=False)
                else:
                    # 未匹配到任何 TMDB 节目时，将类型矫正为 other
                    # 但如果用户手动设置了类型（user_manual_content_type），则保留用户设置，不进行自动矫正。
                    # 另需区分「TMDB 明确没有这个条目」和「这次请求失败」：后者只是暂时没查到，
                    # 一旦据此把类型改成 other，后续转存分类会退化成 movie+tv 双搜索并更容易认不出来。
                    user_manual_content_type = cal.get('user_manual_content_type', False)
                    if not user_manual_content_type and not _tmdb_request_failed(tmdb_service):
                        extracted['content_type'] = 'other'
                        cal['extracted'] = extracted
                        task['content_type'] = 'other'
                        changed = True
                    _mark_match_retry(task, failed=True)
            except Exception as e:
                _mark_match_retry(task, failed=True)
                logging.warning(f"TMDB 匹配失败: task={task_name}, err={e}")

        if cal and task.get('calendar_info') != cal:
            task['calendar_info'] = cal

    if reconcile_task_seasons(tasks, tmdb_service):
        changed = True

    if changed:
        config_data['tasklist'] = tasks
        try:
            Config.write_json(CONFIG_PATH, config_data)
        except Exception as e:
            logging.warning(f"保存日历任务信息失败: {e}")
        clear_calendar_tasks_cache()
    return changed


# 刷新Plex媒体库
@app.route("/refresh_plex_library", methods=["POST"])
def refresh_plex_library():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    
    task_index = request.json.get("task_index")
    if task_index is None:
        return jsonify({"success": False, "message": "缺少任务索引"})
        
    # 获取任务信息
    task = config_data["tasklist"][task_index]
    if not task.get("savepath"):
        return jsonify({"success": False, "message": "任务没有保存路径"})
        
    # 导入Plex插件
    from plugins.plex import Plex
    
    # 初始化Plex插件
    plex = Plex(**config_data["plugins"]["plex"])
    if not plex.is_active:
        return jsonify({"success": False, "message": "Plex 插件未正确配置"})
        
    # 执行刷新
    plex.run(task)
    
    return jsonify({"success": True, "message": "成功刷新 Plex 媒体库"})


# 刷新AList目录
@app.route("/refresh_alist_directory", methods=["POST"])
def refresh_alist_directory():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    
    task_index = request.json.get("task_index")
    if task_index is None:
        return jsonify({"success": False, "message": "缺少任务索引"})
        
    # 获取任务信息
    task = config_data["tasklist"][task_index]
    if not task.get("savepath"):
        return jsonify({"success": False, "message": "任务没有保存路径"})
        
    # 导入AList插件
    from plugins.alist import Alist
    
    # 初始化AList插件
    alist = Alist(**config_data["plugins"]["alist"])
    if not alist.is_active:
        return jsonify({"success": False, "message": "AList 插件未正确配置"})
        
    # 执行刷新
    alist.run(task)
    
    return jsonify({"success": True, "message": "成功刷新 AList 目录"})


# 文件整理页面刷新Plex媒体库
@app.route("/refresh_filemanager_plex_library", methods=["POST"])
def refresh_filemanager_plex_library():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})

    folder_path = request.json.get("folder_path")
    account_index = request.json.get("account_index", 0)

    if not folder_path:
        return jsonify({"success": False, "message": "缺少文件夹路径"})

    # 检查Plex插件配置
    if not config_data.get("plugins", {}).get("plex", {}).get("url"):
        return jsonify({"success": False, "message": "Plex 插件未配置"})

    # 导入Plex插件
    from plugins.plex import Plex

    # 初始化Plex插件
    plex = Plex(**config_data["plugins"]["plex"])
    if not plex.is_active:
        return jsonify({"success": False, "message": "Plex 插件未正确配置"})

    # 获取夸克账号信息
    try:
        account = Quark(config_data["cookie"][account_index], account_index)
        # 将配置中的云解压超时时间注入账号实例，供云解压/自动解压使用
        try:
            account.cloud_unarchive_timeout_seconds = get_cloud_unarchive_timeout_seconds()
        except Exception:
            pass

        # 将文件夹路径转换为实际的保存路径
        # folder_path是相对于夸克网盘根目录的路径
        # quark_root_path是夸克网盘在本地文件系统中的挂载点
        # 根据账号索引获取对应的夸克根路径
        quark_root_path = plex.get_quark_root_path(account_index)
        if not quark_root_path:
            return jsonify({"success": False, "message": f"Plex 插件未配置账号 {account_index} 的夸克根路径"})

        if folder_path == "" or folder_path == "/":
            # 空字符串或根目录表示夸克网盘根目录
            full_path = quark_root_path
        else:
            # 确保路径格式正确
            if not folder_path.startswith("/"):
                folder_path = "/" + folder_path

            # 拼接完整路径：夸克根路径 + 相对路径
            import os
            full_path = os.path.normpath(os.path.join(quark_root_path, folder_path.lstrip("/"))).replace("\\", "/")

        # 确保库信息已加载
        if plex._libraries is None:
            plex._libraries = plex._get_libraries()

        # 执行刷新
        success = plex.refresh(full_path)

        if success:
            return jsonify({"success": True, "message": "成功刷新 Plex 媒体库"})
        else:
            return jsonify({"success": False, "message": "刷新 Plex 媒体库失败，请检查路径配置"})

    except Exception as e:
        return jsonify({"success": False, "message": f"刷新 Plex 媒体库失败: {str(e)}"})


# 文件整理页面刷新AList目录
@app.route("/refresh_filemanager_alist_directory", methods=["POST"])
def refresh_filemanager_alist_directory():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})

    folder_path = request.json.get("folder_path")
    account_index = request.json.get("account_index", 0)

    if not folder_path:
        return jsonify({"success": False, "message": "缺少文件夹路径"})

    # 检查AList插件配置
    if not config_data.get("plugins", {}).get("alist", {}).get("url"):
        return jsonify({"success": False, "message": "AList 插件未配置"})

    # 导入AList插件
    from plugins.alist import Alist

    # 初始化AList插件
    alist = Alist(**config_data["plugins"]["alist"])
    if not alist.is_active:
        return jsonify({"success": False, "message": "AList 插件未正确配置"})

    try:
        # 将文件夹路径转换为实际的保存路径
        # folder_path是相对于夸克网盘根目录的路径，如 "/" 或 "/测试/文件夹"
        # 根据账号索引获取对应的存储配置
        storage_mount_path, quark_root_dir = alist.get_storage_config(account_index)

        if not storage_mount_path or not quark_root_dir:
            return jsonify({"success": False, "message": f"AList 插件未配置账号 {account_index} 的存储信息"})

        if folder_path == "/":
            # 根目录，直接使用夸克根路径
            full_path = quark_root_dir
        else:
            # 子目录，拼接路径
            import os
            # 移除folder_path开头的/，然后拼接
            relative_path = folder_path.lstrip("/")
            if quark_root_dir == "/":
                full_path = "/" + relative_path
            else:
                full_path = os.path.normpath(os.path.join(quark_root_dir, relative_path)).replace("\\", "/")

        # 检查路径是否在夸克根目录内
        if quark_root_dir == "/" or full_path.startswith(quark_root_dir):
            # 使用账号对应的存储配置映射到AList路径
            # 构建AList路径
            if quark_root_dir == "/":
                relative_path = full_path.lstrip("/")
            else:
                relative_path = full_path.replace(quark_root_dir, "", 1).lstrip("/")

            alist_path = os.path.normpath(
                os.path.join(storage_mount_path, relative_path)
            ).replace("\\", "/")

            # 执行刷新
            alist.refresh(alist_path)
            return jsonify({"success": True, "message": "成功刷新 AList 目录"})
        else:
            return jsonify({"success": False, "message": "路径不在AList配置的夸克根目录内"})

    except Exception as e:
        return jsonify({"success": False, "message": f"刷新 AList 目录失败: {str(e)}"})


@app.route("/task_suggestions")
def get_task_suggestions():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    query = request.args.get("q", "").lower()
    deep = request.args.get("d", "").lower()
    
    # 提取剧名，去除季数信息
    def extract_show_name(task_name):
        # 清理任务名称中的连续空格和特殊符号
        clean_name = task_name.replace('\u3000', ' ').replace('\t', ' ')
        clean_name = re.sub(r'\s+', ' ', clean_name).strip()
        
        # 匹配常见的季数格式
        # 例如：黑镜 - S07、人生若如初见 - S01、折腰.S01、音你而来-S02、快乐的大人 S02
        season_patterns = [
            r'^(.*?)[\s\.\-_]+S\d+$',  # 黑镜 - S07、折腰.S01、音你而来-S02
            r'^(.*?)[\s\.\-_]+Season\s*\d+$',  # 黑镜 - Season 1
            r'^(.*?)\s+S\d+$',  # 快乐的大人 S02
            r'^(.*?)[\s\.\-_]+S\d+E\d+$',  # 处理 S01E01 格式
            r'^(.*?)\s+第\s*\d+\s*季$',  # 处理 第N季 格式
            r'^(.*?)[\s\.\-_]+第\s*\d+\s*季$',  # 处理 - 第N季 格式
            r'^(.*?)\s+第[一二三四五六七八九十零]+季$',  # 处理 第一季、第二季 格式
            r'^(.*?)[\s\.\-_]+第[一二三四五六七八九十零]+季$',  # 处理 - 第一季、- 第二季 格式
        ]
        
        for pattern in season_patterns:
            match = re.match(pattern, clean_name, re.IGNORECASE)
            if match:
                show_name = match.group(1).strip()
                # 去除末尾可能残留的分隔符
                show_name = re.sub(r'[\s\.\-_]+$', '', show_name)
                return show_name
                
        # 如果没有匹配到季数格式，返回原名称
        return clean_name
    
    # 处理搜索关键词，提取剧名
    search_query = extract_show_name(query)
    
    try:
        sources_cfg = config_data.get("source", {}) or {}
        cs_data = sources_cfg.get("cloudsaver", {})
        ps_data = sources_cfg.get("pansou", {})

        merged = []
        providers = []

        # CloudSaver
        if (
            cs_data.get("server")
            and cs_data.get("username")
            and cs_data.get("password")
        ):
            cs = CloudSaver(cs_data.get("server"))
            cs.set_auth(
                cs_data.get("username", ""),
                cs_data.get("password", ""),
                cs_data.get("token", ""),
            )
            search = cs.auto_login_search(search_query)
            if search.get("success"):
                if search.get("new_token"):
                    cs_data["token"] = search.get("new_token")
                    Config.write_json(CONFIG_PATH, config_data)
                search_results = cs.clean_search_results(search.get("data"))
                if isinstance(search_results, list):
                    # 为 CloudSaver 结果补齐来源字段
                    for it in search_results:
                        try:
                            if not it.get("source"):
                                it["source"] = "CloudSaver"
                        except Exception:
                            pass
                    merged.extend(search_results)
                    providers.append("CloudSaver")

        # PanSou
        if ps_data and ps_data.get("server") and PanSou is not None:
            try:
                ps = PanSou(ps_data.get("server"))
                result = ps.search(search_query)
                if result.get("success") and isinstance(result.get("data"), list):
                    # 为 PanSou 结果补齐来源字段
                    for it in result.get("data"):
                        try:
                            if not it.get("source"):
                                it["source"] = "PanSou"
                        except Exception:
                            pass
                    merged.extend(result.get("data"))
                    providers.append("PanSou")
            except Exception as e:
                logging.warning(f"PanSou 搜索失败: {str(e)}")

        # 去重并统一时间字段为 publish_date
        # 规则：
        # 1) 首轮仅按 shareurl 归并：同一链接保留发布时间最新的一条（展示以该条为准）
        # 2) 兜底（极少）：无链接时按完整指纹（shareurl|title|date|source）归并
        # 3) 二次归并：对所有候选结果再按 标题+发布时间 做一次归并（无论 shareurl 是否相同），取最新
        # 注意：当发生归并冲突时，始终保留发布时间最新的记录
        dedup_map = {}          # 按 shareurl 归并，值为 {item, _sources:set}
        fingerprint_map = {}    # 兜底：完整指纹归并（仅当缺失链接时），同上
        # 规范化工具
        def normalize_shareurl(url: str) -> str:
            try:
                if not url:
                    return ""
                u = url.strip()
                # 仅取夸克分享ID: pan.quark.cn/s/<id>[?...]
                # 同时支持直接传入ID的情况
                match = re.search(r"/s/([^\?/#\s]+)", u)
                if match:
                    return match.group(1)
                # 如果没有域名路径，尝试去掉查询参数
                return u.split('?')[0]
            except Exception:
                return url or ""
        def normalize_title(title: str) -> str:
            try:
                if not title:
                    return ""
                import unicodedata
                t = unicodedata.normalize('NFKC', title)
                t = t.replace('\u3000', ' ').replace('\t', ' ')
                t = re.sub(r"\s+", " ", t).strip()
                return t
            except Exception:
                return title or ""
        def normalize_date(date_str: str) -> str:
            try:
                if not date_str:
                    return ""
                import unicodedata
                ds = unicodedata.normalize('NFKC', date_str).strip()
                return ds
            except Exception:
                return (date_str or "").strip()
        # 解析时间供比较
        def to_ts(datetime_str):
            if not datetime_str:
                return 0
            try:
                s = str(datetime_str).strip()
                from datetime import datetime
                try:
                    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").timestamp()
                except Exception:
                    pass
                try:
                    return datetime.strptime(s, "%Y-%m-%d").timestamp()
                except Exception:
                    pass
                try:
                    s2 = s.replace('Z', '+00:00')
                    return datetime.fromisoformat(s2).timestamp()
                except Exception:
                    return 0
            except Exception:
                return 0

        for item in merged:
            if not isinstance(item, dict):
                continue
            # 统一时间字段：优先使用已存在的 publish_date，否则使用 datetime，并写回 publish_date
            try:
                if not item.get("publish_date") and item.get("datetime"):
                    item["publish_date"] = item.get("datetime")
            except Exception:
                pass

            shareurl = normalize_shareurl(item.get("shareurl") or "")
            title = normalize_title(item.get("taskname") or "")
            pubdate = normalize_date(item.get("publish_date") or "")
            source = (item.get("source") or "").strip()

            timestamp = to_ts(pubdate)

            # 条件1：按 shareurl 归并，取最新
            if shareurl:
                existed = dedup_map.get(shareurl)
                if not existed or to_ts(existed["item"].get("publish_date")) < timestamp:
                    dedup_map[shareurl] = {"item": item, "_sources": set([src for src in [source] if src])}
                else:
                    # 更新时间较旧但来源需要合并
                    try:
                        if source:
                            existed["_sources"].add(source)
                    except Exception:
                        pass
            else:
                # 条件2（兜底）：完整指纹归并（极少发生），依然取最新
                fingerprint = f"{shareurl}|{title}|{pubdate}|{source}"
                existed = fingerprint_map.get(fingerprint)
                if not existed or to_ts(existed["item"].get("publish_date")) < timestamp:
                    fingerprint_map[fingerprint] = {"item": item, "_sources": set([src for src in [source] if src])}
                else:
                    try:
                        if source:
                            existed["_sources"].add(source)
                    except Exception:
                        pass

        # 第一轮：汇总归并后的候选结果
        candidates = list(dedup_map.values()) + list(fingerprint_map.values())

        # 第二轮：无论 shareurl 是否相同，再按 标题+发布时间 归并一次（使用时间戳作为键，兼容不同时间格式），保留最新
        final_map = {}
        for pack in candidates:
            try:
                item = pack.get("item") if isinstance(pack, dict) else pack
                src_set = pack.get("_sources") if isinstance(pack, dict) else set([ (item.get("source") or "").strip() ])
                t = normalize_title(item.get("taskname") or "")
                d = normalize_date(item.get("publish_date") or "")
                s = normalize_shareurl(item.get("shareurl") or "")
                src = (item.get("source") or "").strip()
                # 优先采用 标题+时间 作为归并键
                ts_val = to_ts(d)
                if t and ts_val:
                    key = f"TD::{t}||{int(ts_val)}"
                elif s:
                    key = f"URL::{s}"
                else:
                    key = f"FP::{s}|{t}|{d}|{src}"
                existed = final_map.get(key)
                current_ts = to_ts(item.get("publish_date"))
                if not existed:
                    # 初次放入时带上来源集合
                    item_copy = dict(item)
                    item_copy["_sources"] = set([*list(src_set)])
                    final_map[key] = item_copy
                else:
                    existed_ts = to_ts(existed.get("publish_date"))
                    if current_ts > existed_ts:
                        item_copy = dict(item)
                        # 继承旧来源并合并新来源
                        merged_sources = set(list(existed.get("_sources") or set()))
                        for ssrc in list(src_set):
                            if ssrc:
                                merged_sources.add(ssrc)
                        item_copy["_sources"] = merged_sources
                        final_map[key] = item_copy
                    elif current_ts == existed_ts:
                        # 时间完全相同，使用确定性优先级打破平手
                        source_priority = {"CloudSaver": 2, "PanSou": 1}
                        existed_pri = source_priority.get((existed.get("source") or "").strip(), 0)
                        current_pri = source_priority.get(src, 0)
                        # 无论谁胜出，都要合并来源集合
                        if current_pri > existed_pri:
                            item_copy = dict(item)
                            merged_sources = set(list(existed.get("_sources") or set()))
                            for ssrc in list(src_set):
                                if ssrc:
                                    merged_sources.add(ssrc)
                            item_copy["_sources"] = merged_sources
                            final_map[key] = item_copy
                        elif current_pri == existed_pri:
                            # 进一步比较信息丰富度（content 长度）
                            if len(str(item.get("content") or "")) > len(str(existed.get("content") or "")):
                                item_copy = dict(item)
                                # 合并来源
                                merged_sources = set(list(existed.get("_sources") or set()))
                                for ssrc in list(src_set):
                                    if ssrc:
                                        merged_sources.add(ssrc)
                                item_copy["_sources"] = merged_sources
                                final_map[key] = item_copy
                            else:
                                # 即便不替换主体，也合并来源
                                try:
                                    merged_sources = set(list(existed.get("_sources") or set()))
                                    for ssrc in list(src_set):
                                        if ssrc:
                                            merged_sources.add(ssrc)
                                    existed["_sources"] = merged_sources
                                except Exception:
                                    pass
            except Exception:
                # 出现异常则跳过该项
                continue

        # 输出前：将来源集合压缩为展示字符串
        dedup = []
        for v in final_map.values():
            try:
                srcs = sorted([s for s in list(v.get("_sources") or []) if s])
                v.pop("_sources", None)
                if srcs:
                    v["source"] = " · ".join(srcs)
                dedup.append(v)
            except Exception:
                dedup.append(v)

        # 仅在排序时对多种格式进行解析（优先解析 YYYY-MM-DD HH:mm:ss，其次 ISO）
        if dedup:
            def parse_datetime_for_sort(item):
                """解析时间字段，返回可比较的时间戳（统一以 publish_date 为准）"""
                datetime_str = item.get("publish_date")
                if not datetime_str:
                    return 0  # 没有时间的排在最后
                from datetime import datetime
                s = str(datetime_str).strip()
                # 优先解析标准显示格式
                try:
                    dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
                    return dt.timestamp()
                except Exception:
                    pass
                # 补充解析仅日期格式
                try:
                    dt = datetime.strptime(s, "%Y-%m-%d")
                    return dt.timestamp()
                except Exception:
                    pass
                # 其次尝试 ISO（支持 Z/偏移）
                try:
                    s2 = s.replace('Z', '+00:00')
                    dt = datetime.fromisoformat(s2)
                    return dt.timestamp()
                except Exception:
                    return 0  # 解析失败排在最后
            
            # 按时间倒序排序（最新的在前）
            dedup.sort(key=parse_datetime_for_sort, reverse=True)
            
            return jsonify({
                "success": True,
                "source": ", ".join(providers) if providers else "聚合",
                "data": dedup
            })

        # 若无本地可用来源，回退到公开网络
        base_url = base64.b64decode("aHR0cHM6Ly9zLjkxNzc4OC54eXo=").decode()
        url = f"{base_url}/task_suggestions?q={search_query}&d={deep}"
        response = requests.get(url)
        return jsonify({
            "success": True,
            "source": "网络公开",
            "data": response.json()
        })

    except Exception as e:
        return jsonify({"success": True, "message": f"error: {str(e)}"})


def _resolve_qoark_redirect(url: str) -> str:
    """
    解析 pan.qoark.cn 链接的重定向地址
    如果链接是 pan.qoark.cn，则获取重定向后的真实地址
    如果不是，则直接返回原链接
    """
    if not isinstance(url, str) or "pan.qoark.cn" not in url:
        return url
    
    try:
        # 创建新的 session 用于重定向解析
        redirect_session = requests.Session()
        redirect_session.max_redirects = 10
        # 只获取头信息，不获取完整内容（HEAD 请求更快）
        resp = redirect_session.head(url, allow_redirects=True, timeout=10)
        
        # 如果成功重定向到 pan.quark.cn，返回重定向后的地址
        if resp.status_code == 200 and "pan.quark.cn" in resp.url:
            return resp.url
        # 如果 HEAD 请求失败，尝试 GET 请求（某些服务器可能不支持 HEAD）
        elif resp.status_code != 200:
            resp = redirect_session.get(url, allow_redirects=True, timeout=10)
            if resp.status_code == 200 and "pan.quark.cn" in resp.url:
                return resp.url
        
        # 如果重定向失败或没有重定向到 pan.quark.cn，返回原链接
        return url
    except Exception as e:
        # 如果解析失败，返回原链接（避免影响其他功能）
        logging.warning(f"解析 pan.qoark.cn 重定向失败: {str(e)}")
        return url


_share_author_metadata_migration_lock = Lock()
_share_author_metadata_migration_running = False


def _extract_share_resource_id_from_url(shareurl):
    """从分享链接提取资源 ID（pwd_id）"""
    if not shareurl:
        return ""
    match = re.search(r"pan\.(quark|qoark)\.cn/s/([a-zA-Z0-9]+)", shareurl, re.IGNORECASE)
    return match.group(2) if match else ""


def _tasklist_needs_share_author_migration(config_or_data):
    """是否仍有任务缺少分享者信息"""
    for task in (config_or_data or {}).get("tasklist") or []:
        if (task.get("shareurl") or "").strip() and not (task.get("share_author_name") or "").strip():
            return True
    return False


_SHARE_SUBSCRIBED_SINCE_FMT = "%Y-%m-%d %H:%M:%S"
_SHARE_SUBSCRIBED_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SHARE_SUBSCRIBED_FULL_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


def _format_share_subscribed_since(dt=None):
    """格式化为 YYYY-MM-DD HH:MM:SS"""
    if dt is None:
        dt = datetime.now()
    return dt.strftime(_SHARE_SUBSCRIBED_SINCE_FMT)


def _normalize_share_subscribed_since(value):
    """规范为 YYYY-MM-DD HH:MM:SS；仅日期则补 00:00:00"""
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    if _SHARE_SUBSCRIBED_FULL_RE.match(s):
        return s
    if _SHARE_SUBSCRIBED_DATE_ONLY_RE.match(s):
        return f"{s} 00:00:00"
    return s


def migrate_task_share_metadata_fields(config_or_data, fetch_author=False):
    """
    为旧版任务补全分享订阅元数据：
    share_resource_id、shareurl_subscribed_since（缺省补当前时刻；仅日期则补 00:00:00）、share_author_name（可选拉取）
    返回是否有字段被修改
    """
    tasks = (config_or_data or {}).get("tasklist") or []
    if not tasks:
        return False

    now_ts = _format_share_subscribed_since()
    changed = False
    account = Quark("", 0) if fetch_author else None

    for task in tasks:
        shareurl = (task.get("shareurl") or "").strip()
        if not shareurl:
            continue

        resource_id = _extract_share_resource_id_from_url(shareurl)
        if not resource_id:
            continue

        if not task.get("share_resource_id"):
            task["share_resource_id"] = resource_id
            changed = True
        existing_since = task.get("shareurl_subscribed_since")
        if not existing_since:
            task["shareurl_subscribed_since"] = now_ts
            changed = True
        else:
            normalized_since = _normalize_share_subscribed_since(existing_since)
            if normalized_since and normalized_since != existing_since:
                task["shareurl_subscribed_since"] = normalized_since
                changed = True

        if not fetch_author or not account:
            continue
        if task.get("share_author_name"):
            continue

        try:
            resolved_url = shareurl
            if "pan.qoark.cn" in resolved_url:
                resolved_url = _resolve_qoark_redirect(resolved_url)
            pwd_id, passcode, _, _ = account.extract_url(resolved_url)
            if not pwd_id:
                continue
            is_sharing, _result, author = account.get_stoken(pwd_id, passcode)
            if not is_sharing or not author:
                continue
            author_name = _extract_share_author_name(author)
            if author_name:
                task["share_author_name"] = author_name
                changed = True
            time.sleep(0.25)
        except Exception as e:
            task_name = task.get("taskname") or task.get("task_name") or ""
            logging.warning(f"补全任务「{task_name}」分享者信息失败: {e}")

    return changed


def start_share_author_metadata_migration_background():
    """后台为缺少分享者的任务拉取昵称并写回配置（不阻塞启动）"""
    global _share_author_metadata_migration_running, config_data

    with _share_author_metadata_migration_lock:
        if _share_author_metadata_migration_running:
            return
        _share_author_metadata_migration_running = True

    def _run():
        global _share_author_metadata_migration_running, config_data
        try:
            cfg = Config.read_json(CONFIG_PATH)
            if not _tasklist_needs_share_author_migration(cfg):
                return
            if migrate_task_share_metadata_fields(cfg, fetch_author=True):
                Config.write_json(CONFIG_PATH, cfg)
                config_data = cfg
                logging.info(">>> 已为旧任务补全分享者信息并写入配置")
        except Exception as e:
            logging.warning(f"后台补全任务分享者信息失败: {e}")
        finally:
            with _share_author_metadata_migration_lock:
                _share_author_metadata_migration_running = False

    Thread(target=_run, daemon=True).start()


def ensure_task_share_metadata_migrated(config_or_data=None):
    """
    升级迁移：同步补全资源 ID / 订阅日并落盘；分享者信息后台补全。
    config_or_data 为空时从配置文件读取。
    """
    global config_data

    cfg = config_or_data
    if cfg is None:
        cfg = Config.read_json(CONFIG_PATH)

    changed = migrate_task_share_metadata_fields(cfg, fetch_author=False)
    if changed:
        Config.write_json(CONFIG_PATH, cfg)
        if config_or_data is not None:
            config_data = cfg
        logging.info(">>> 已为旧任务补全分享订阅基线（资源ID/订阅起始日）")

    if _tasklist_needs_share_author_migration(cfg):
        start_share_author_metadata_migration_background()

    return cfg


def _extract_share_author_name(author):
    """从分享 token 接口返回的 author 对象中提取分享者昵称"""
    if not isinstance(author, dict):
        return ""
    return (author.get("nick_name") or author.get("nickname") or author.get("user_name") or "").strip()


# 获取分享者昵称（轻量接口，仅调用 token API）
@app.route("/get_share_author", methods=["GET"])
def get_share_author():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})

    shareurl = request.args.get("shareurl", "")
    if shareurl and "pan.qoark.cn" in shareurl:
        shareurl = _resolve_qoark_redirect(shareurl)

    account = Quark("", 0)
    pwd_id, passcode, _, _ = account.extract_url(shareurl)
    if not pwd_id:
        return jsonify({"success": True, "data": {"author_name": ""}})

    is_sharing, result, author = account.get_stoken(pwd_id, passcode)
    if not is_sharing:
        return jsonify({"success": False, "data": {"error": result}})

    return jsonify({
        "success": True,
        "data": {"author_name": _extract_share_author_name(author)},
    })


# 获取分享详情接口
@app.route("/get_share_detail", methods=["GET", "POST"])
def get_share_detail():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    
    # 支持GET和POST请求
    if request.method == "GET":
        shareurl = request.args.get("shareurl", "")
        stoken = request.args.get("stoken", "")
    else:
        shareurl = request.json.get("shareurl", "")
        stoken = request.json.get("stoken", "")
    
    # 解析 pan.qoark.cn 链接的重定向地址
    if shareurl and "pan.qoark.cn" in shareurl:
        shareurl = _resolve_qoark_redirect(shareurl)
        
    account = Quark("", 0)
    # 设置account的必要属性
    account.episode_patterns = request.json.get("regex", {}).get("episode_patterns", []) if request.method == "POST" else []
    
    pwd_id, passcode, pdir_fid, paths = account.extract_url(shareurl)
    share_author = None
    if not stoken:
        is_sharing, stoken, share_author = account.get_stoken(pwd_id, passcode)
        if not is_sharing:
            return jsonify({"success": False, "data": {"error": stoken}})
    share_detail = account.get_detail(pwd_id, stoken, pdir_fid, _fetch_share=1)
    # 统一错误返回，避免前端崩溃
    if isinstance(share_detail, dict) and share_detail.get("error"):
        return jsonify({"success": False, "data": {"error": share_detail.get("error")}})

    share_detail["paths"] = paths
    share_detail["stoken"] = stoken
    if share_author:
        share_detail["author"] = share_author
        share_detail["author_name"] = _extract_share_author_name(share_author)

    # 处理文件夹的include_items字段，确保空文件夹显示为0项而不是undefined
    if "list" in share_detail and isinstance(share_detail["list"], list):
        for file_item in share_detail["list"]:
            if file_item.get("dir", False):
                # 如果是文件夹，确保include_items字段存在且为数字
                if "include_items" not in file_item or file_item["include_items"] is None:
                    file_item["include_items"] = 0
                elif not isinstance(file_item["include_items"], (int, float)):
                    # 如果include_items不是数字类型，尝试转换为整数，失败则设为0
                    try:
                        file_item["include_items"] = int(file_item["include_items"])
                    except (ValueError, TypeError):
                        file_item["include_items"] = 0

    # 从 API 返回的 share 对象提取汇总信息（与分享页「共 N 个文件 / 大小」一致，无需递归统计）
    share_summary = Quark.parse_share_summary(share_detail)
    if share_summary:
        share_detail.update(share_summary)

    # 如果是GET请求或者不需要预览正则，直接返回分享详情
    if request.method == "GET" or not request.json.get("regex"):
        return jsonify({"success": True, "data": share_detail})
        
    # 正则命名预览
    def preview_regex(share_detail):
        regex = request.json.get("regex")

        # 「正则规则」下：文件夹里（含子文件夹）没有任何命中文件时同样不转存，
        # 与真实转存保持一致（预览列显示 ×）。需要按 fid 读取分享目录内容判断。
        folder_match_cache = {}

        def list_share_folder_children(folder_fid):
            if not folder_fid:
                return None
            try:
                detail = account.get_detail(pwd_id, stoken, folder_fid)
            except Exception:
                return None
            if not isinstance(detail, dict) or detail.get("error"):
                return None
            children = detail.get("list")
            return children if isinstance(children, list) else None

        def mark_filtered_files(file_list, set_name_re_x=False):
            kept = apply_task_file_filters(
                file_list,
                {
                    "filterwords": regex.get("filterwords", ""),
                    # 任务级「正则规则」：只转存匹配项，预览里同样标 ×
                    "keep_regex": regex.get("keep_regex", ""),
                },
                config_data.get("task_settings") or {},
                # 没有命中文件的文件夹同样标 ×（读不到目录内容时保守保留）
                folder_lister=list_share_folder_children,
                folder_match_cache=folder_match_cache,
            )
            kept_ids = {id(item) for item in kept}
            for item in file_list:
                if id(item) not in kept_ids:
                    item["filtered"] = True
                    if set_name_re_x:
                        item["file_name_re"] = "×"

        # 检查是否为顺序命名模式
        if regex.get("use_sequence_naming") and regex.get("sequence_naming"):
            # 顺序命名模式预览
            sequence_pattern = regex.get("sequence_naming")
            use_digit_only_sequence_check = is_standalone_sequence_pattern(sequence_pattern)
            current_sequence = 1
            regex_pattern = build_sequence_regex_pattern(sequence_pattern)
            
            # 实现与实际重命名相同的排序算法
            def extract_sort_value(file):
                return sort_file_by_name(file)
            
            # 过滤出非目录文件，并且排除已经符合命名规则的文件
            files_to_process = []
            for f in share_detail["list"]:
                if f["dir"]:
                    continue  # 跳过目录
                
                # 检查文件是否已符合命名规则
                if use_digit_only_sequence_check:
                    # 对于单独的{}，检查文件名是否为纯数字
                    file_name_without_ext = os.path.splitext(f["file_name"])[0]
                    if file_name_without_ext.isdigit():
                        # 增加判断：如果是日期格式的纯数字，不视为已命名
                        if not is_date_format(file_name_without_ext):
                            continue  # 跳过已符合命名规则的文件
                elif re.match(regex_pattern, f["file_name"]):
                    continue  # 跳过已符合命名规则的文件
                
                # 添加到待处理文件列表
                files_to_process.append(f)
            
            # 根据提取的排序值进行排序
            sorted_files = sorted(files_to_process, key=extract_sort_value)

            # 应用过滤词过滤（全局 + 任务级）
            mark_filtered_files(sorted_files)
            
            # 为每个文件分配序号
            for file in sorted_files:
                if not file.get("filtered"):
                    file["file_name_re"] = build_sequence_naming_filename(
                        sequence_pattern, current_sequence, file["file_name"]
                    )
                    
                    # 应用字幕命名规则
                    file["file_name_re"] = apply_subtitle_naming_rule(file["file_name_re"], config_data["task_settings"])
                    current_sequence += 1
            
            return share_detail
        elif regex.get("use_episode_naming") and regex.get("episode_naming"):
            # 剧集命名模式预览
            episode_pattern = regex.get("episode_naming")
            episode_patterns = regex.get("episode_patterns", [])
            
            # 获取用户补充的剧集模式（默认模式由后端内部提供，这里只处理用户补充）
            episode_patterns = []
            raw_patterns = config_data.get("episode_patterns", [])
            for p in raw_patterns:
                if isinstance(p, dict) and p.get("regex"):
                    episode_patterns.append(p)
                elif isinstance(p, str):
                    episode_patterns.append({"regex": p})

            # 应用过滤词过滤（全局 + 任务级）
            mark_filtered_files(share_detail["list"], set_name_re_x=True)
            
            # 处理未被过滤的文件
            for file in share_detail["list"]:
                if not file["dir"] and not file.get("filtered"):  # 只处理未被过滤的非目录文件
                    # 从文件名中提取集号
                    episode_num = extract_episode_number(file["file_name"], episode_patterns=episode_patterns)

                    if episode_num is not None:
                        file["file_name_re"] = build_episode_naming_filename(
                            episode_pattern, episode_num, file["file_name"]
                        )
                        # 应用字幕命名规则
                        file["file_name_re"] = apply_subtitle_naming_rule(file["file_name_re"], config_data["task_settings"])
                        # 添加episode_number字段用于前端排序
                        file["episode_number"] = episode_num
                    else:
                        # 没有提取到集号，显示无法识别的提示
                        file["file_name_re"] = "× 无法识别剧集编号"
            
            return share_detail
        else:
            # 普通正则命名预览
            pattern, replace = account.magic_regex_func(
                regex.get("pattern", ""),
                regex.get("replace", ""),
                regex.get("taskname", ""),
                regex.get("magic_regex", {}),
            )

            # 应用过滤词过滤（全局 + 任务级）
            mark_filtered_files(share_detail["list"])
                
            # 应用正则命名
            for item in share_detail["list"]:
                # 只对未被过滤的文件应用正则命名
                if not item.get("filtered") and re.search(pattern, item["file_name"]):
                    file_name = item["file_name"]
                    item["file_name_re"] = (
                        re.sub(pattern, replace, file_name) if replace != "" else file_name
                    )
                    # 应用字幕命名规则
                    item["file_name_re"] = apply_subtitle_naming_rule(item["file_name_re"], config_data["task_settings"])
            return share_detail

    share_detail = preview_regex(share_detail)

    # 再次处理文件夹的include_items字段，确保预览后的数据也正确
    if "list" in share_detail and isinstance(share_detail["list"], list):
        for file_item in share_detail["list"]:
            if file_item.get("dir", False):
                # 如果是文件夹，确保include_items字段存在且为数字
                if "include_items" not in file_item or file_item["include_items"] is None:
                    file_item["include_items"] = 0
                elif not isinstance(file_item["include_items"], (int, float)):
                    # 如果include_items不是数字类型，尝试转换为整数，失败则设为0
                    try:
                        file_item["include_items"] = int(file_item["include_items"])
                    except (ValueError, TypeError):
                        file_item["include_items"] = 0

    return jsonify({"success": True, "data": share_detail})


@app.route("/get_savepath_detail")
def get_savepath_detail():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})

    # 获取账号索引参数
    account_index = int(request.args.get("account_index", 0))

    # 验证账号索引
    if account_index < 0 or account_index >= len(config_data["cookie"]):
        return jsonify({"success": False, "message": "账号索引无效"})

    path = request.args.get("path") or ""
    try:
        scoped = _validated_destination_request(request.args, child_path=path)
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)})
    account = Quark(config_data["cookie"][account_index], account_index)
    paths = []
    if path:
        if scoped:
            path = normalize_save_path(path)
        if path == "/":
            fid = 0
        else:
            dir_names = path.split("/")
            if dir_names[0] == "":
                dir_names.pop(0)
            path_fids = []
            current_path = ""
            for dir_name in dir_names:
                current_path += "/" + dir_name
                path_fids.append(current_path)
            by_path = {normalize_save_path(item.get("file_path")): item["fid"] for item in account.get_fids(path_fids)}
            fid = by_path.get(path_fids[-1])
            if not fid:
                return jsonify({"success": False, "data": {"error": "保存目录尚未创建"}})
            paths = [{"fid": by_path[item], "name": name}
                     for item, name in zip(path_fids, dir_names) if item in by_path]
    else:
        fid = request.args.get("fid", "0")
        # 仅传 fid 时也拉取完整路径，供面包屑显示
        if fid and str(fid) != "0":
            paths = account.get_paths(fid)

    # 获取文件列表
    files = account.ls_dir(fid)

    # 处理文件夹的include_items字段，确保空文件夹显示为0项而不是undefined
    if isinstance(files, list):
        for file_item in files:
            if file_item.get("dir", False):
                # 如果是文件夹，确保include_items字段存在且为数字
                if "include_items" not in file_item or file_item["include_items"] is None:
                    file_item["include_items"] = 0
                elif not isinstance(file_item["include_items"], (int, float)):
                    # 如果include_items不是数字类型，尝试转换为整数，失败则设为0
                    try:
                        file_item["include_items"] = int(file_item["include_items"])
                    except (ValueError, TypeError):
                        file_item["include_items"] = 0

    file_list = {
        "list": files,
        "paths": paths,
    }
    return jsonify({"success": True, "data": file_list})


@app.route("/delete_file", methods=["POST"])
@_transfer_file_operation
def delete_file():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})

    # 获取账号索引参数
    account_index = int(request.json.get("account_index", 0))

    # 验证账号索引
    if account_index < 0 or account_index >= len(config_data["cookie"]):
        return jsonify({"success": False, "message": "账号索引无效"})

    account = Quark(config_data["cookie"][account_index], account_index)
    if fid := request.json.get("fid"):
        response = account.delete([fid])
        
        # 处理delete_records参数
        if request.json.get("delete_records") and response.get("code") == 0:
            try:
                # 初始化数据库
                db = RecordDB()
                
                # 获取save_path参数
                save_path = request.json.get("save_path", "")
                
                # 如果没有提供save_path，则不删除任何记录
                if not save_path:
                    response["deleted_records"] = 0
                    # logging.info(f">>> 删除文件 {fid} 但未提供save_path，不删除任何记录")
                    return jsonify(response)
                
                # 查询与该文件ID和save_path相关的所有记录
                cursor = db.conn.cursor()
                
                # 使用file_id和save_path进行精确匹配
                cursor.execute("SELECT id FROM transfer_records WHERE file_id = ? AND save_path = ?", (fid, save_path))
                record_ids = [row[0] for row in cursor.fetchall()]
                
                # 如果没有找到匹配的file_id记录，尝试通过文件名查找
                if not record_ids:
                    # 获取文件名（如果有的话）
                    file_name = request.json.get("file_name", "")
                    if file_name:
                        # 使用文件名和save_path进行精确匹配
                        cursor.execute("""
                            SELECT id FROM transfer_records 
                            WHERE (original_name = ? OR renamed_to = ?) 
                            AND save_path = ?
                        """, (file_name, file_name, save_path))
                        
                        record_ids = [row[0] for row in cursor.fetchall()]
                
                # 删除找到的所有记录
                deleted_count = 0
                for record_id in record_ids:
                    deleted_count += db.delete_record(record_id)
                # 热更新：按保存路径推断任务名集合并触发进度重算
                try:
                    if deleted_count > 0:
                        cursor.execute("SELECT DISTINCT task_name FROM transfer_records WHERE save_path = ?", (save_path,))
                        task_names = [row[0] for row in (cursor.fetchall() or []) if row and row[0]]
                        for tn in task_names:
                            recompute_task_metrics_and_notify(tn)
                except Exception:
                    pass
                
                # 添加删除记录的信息到响应中
                response["deleted_records"] = deleted_count
                # logging.info(f">>> 删除文件 {fid} 同时删除了 {deleted_count} 条相关记录")
                # 若存在记录删除，通知前端刷新（影响：最近转存、进度、今日更新等）
                try:
                    if deleted_count > 0:
                        notify_calendar_changed('delete_records')
                except Exception:
                    pass
                
            except Exception as e:
                logging.error(f">>> 删除记录时出错: {str(e)}")
                # 不影响主流程，即使删除记录失败也返回文件删除成功
    else:
        response = {"success": False, "message": "缺失必要字段: fid"}
    return jsonify(response)


@app.route("/api/transfer_destination/recheck", methods=["POST"])
def transfer_destination_recheck():
    """清除可重试的旧结论，让任务下次运行时重新判定。

    - 旧结论属于可重试失败（见 RETRYABLE_DESTINATION_REASONS）才会清除，已锁定的分类不允许推翻；
    - 只删除固定目的地，不触碰转存记录与网盘文件；
    - 有等待核验的目录迁移时拒绝操作。
    """
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    params = request.get_json(silent=True)
    if not isinstance(params, dict):
        return jsonify({"success": False, "message": "请求格式无效"}), 400
    name = params.get("task_name")
    original = params.get("task_save_path")
    if not isinstance(name, str) or not name.strip() or not isinstance(original, str) or not original.strip():
        return jsonify({"success": False, "message": "缺少任务名称或原保存路径"}), 400
    name, original = name.strip(), normalize_save_path(original)
    db = RecordDB()
    try:
        task = next((item for item in (config_data.get("tasklist") or [])
                     if _task_path_key(item) == (name, original)), None)
        if task is None:
            return jsonify({"success": False, "message": "任务已变更，请重新打开任务"}), 400
        if db.get_task_transfer_move(name, original):
            return jsonify({"success": False, "message": "目录移动等待核验，请到「文件整理」确认后再重新判定"}), 400
        pinned = db.get_task_destination(name, original) or {}
        if pinned and pinned.get("reason") not in RETRYABLE_DESTINATION_REASONS:
            return jsonify({"success": False,
                            "message": "此任务的实际目录已按分类规则锁定，无需重新判定；如需改判请调整分类规则或保存路径"}), 400
        removed = db.delete_task_destination(name, original)
    finally:
        db.close()
    if removed:
        logging.info("已清除任务实际目录结论，等待重新判定：%s", name)
    return jsonify({"success": True, "data": {"cleared": bool(removed)}})


@app.route("/api/transfer_organize/tasks")
def transfer_organize_tasks():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    try:
        config = Config.read_json(CONFIG_PATH)
        db = RecordDB()
        try:
            data = list_transfer_organize_tasks(config, db)
        finally:
            db.close()
        return jsonify({"success": True, "data": data})
    except Exception:
        logging.exception("读取旧媒体整理任务失败")
        return jsonify({"success": False, "message": "无法读取整理任务"}), 500


def _transfer_organize_request(*, execute=False):
    params = request.get_json(silent=True)
    if not isinstance(params, dict):
        raise ValueError("请求格式无效")
    name = params.get("task_name")
    original = params.get("task_save_path")
    if not isinstance(name, str) or not name.strip() or not isinstance(original, str) or not original.strip():
        raise ValueError("缺少任务名称或原保存路径")
    config = Config.read_json(CONFIG_PATH)
    cookies = config.get("cookie")
    if not isinstance(cookies, list) or not cookies or not cookies[0]:
        raise ValueError("请先配置首个夸克转存账号")
    account = Quark(cookies[0], 0)
    api_key = str(config.get("tmdb_api_key") or "").strip()
    service = TMDBService(api_key=api_key) if api_key else None
    db = RecordDB()
    try:
        plan = preview_transfer_organize(config, db, account, service, (name.strip(), normalize_save_path(original)))
        if not execute:
            return plan
        if not plan["can_move"]:
            raise ValueError(plan["message"] or "当前不能移动此目录，请重新预览")
        if any(plan.get(field) != params.get(field) for field in ("source_path", "target_path", "source_fid")):
            raise ValueError("预览后源目录或分类结果已变化，请重新预览")
        return move_transfer_organize(db, account, plan)
    finally:
        db.close()


@app.route("/api/transfer_organize/preview", methods=["POST"])
def transfer_organize_preview():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    try:
        return jsonify({"success": True, "data": _transfer_organize_request()})
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception:
        logging.exception("预览旧媒体整理失败")
        return jsonify({"success": False, "message": "无法读取网盘目录或分类信息"}), 502


@app.route("/api/transfer_organize/move", methods=["POST"])
def transfer_organize_move():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    try:
        with transfer_operation_lock(CONFIG_PATH, exclusive=True):
            data = _transfer_organize_request(execute=True)
    except (TransferOperationBusy, ValueError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 409
    except Exception:
        logging.exception("整理旧媒体失败")
        return jsonify({"success": False, "message": "暂时无法确认网盘目录状态，请刷新列表后核验"}), 502
    if data["status"] == "moved":
        notify_calendar_changed("transfer_organize")
    return jsonify({"success": True, "data": data})


def _library_account_cookie(config, index):
    cookies = config.get("cookie")
    if type(index) is not int or not isinstance(cookies, list) or not 0 <= index < len(cookies):
        raise ValueError("请选择有效的夸克账号")
    cookie = cookies[index]
    if not isinstance(cookie, str) or not cookie.strip():
        raise ValueError("此夸克账号尚未配置")
    return cookie


def _library_preview_serializer(config, cookie):
    # Bind the preview to the configured credentials and the exact drive account.
    webui = config.get("webui") or {}
    private_key = json.dumps([webui.get("username"), webui.get("password"), cookie], ensure_ascii=False)
    return URLSafeTimedSerializer(private_key, salt="qasx-library-organize-v1",
                                  signer_kwargs={"digest_method": hashlib.sha256})


def _library_tmdb_service(config):
    api_key = str(config.get("tmdb_api_key") or "").strip()
    return TMDBService(api_key=api_key) if api_key else None


@app.route("/api/transfer_organize/library/preview", methods=["POST"])
def transfer_organize_library_preview():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    try:
        params = request.get_json(silent=True)
        if not isinstance(params, dict):
            raise ValueError("请求格式无效")
        config = Config.read_json(CONFIG_PATH)
        index = params.get("account_index")
        cookie = _library_account_cookie(config, index)
        source, fid, root = params.get("source_path"), params.get("source_fid"), params.get("target_root", "")
        if not isinstance(source, str) or not source.strip() or type(fid) not in (str, int) or not str(fid).strip():
            raise ValueError("请选择一个剧集或季目录")
        if not isinstance(root, str):
            raise ValueError("请填写有效的分类根目录")
        account = Quark(cookie, index)
        service = _library_tmdb_service(config)
        db = RecordDB()
        try:
            plan = preview_library_organize(config, db, account, service,
                                            account_index=index, source_path=source,
                                            source_fid=str(fid), target_root=root)
        finally:
            db.close()
        if plan["can_move"]:
            plan = {**plan, "token": f"{index}:{_library_preview_serializer(config, cookie).dumps(plan)}"}
        return jsonify({"success": True, "data": plan})
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception:
        logging.exception("预览已保存剧集分类失败")
        return jsonify({"success": False, "message": "无法读取网盘目录或 TMDB 信息"}), 502


def _transfer_organize_library_batch(*, preview):
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    try:
        params = request.get_json(silent=True)
        if not isinstance(params, dict):
            raise ValueError("请求格式无效")
        config = Config.read_json(CONFIG_PATH)
        index = params.get("account_index")
        cookie = _library_account_cookie(config, index)
        account = Quark(cookie, index)
        selection = {"account_index": index, "source_path": params.get("source_path"),
                     "source_fid": params.get("source_fid")}
        if not preview:
            data = list_library_batch_candidates(account, **selection)
            return jsonify({"success": True, "data": data})

        root = params.get("target_root", "")
        if not isinstance(root, str):
            raise ValueError("请填写有效的分类根目录")
        service = _library_tmdb_service(config)
        db = RecordDB()
        try:
            plans = preview_library_batch_organize(config, db, account, service, **selection,
                                                   target_root=root, items=params.get("items"))
        finally:
            db.close()
        serializer = _library_preview_serializer(config, cookie)
        for plan in plans:
            if plan["can_move"]:
                plan["token"] = f"{index}:{serializer.dumps(plan)}"
        return jsonify({"success": True, "data": {"items": plans}})
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception:
        logging.exception("批量预览已保存剧集分类失败" if preview else "读取批量分类候选目录失败")
        return jsonify({"success": False, "message": "无法读取网盘目录或 TMDB 信息"}), 502


@app.route("/api/transfer_organize/library/batch/candidates", methods=["POST"])
def transfer_organize_library_batch_candidates():
    return _transfer_organize_library_batch(preview=False)


@app.route("/api/transfer_organize/library/batch/preview", methods=["POST"])
def transfer_organize_library_batch_preview():
    return _transfer_organize_library_batch(preview=True)


def _library_confirmed_plan(config, *, check):
    params = request.get_json(silent=True)
    token = params.get("token") if isinstance(params, dict) else None
    if not isinstance(token, str) or len(token) > 16384:
        raise ValueError("请先预览所选目录")
    index_text, separator, payload = token.partition(":")
    if not separator or not re.fullmatch(r"[0-9]{1,9}", index_text) or not payload:
        raise ValueError("预览已失效，请重新预览")
    index = int(index_text)
    cookie = _library_account_cookie(config, index)
    try:
        plan = _library_preview_serializer(config, cookie).loads(payload, max_age=86400 if check else 1800)
    except SignatureExpired as exc:
        raise ValueError("核验已过期，请在文件列表查看目录位置" if check else "预览已过期，请重新预览") from exc
    except BadData as exc:
        raise ValueError("预览已失效，请重新预览") from exc
    if plan.get("account_index") != index or plan.get("status") != "ready" or plan.get("can_move") is not True:
        raise ValueError("预览已失效，请重新预览")
    return Quark(cookie, index), plan


def _library_move_request(*, check):
    config = Config.read_json(CONFIG_PATH)
    account, plan = _library_confirmed_plan(config, check=check)
    if check:
        data = check_library_organize(account, plan)
    else:
        db = RecordDB()
        try:
            data = move_library_organize(config, db, account, plan)
        finally:
            db.close()
    if data["status"] == "moved":
        prefix = f"{plan['account_index']}_"
        with cache_lock:
            for key in [key for key in file_list_cache if key.startswith(prefix)]:
                del file_list_cache[key]
    return data


def _transfer_organize_library_action(*, check):
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    try:
        if check:
            data = _library_move_request(check=True)
        else:
            with transfer_operation_lock(CONFIG_PATH, exclusive=True):
                data = _library_move_request(check=False)
        return jsonify({"success": True, "data": data})
    except (ValueError, TransferOperationBusy) as exc:
        return jsonify({"success": False, "message": str(exc)}), 409
    except Exception:
        logging.exception("无法确认已保存剧集的移动结果")
        return jsonify({"success": False, "message": "暂时无法确认目录位置，请稍后核验"}), 502


@app.route("/api/transfer_organize/library/move", methods=["POST"])
def transfer_organize_library_move():
    return _transfer_organize_library_action(check=False)


@app.route("/api/transfer_organize/library/check", methods=["POST"])
def transfer_organize_library_check():
    return _transfer_organize_library_action(check=True)


@app.route("/move_file", methods=["POST"])
@_transfer_file_operation
def move_file():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})

    # 获取账号索引参数
    account_index = int(request.json.get("account_index", 0))

    # 验证账号索引
    if account_index < 0 or account_index >= len(config_data["cookie"]):
        return jsonify({"success": False, "message": "账号索引无效"})

    account = Quark(config_data["cookie"][account_index], account_index)

    # 获取参数
    file_ids = request.json.get("file_ids", [])
    target_folder_id = request.json.get("target_folder_id")

    if not file_ids:
        return jsonify({"success": False, "message": "缺少文件ID列表"})

    if not target_folder_id:
        return jsonify({"success": False, "message": "缺少目标文件夹ID"})

    try:
        # 调用夸克网盘的移动API
        response = account.move(file_ids, target_folder_id)

        if response["code"] == 0:
            return jsonify({
                "success": True,
                "message": f"成功移动 {len(file_ids)} 个项目",
                "moved_count": len(file_ids)
            })
        else:
            return jsonify({
                "success": False,
                "message": response.get("message", "移动失败")
            })
    except Exception as e:
        return jsonify({
            "success": False,
            "message": f"移动文件时出错: {str(e)}"
        })


@app.route("/extract_file", methods=["POST"])
@_transfer_file_operation
def extract_file():
    """云解压压缩文件（文件整理页面使用）"""
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})

    account_index = int(request.json.get("account_index", 0))
    file_id = request.json.get("file_id")
    file_name = request.json.get("file_name", "")
    extract_mode = request.json.get("extract_mode", "keep_structure_keep_archive")
    target_folder_id = request.json.get("target_folder_id", "0")

    if not file_id:
        return jsonify({"success": False, "message": "缺少文件ID"})

    if account_index < 0 or account_index >= len(config_data["cookie"]):
        return jsonify({"success": False, "message": "账号索引无效"})

    # 校验解压模式
    valid_modes = (
        "keep_structure_keep_archive",
        "flat_files_keep_archive",
        "keep_structure_delete_archive",
        "flat_files_delete_archive",
    )
    if extract_mode not in valid_modes:
        return jsonify({"success": False, "message": "无效的解压模式"})

    try:
        account = Quark(config_data["cookie"][account_index], account_index)
        if not account.is_archive_file(file_name):
            return jsonify({"success": False, "message": "该文件不是支持的压缩格式"})

        result = account.process_auto_extract(
            archive_fid=file_id,
            archive_name=file_name,
            target_pdir_fid=str(target_folder_id),
            extract_mode=extract_mode,
            task=None,
        )

        if result.get("success"):
            return jsonify({
                "success": True,
                "message": "解压成功",
                "total_files": result.get("total_files", 0),
            })
        resp = {
            "success": False,
            "message": result.get("message", "解压失败"),
        }
        if result.get("suggest_client"):
            resp["suggest_client"] = True  # 建议使用夸克客户端解压（如文件过大等）
        return jsonify(resp)
    except Exception as e:
        logging.exception("云解压失败")
        return jsonify({
            "success": False,
            "message": f"解压时出错: {str(e)}",
        })


@app.route("/create_folder", methods=["POST"])
@_transfer_file_operation
def create_folder():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})

    # 获取请求参数
    data = request.json
    parent_folder_id = data.get("parent_folder_id")
    folder_name = data.get("folder_name", "新建文件夹")
    account_index = int(data.get("account_index", 0))

    # 验证参数
    if not parent_folder_id:
        return jsonify({"success": False, "message": "缺少父目录ID"})

    # 验证账号索引
    if account_index < 0 or account_index >= len(config_data["cookie"]):
        return jsonify({"success": False, "message": "账号索引无效"})

    try:
        # 初始化夸克网盘客户端
        account = Quark(config_data["cookie"][account_index], account_index)

        # 调用新建文件夹API
        response = account.mkdir_in_folder(parent_folder_id, folder_name)

        if response.get("code") == 0:
            # 创建成功，返回新文件夹信息
            new_folder = response.get("data", {})
            return jsonify({
                "success": True,
                "message": "文件夹创建成功",
                "data": {
                    "fid": new_folder.get("fid"),
                    "file_name": new_folder.get("file_name", folder_name),
                    "dir": True,
                    "size": 0,
                    "updated_at": new_folder.get("updated_at"),
                    "include_items": 0
                }
            })
        else:
            # 处理特定的错误信息
            error_message = response.get("message", "创建文件夹失败")

            # 检查是否是同名文件夹冲突
            if "同名" in error_message or "已存在" in error_message or "重复" in error_message or "doloading" in error_message:
                error_message = "已存在同名文件夹，请修改名称后再试"

            return jsonify({
                "success": False,
                "message": error_message
            })

    except Exception as e:
        logging.error(f">>> 创建文件夹时出错: {str(e)}")
        return jsonify({
            "success": False,
            "message": f"创建文件夹时出错: {str(e)}"
        })


# 添加任务接口
@app.route("/api/add_task", methods=["POST"])
@_transfer_file_operation
def add_task():
    global config_data
    # 验证token
    if not is_login():
        return jsonify({"success": False, "code": 1, "message": "未登录"}), 401
    # 必选字段
    request_data = request.json
    required_fields = ["taskname", "shareurl", "savepath"]
    for field in required_fields:
        if field not in request_data or not request_data[field]:
            return (
                jsonify(
                    {"success": False, "code": 2, "message": f"缺少必要字段: {field}"}
                ),
                400,
            )
    request_data.pop("transfer_destination", None)
    request_data.pop("_task_save_path", None)
    try:
        request_data["transfer_classification"] = normalize_task_classification(
            request_data.get("transfer_classification", {"mode": "fixed"}),
            request_data["savepath"], strict=True,
        )
    except ValueError as exc:
        return jsonify({"success": False, "code": 2, "message": str(exc)}), 400
    # 添加任务
    config_data["tasklist"].append(request_data)
    Config.write_json(CONFIG_PATH, config_data)
    logging.info(f">>> 通过API添加任务: {request_data['taskname']}")
    return jsonify(
        {"success": True, "code": 0, "message": "任务添加成功", "data": request_data}
    )


# 定时任务执行的函数
def run_python(args):
    global _crontab_task_process
    
    logging.info(">>> 开始执行定时运行全部任务")
    
    # 检查上一次任务是否还在运行，如果是则强制终止
    if _crontab_task_process is not None:
        try:
            # 检查进程是否还在运行（poll() 返回 None 表示还在运行，返回退出码表示已结束）
            poll_result = _crontab_task_process.poll()
            if poll_result is None:  # 进程还在运行
                logging.warning(">>> 检测到上一次定时运行全部任务仍在运行，正在强制终止...")
                _crontab_task_process.kill()
                _crontab_task_process.wait(timeout=10)
                logging.warning(">>> 已强制终止上一次定时运行全部任务")
            else:  # 进程已结束（正常或异常退出）
                logging.debug(f">>> 上一次定时运行全部任务已结束（退出码: {poll_result}）")
        except ProcessLookupError:
            # 进程不存在（可能已被系统清理）
            logging.debug(">>> 上一次定时运行全部任务进程已不存在/已自动清理")
        except Exception as e:
            logging.warning(f">>> 检查/终止上一次定时运行全部任务时出错: {e}")
        finally:
            # 无论什么情况，都清除进程对象，确保下次能正常运行
            _crontab_task_process = None

    # 在定时任务开始前清理过期缓存
    try:
        cleaned_count = cleanup_expired_cache()
        if cleaned_count > 0:
            logging.info(f">>> 清理了 {cleaned_count} 个过期缓存项")
    except Exception as e:
        logging.warning(f">>> 清理缓存时出错: {e}")

    # 检查是否需要随机延迟执行
    if delay := config_data.get("crontab_delay"):
        try:
            delay_seconds = int(delay)
            if delay_seconds > 0:
                # 在0到设定值之间随机选择一个延迟时间
                random_delay = random.randint(0, delay_seconds)
                logging.info(f">>> 随机延迟执行 {random_delay} 秒")
                time.sleep(random_delay)
        except (ValueError, TypeError):
            logging.warning(f">>> 延迟执行设置无效: {delay}")

    # 内部函数：执行一次任务
    def execute_task():
        """执行一次定时任务，返回退出码"""
        global _crontab_task_process
        
        process_env = os.environ.copy()
        process_env["PYTHONIOENCODING"] = "utf-8"
        
        # 构建命令
        if isinstance(args, str):
            import shlex
            args_list = shlex.split(args)
            command = [PYTHON_PATH, "-u"] + args_list
        else:
            command = [PYTHON_PATH, "-u"] + list(args)
        
        # 启动进程并记录，实时输出日志
        _crontab_task_process = subprocess.Popen(
            command,
            env=process_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,  # 行缓冲，确保实时输出
        )
        
        # 实时读取输出并写入日志，保留完整日志功能
        # 全局变量：跟踪上一次输出是否是空行
        last_was_empty = False
        
        try:
            for line in iter(_crontab_task_process.stdout.readline, ""):
                stripped_line = line.rstrip()
                # 检查是否是空行（去除换行符后是否为空）
                is_empty = not stripped_line
                
                # 如果是空行且上一次也是空行，跳过本次输出
                if is_empty and last_was_empty:
                    continue
                
                # 输出日志（空行也输出，但避免连续空行）
                if is_empty:
                    logging.info("")
                    last_was_empty = True
                else:
                    _log_subprocess_line(stripped_line)
                    last_was_empty = False
        finally:
            _crontab_task_process.stdout.close()
        
        # 等待进程完成并返回退出码
        returncode = _crontab_task_process.wait()
        return returncode

    # 执行任务，支持重试机制
    max_retries = 1  # 最多重试1次（即总共执行2次）
    retry_count = 0
    returncode = None
    
    try:
        # 第一次执行
        returncode = execute_task()
        
        if returncode == 0:
            logging.info(">>> 定时运行全部任务执行成功")
        else:
            logging.warning(f">>> 定时运行全部任务执行完成但返回非零退出码: {returncode}")
            
            # 如果返回非零退出码，进行重试
            if retry_count < max_retries:
                retry_count += 1
                logging.warning(">>> 检测到非零退出码，将在 5 秒后自动重试一次定时运行全部任务...")
                time.sleep(5)  # 重试前等待5秒，避免立即重试
                logging.info(">>> 开始重试定时运行全部任务")
                
                # 重试执行
                returncode = execute_task()
                
                if returncode == 0:
                    logging.info(">>> 定时运行全部任务重试成功")
                else:
                    logging.warning(f">>> 定时运行全部任务重试完成但返回非零退出码: {returncode}")
        
        # 定时任务执行完毕后，通知前端更新（包括已转存集数和当日更新标识）
        # 注意：每个转存成功时已经通过 /api/calendar/metrics/sync_task 更新了数据库并发送了通知
        # 这里只需要发送一个总体的完成通知，让前端知道定时任务已完成，可以统一刷新数据
        try:
            notify_calendar_changed('crontab_task_completed')
            logging.debug(">>> 已通知前端更新已转存集数和当日更新标识（定时任务执行完毕）")
        except Exception as e:
            logging.warning(f">>> 通知前端更新已转存集数和当日更新标识失败: {e}")
    except Exception as e:
        logging.error(f">>> 定时运行全部任务执行异常: {str(e)}")
        import traceback
        logging.error(f">>> 异常堆栈: {traceback.format_exc()}")
    finally:
        # 每日首次定时任务执行后自动备份 config 目录下的 data.db 与 quark_config.json
        try:
            ensure_daily_backup_if_due(CONFIG_PATH, config_data)
        except Exception as backup_err:
            logging.warning(f">>> 自动备份异常: {backup_err}")
        # 任务完成，清除进程对象
        _crontab_task_process = None


# 重新加载任务
def reload_tasks():
    global _last_crontab, _last_crontab_delay
    # 读取定时规则
    if crontab := config_data.get("crontab"):
        if scheduler.state == 1:
            scheduler.pause()  # 暂停调度器
        trigger = CronTrigger.from_crontab(crontab)
        scheduler.remove_all_jobs()
        scheduler.add_job(
            run_python,
            trigger=trigger,
            args=[f"{SCRIPT_PATH} {CONFIG_PATH}"],
            id=SCRIPT_PATH,
            misfire_grace_time=None,
            coalesce=True,
            max_instances=1,
        )
        if scheduler.state == 0:
            scheduler.start()
        elif scheduler.state == 2:
            scheduler.resume()
        
        # 读取延迟执行设置
        delay = config_data.get("crontab_delay")
        delay_str = str(delay) if delay is not None else None
        
        # 仅在配置真正改变时输出日志（避免重复输出）
        crontab_changed = (_last_crontab != crontab)
        delay_changed = (_last_crontab_delay != delay_str)
        
        if crontab_changed or delay_changed:
            scheduler_state_map = {0: "停止", 1: "运行", 2: "暂停"}
            logging.info(">>> 重载调度器")
            logging.info(f"调度状态: {scheduler_state_map[scheduler.state]}")
            # 合并输出：定时规则 + 任务说明
            logging.info(f"已启动定时运行全部任务，定时规则 {crontab}")
            # 记录延迟执行设置
            if delay:
                logging.info(f"延迟执行: 0-{delay}秒")
            # 更新记录的值
            _last_crontab = crontab
            _last_crontab_delay = delay_str

        # 每次 reload_tasks() 会调用 scheduler.remove_all_jobs()，会把“按播出时间”的 DateTrigger 一起清掉。
        # 这里参考 __main__ 中的启动流程，在重载后立即重新注册：
        try:
            restart_calendar_refresh_job()
        except Exception:
            pass
        try:
            restart_emby_refresh_job()
        except Exception:
            pass
        try:
            restart_feiniu_refresh_job()
        except Exception:
            pass
        try:
            restart_daily_aired_update_job()
        except Exception:
            pass
        try:
            restart_auto_cleanup_completed_job()
        except Exception:
            pass
        try:
            # 重新计算并注册所有节目/指定节目的“播出状态刷新任务”
            _trigger_airtime_reschedule('startup')
        except Exception:
            pass

        # 不再冗余输出现有任务列表
        return True
    else:
        # crontab 被移除的情况
        if _last_crontab is not None:
            logging.info(">>> no crontab")
            _last_crontab = None
            _last_crontab_delay = None
        return False


def init():
    global config_data, task_plugins_config_default
    logging.info(">>> 初始化配置")
    # 检查配置文件是否存在
    if not os.path.exists(CONFIG_PATH):
        if not os.path.exists(os.path.dirname(CONFIG_PATH)):
            os.makedirs(os.path.dirname(CONFIG_PATH))
        with open("quark_config.json", "rb") as src, open(CONFIG_PATH, "wb") as dest:
            dest.write(src.read())

    # 读取配置
    config_data = Config.read_json(CONFIG_PATH)
    Config.breaking_change_update(config_data)
    
    # 自动清理剧集识别规则配置
    cleanup_episode_patterns_config(config_data)

    # 默认管理账号
    config_data["webui"] = {
        "username": os.environ.get("WEBUI_USERNAME")
        or config_data.get("webui", {}).get("username", "admin"),
        "password": os.environ.get("WEBUI_PASSWORD")
        or config_data.get("webui", {}).get("password", "admin"),
    }

    # 默认定时规则
    if not config_data.get("crontab"):
        config_data["crontab"] = "0 8,18,20 * * *"
    
    # 默认延迟执行设置
    if "crontab_delay" not in config_data:
        config_data["crontab_delay"] = 0
    
    # 默认执行周期模式设置
    if "execution_mode" not in config_data:
        config_data["execution_mode"] = "manual"

    # 初始化追剧日历时区模式（原始时区 / 本地时区）
    if "calendar_timezone_mode" not in config_data:
        config_data["calendar_timezone_mode"] = "original"
    # 初始化本地时区（用于 Trakt 播出时间转换与本地时间判断）
    if "local_timezone" not in config_data:
        # 默认按照北京时间处理，也支持用户后续在配置文件中手动修改
        config_data["local_timezone"] = "Asia/Shanghai"

    # 初始化 Trakt 配置（仅存储 Client ID，用于调用节目播出时间 API）
    if "trakt" not in config_data or not isinstance(config_data.get("trakt"), dict):
        config_data["trakt"] = {"client_id": ""}
    else:
        config_data["trakt"].setdefault("client_id", "")

    # 初始化插件配置
    _, plugins_config_default, task_plugins_config_default = Config.load_plugins()
    plugins_config_default.update(config_data.get("plugins", {}))
    config_data["plugins"] = plugins_config_default
    
    # 获取禁用的插件列表
    disabled_plugins = set()
    if PLUGIN_FLAGS:
        disabled_plugins = {name.lstrip('-') for name in PLUGIN_FLAGS.split(',')}
    
    # 清理所有任务中被禁用插件的配置
    if config_data.get("tasklist"):
        for task in config_data["tasklist"]:
            if "addition" in task:
                for plugin_name in list(task["addition"].keys()):
                    if plugin_name in disabled_plugins:
                        del task["addition"][plugin_name]
    
    # 初始化插件配置模式（如果不存在）
    if "plugin_config_mode" not in config_data:
        config_data["plugin_config_mode"] = {
            "aria2": "independent",
            "alist_strm_gen": "independent",
            "emby": "independent"
        }
    
    # 初始化全局插件配置（如果不存在）
    if "global_plugin_config" not in config_data:
        config_data["global_plugin_config"] = {
            "aria2": {
                "auto_download": True,
                "pause": False,
                "auto_delete_quark_files": False
            },
            "alist_strm_gen": {
                "auto_gen": True
            },
            "emby": {
                "try_match": True,
                "media_id": ""
            }
        }

    # 初始化推送通知类型配置（如果不存在）
    if "push_notify_type" not in config_data:
        config_data["push_notify_type"] = "full"

    # 同步更新任务的插件配置
    sync_task_plugins_config()

    # 旧版升级：自动补全任务分享订阅元数据（无需打开编辑窗口）
    ensure_task_share_metadata_migrated(config_data)

    # 更新配置
    Config.write_json(CONFIG_PATH, config_data)


# 总览页：转存记录统计（今日转存数/大小、累计记录数/大小）
@app.route("/overview_transfer_stats")
def get_overview_transfer_stats():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    db = RecordDB()
    try:
        # 今日 0 点毫秒时间戳
        now = datetime.now()
        today_start = int(datetime(now.year, now.month, now.day).timestamp() * 1000)
        cursor = db.conn.cursor()
        # 累计统计（排除 rename/undo_rename，与转存记录页口径一致）
        cursor.execute(
            "SELECT COUNT(*), COALESCE(SUM(file_size), 0) FROM transfer_records "
            "WHERE task_name NOT IN ('rename', 'undo_rename')"
        )
        total_count, total_size = cursor.fetchone()
        # 今日统计
        cursor.execute(
            "SELECT COUNT(*), COALESCE(SUM(file_size), 0) FROM transfer_records "
            "WHERE transfer_time >= ? AND task_name NOT IN ('rename', 'undo_rename')",
            (today_start,)
        )
        today_count, today_size = cursor.fetchone()
        return jsonify({
            "success": True,
            "data": {
                "today_count": today_count or 0,
                "today_size": today_size or 0,
                "total_count": total_count or 0,
                "total_size": total_size or 0,
            }
        })
    except Exception as exc:
        return jsonify({"success": False, "message": f"统计失败: {exc}"})
    finally:
        try:
            db.close()
        except Exception:
            pass


def _parse_bound_task_names(raw):
    if not raw:
        return []
    return [part.strip() for part in str(raw).split(",") if part and str(part).strip()]


def load_overview_calendar_index(tasklist):
    """批量读取日历/转存指标，供总览统计使用（不走 /api/calendar/tasks 重接口）。"""
    calendar_by_name = {}
    complete_by_name = {}
    if not tasklist:
        return calendar_by_name, complete_by_name

    metrics_by_name = {}
    metrics_by_task_key = {}
    task_name_counts = {}
    for configured_task in tasklist or []:
        configured_name = task_display_name(configured_task)
        if configured_name:
            task_name_counts[configured_name] = task_name_counts.get(configured_name, 0) + 1
    season_metrics = {}
    shows_by_id = {}
    shows_by_task = {}
    finales = set()
    season_totals = {}
    names_with_records = set()

    try:
        cal_db = CalendarDB()
        cur = cal_db.conn.cursor()
        try:
            cur.execute(
                "SELECT task_name, save_path, tmdb_id, season_number, transferred_count, progress_pct FROM task_metrics"
            )
            for task_name, save_path, tmdb_id, season_number, transferred_count, progress_pct in cur.fetchall() or []:
                if not task_name:
                    continue
                metric = {
                    "tmdb_id": tmdb_id,
                    "season_number": season_number,
                    "transferred_count": transferred_count,
                    "progress_pct": progress_pct,
                }
                metrics_by_task_key[(str(task_name), normalize_save_path(save_path))] = metric
                if not save_path:
                    metrics_by_name[str(task_name)] = metric
        except Exception:
            pass
        try:
            cur.execute(
                "SELECT tmdb_id, season_number, transferred_count, aired_count, total_count FROM season_metrics"
            )
            for tmdb_id, season_number, transferred_count, aired_count, total_count in cur.fetchall() or []:
                try:
                    season_metrics[(int(tmdb_id), int(season_number))] = {
                        "transferred_count": transferred_count,
                        "aired_count": aired_count,
                        "total_count": total_count,
                    }
                except Exception:
                    continue
        except Exception:
            pass
        try:
            cur.execute("SELECT tmdb_id, status, content_type, bound_task_names FROM shows")
            for tmdb_id, status, content_type, bound_task_names in cur.fetchall() or []:
                try:
                    tid = int(tmdb_id)
                except Exception:
                    continue
                show = {"tmdb_id": tid, "status": _normalize_stored_show_status(status), "content_type": content_type}
                shows_by_id[tid] = show
                for bound_name in _parse_bound_task_names(bound_task_names):
                    shows_by_task[bound_name] = show
        except Exception:
            pass
        try:
            cur.execute(
                "SELECT DISTINCT tmdb_id, season_number FROM episodes "
                "WHERE LOWER(COALESCE(type, '')) LIKE '%finale%'"
            )
            for tmdb_id, season_number in cur.fetchall() or []:
                try:
                    finales.add((int(tmdb_id), int(season_number)))
                except Exception:
                    continue
        except Exception:
            pass
        try:
            cur.execute("SELECT tmdb_id, season_number, episode_count FROM seasons")
            for tmdb_id, season_number, episode_count in cur.fetchall() or []:
                try:
                    season_totals[(int(tmdb_id), int(season_number))] = int(episode_count or 0)
                except Exception:
                    continue
        except Exception:
            pass
        try:
            cal_db.close()
        except Exception:
            pass
    except Exception:
        pass

    try:
        rec_db = RecordDB()
        cur = rec_db.conn.cursor()
        cur.execute(
            "SELECT DISTINCT task_name FROM transfer_records "
            "WHERE task_name NOT IN ('rename', 'undo_rename')"
        )
        names_with_records = {row[0] for row in (cur.fetchall() or []) if row and row[0]}
        rec_db.close()
    except Exception:
        names_with_records = set()

    for task in tasklist:
        if not task or not isinstance(task, dict):
            continue
        name = task_display_name(task)
        if not name:
            continue

        cal = task.get("calendar_info") or {}
        match = cal.get("match") or {}
        tmdb_id = match.get("tmdb_id") or task.get("match_tmdb_id") or task.get("tmdb_id")
        metrics = metrics_by_task_key.get((name, _task_save_path(task))) or {}
        if not metrics and task_name_counts.get(name, 1) == 1:
            metrics = metrics_by_name.get(name) or {}
        if not tmdb_id:
            tmdb_id = metrics.get("tmdb_id")
        try:
            tmdb_id = int(tmdb_id) if tmdb_id not in (None, "") else None
        except Exception:
            tmdb_id = None

        show = shows_by_id.get(tmdb_id) if tmdb_id else None
        if not show:
            show = shows_by_task.get(name)
            if show and tmdb_id is None:
                tmdb_id = show.get("tmdb_id")

        season_number = metrics.get("season_number")
        try:
            season_number = int(season_number) if season_number not in (None, "") else None
        except Exception:
            season_number = None

        sm = season_metrics.get((tmdb_id, season_number)) if tmdb_id and season_number else {}
        transferred = metrics.get("transferred_count")
        if transferred is None and sm:
            transferred = sm.get("transferred_count")
        aired = (sm or {}).get("aired_count")
        total = (sm or {}).get("total_count")
        if not total and tmdb_id and season_number:
            total = season_totals.get((tmdb_id, season_number))

        try:
            transferred_i = int(transferred or 0)
        except Exception:
            transferred_i = 0
        try:
            aired_i = int(aired or 0)
        except Exception:
            aired_i = 0
        try:
            total_i = int(total or 0)
        except Exception:
            total_i = 0

        movie = is_movie_task(task)
        if movie:
            if transferred_i <= 0 and name in names_with_records:
                transferred_i = 1
            if total_i <= 0:
                total_i = 1
            if aired_i <= 0:
                aired_i = 1

        raw_status = (show or {}).get("status") or ""
        is_finale = bool(tmdb_id and season_number and (tmdb_id, season_number) in finales)
        matched_status = localize_show_status(
            raw_status, is_season_finale=is_finale, aired=aired_i, total=total_i
        )
        if movie and not matched_status:
            matched_status = "电影"

        calendar_by_name[name] = {
            "content_type": (show or {}).get("content_type"),
            "matched_status": matched_status,
            "status": matched_status,
            "season_counts": {
                "transferred_count": transferred_i,
                "aired_count": aired_i,
                "total_count": total_i,
            },
            "match_tmdb_id": tmdb_id,
            "tmdb_id": tmdb_id,
        }

        if movie:
            complete_by_name[name] = name in names_with_records or transferred_i >= 1
        else:
            complete_by_name[name] = total_i > 0 and transferred_i >= total_i

    return calendar_by_name, complete_by_name


def inspect_shareurl_for_ban(shareurl):
    """检查分享是否已失效。返回格式化后的 ban 文案；有效或可恢复错误返回 None。"""
    if not shareurl:
        return None
    try:
        url = str(shareurl)
        if "pan.qoark.cn" in url:
            url = _resolve_qoark_redirect(url)
        account = Quark("", 0)
        pwd_id, passcode, pdir_fid, paths = account.extract_url(url)
        if not pwd_id:
            formatted = format_shareurl_ban_message("提取链接参数失败，请检查分享链接是否有效")
            return formatted or "提取链接参数失败，请检查分享链接是否有效"
        is_sharing, stoken, _author = account.get_stoken(pwd_id, passcode)
        if not is_sharing:
            return format_shareurl_ban_message(stoken)
        share_detail = account.get_detail(pwd_id, stoken, pdir_fid, _fetch_share=1)
        if isinstance(share_detail, dict) and share_detail.get("error"):
            return format_shareurl_ban_message(share_detail.get("error"))
        file_list = share_detail.get("list") if isinstance(share_detail, dict) else None
        if file_list is not None and len(file_list) == 0:
            return "该分享已被删除，无法访问"
        return None
    except Exception:
        return None


def refresh_incomplete_share_bans(tasklist, complete_by_name):
    """仅对未完成且尚未标记失效的任务验链；新失效只回写 shareurl_ban。"""
    if not tasklist:
        return {}
    if not _overview_share_refresh_lock.acquire(blocking=False):
        return {}
    new_bans = {}
    try:
        for task in tasklist:
            if not task or not isinstance(task, dict):
                continue
            name = task_display_name(task)
            if name and complete_by_name.get(name):
                continue
            if task.get("shareurl_ban"):
                continue
            shareurl = task.get("shareurl")
            if not shareurl:
                continue
            ban = inspect_shareurl_for_ban(shareurl)
            if not ban:
                continue
            task["shareurl_ban"] = ban
            if name:
                new_bans[name] = ban
        if new_bans:
            try:
                Config.write_json(CONFIG_PATH, config_data)
            except Exception:
                logging.warning("回写分享失效标记失败", exc_info=True)
        return new_bans
    finally:
        _overview_share_refresh_lock.release()


def load_runtime_task_errors():
    """读取运行期任务错误登记（每个出错任务一行，不含失败次数）。

    只在任务仍存在于配置里时返回：删任务时错误行已随手清理，这里再兜底过滤一次，
    避免历史脏数据让「待处理」永远大于 0。
    """
    tasklist = (config_data or {}).get("tasklist", []) if isinstance(config_data, dict) else []
    # 任务名 -> 当前配置里的保存路径集合：任务改过保存路径后，旧路径上的错误行
    # 不能继续算在这条任务头上，否则「待处理」会一直清不掉。
    paths_by_name = {}
    for task in (tasklist or []):
        name = task_display_name(task)
        if not name:
            continue
        path = normalize_save_path(task.get("savepath") or task.get("save_path") or "")
        paths_by_name.setdefault(name, set()).add(path)
    if not paths_by_name:
        return {}
    by_name = {}
    db = None
    try:
        db = CalendarDB()
        for row in db.get_task_errors() or []:
            name = str(row.get("taskname") or "").strip()
            if not name or name not in paths_by_name:
                continue
            row_path = normalize_save_path(row.get("save_path") or "")
            known_paths = paths_by_name.get(name) or set()
            # 旧版本没存路径的空值行：仅在该任务名唯一时沿用（与转存记录归属同口径）
            if row_path:
                if row_path not in known_paths:
                    continue
            elif len(known_paths) > 1:
                continue
            # 每任务一条：同名多季也合并到任务名维度，与「待处理」计数口径一致
            by_name.setdefault(name, {
                "message": row.get("message") or "",
                "occurred_at": row.get("occurred_at"),
            })
    except Exception as exc:
        logging.debug(f"读取任务错误登记失败: {exc}")
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
    return by_name


# 总览页：任务看板统计（类型/追更中/今日加入/待处理/状态分布）
@app.route("/overview_task_stats")
def get_overview_task_stats():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    try:
        refresh = str(request.args.get("refresh", "")).lower() in ("1", "true", "yes")
        tasklist = config_data.get("tasklist") or []
        calendar_by_name, complete_by_name = load_overview_calendar_index(tasklist)
        if refresh:
            refresh_incomplete_share_bans(tasklist, complete_by_name)
        today = datetime.now().strftime("%Y-%m-%d")
        stats = compute_overview_task_stats(
            tasklist,
            calendar_by_name=calendar_by_name,
            complete_by_name=complete_by_name,
            today=today,
            error_tasks_by_name=load_runtime_task_errors(),
        )
        return jsonify({"success": True, "data": stats})
    except Exception as exc:
        return jsonify({"success": False, "message": f"统计失败: {exc}"})


# 获取历史转存记录
@app.route("/history_records")
def get_history_records():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
        
    # 获取请求参数
    page = int(request.args.get("page", 1))
    page_size = int(request.args.get("page_size", 20))
    sort_by = request.args.get("sort_by", "transfer_time")
    order = request.args.get("order", "desc")
    
    # 获取筛选参数
    task_name_filter = request.args.get("task_name", "")
    keyword_filter = request.args.get("keyword", "")
    task_names_raw = request.args.get("task_names", "")
    task_name_list = []
    if task_names_raw:
        try:
            decoded_names = json.loads(task_names_raw)
            if isinstance(decoded_names, list):
                task_name_list = [
                    str(name).strip() for name in decoded_names
                    if isinstance(name, (str, bytes)) and str(name).strip()
                ]
        except Exception:
            task_name_list = []
    
    # 是否只请求所有任务名称
    get_all_task_names = request.args.get("get_all_task_names", "").lower() in ["true", "1", "yes"]
    # 是否仅返回符合筛选条件的记录 ID（用于全选）
    ids_only = request.args.get("ids_only", "").lower() in ["true", "1", "yes"]
    
    # 初始化数据库
    db = RecordDB()
    
    # 如果请求所有任务名称，单独查询并返回
    if get_all_task_names:
        cursor = db.conn.cursor()
        cursor.execute("SELECT DISTINCT task_name FROM transfer_records WHERE task_name NOT IN ('rename', 'undo_rename') ORDER BY task_name")
        all_task_names = [row[0] for row in cursor.fetchall()]
        
        # 如果同时请求分页数据，继续常规查询
        if page > 0 and page_size > 0:
            result = db.get_records(
                page=page, 
                page_size=page_size, 
                sort_by=sort_by, 
                order=order,
                task_name_filter=task_name_filter,
                keyword_filter=keyword_filter,
                task_name_list=task_name_list,
                exclude_task_names=["rename", "undo_rename"],
                ids_only=ids_only
            )
            # 添加所有任务名称到结果中
            result["all_task_names"] = all_task_names
            
            # 处理记录格式化
            if not ids_only and result.get("records"):
                format_records(result["records"])
            
            return jsonify({"success": True, "data": result})
        else:
            # 只返回任务名称
            return jsonify({"success": True, "data": {"all_task_names": all_task_names}})
    
    # 常规查询
    result = db.get_records(
        page=page, 
        page_size=page_size, 
        sort_by=sort_by, 
        order=order,
        task_name_filter=task_name_filter,
        keyword_filter=keyword_filter,
        task_name_list=task_name_list,
        exclude_task_names=["rename", "undo_rename"],
        ids_only=ids_only
    )
    
    # 处理记录格式化
    if not ids_only and result.get("records"):
        format_records(result["records"])
    
    return jsonify({"success": True, "data": result})


def _delete_transfer_records(ids):
    db = RecordDB()
    deleted = 0
    affected = {}
    tasks = config_data.get("tasklist") or []
    try:
        for record_id in ids:
            record = db.get_record_by_id(record_id)
            if not record or not db.delete_record(record_id):
                continue
            deleted += 1
            task = _task_for_transfer_record(record["task_name"], record["save_path"], record.get("task_save_path"), tasks)
            if task:
                affected[_task_path_key(task)] = task
    finally:
        db.close()
    for task in affected.values():
        recompute_task_metrics_and_notify(task)
    if deleted:
        notify_calendar_changed("delete_records")
    return deleted


# 删除转存记录
@app.route("/delete_history_records", methods=["POST"])
def delete_history_records():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    
    # 获取要删除的记录ID列表
    record_ids = request.json.get("record_ids", [])
    
    if not record_ids:
        return jsonify({"success": False, "message": "未提供要删除的记录ID"})
    
    deleted_count = _delete_transfer_records(record_ids)

    return jsonify({
        "success": True,
        "message": f"成功删除 {deleted_count} 条记录",
        "deleted_count": deleted_count
    })


# 获取任务最新转存信息（包括日期和文件）
@app.route("/task_latest_info")
def get_task_latest_info():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})

    try:
        # 初始化数据库
        db = RecordDB()
        cursor = db.conn.cursor()

        task_latest_records = {}       # 唯一任务名的兼容映射
        task_latest_files = {}         # 唯一任务名的兼容映射
        task_latest_records_by_path = {}
        task_latest_files_by_path = {}
        latest_records_by_task = {}
        latest_files_by_task = {}
        configured_tasks = (config_data or {}).get('tasklist', []) if isinstance(config_data, dict) else []
        same_name_counts = {}
        for task in configured_tasks:
            name = _task_name(task)
            if name:
                same_name_counts[name] = same_name_counts.get(name, 0) + 1

        for task in configured_tasks:
            task_name = _task_name(task)
            task_key = json.dumps(_task_path_key(task), ensure_ascii=False, separators=(",", ":"))
            latest_records_by_task[task_key] = None
            latest_files_by_task[task_key] = None
            latest_time, best_file = _latest_transfer_for_task(
                cursor, task, same_name_counts.get(task_name, 1)
            )
            if latest_time:
                # 1. 处理最新转存日期
                try:
                    # 确保时间戳在合理范围内
                    timestamp = int(latest_time)
                    if timestamp > 9999999999:  # 检测是否为毫秒级时间戳（13位）
                        timestamp = timestamp / 1000  # 转换为秒级时间戳

                    if 0 < timestamp < 4102444800:  # 从1970年到2100年的合理时间戳范围
                        # 格式化为月-日格式（用于显示）和完整日期（用于今日判断）
                        date_obj = datetime.fromtimestamp(timestamp)
                        formatted_date = date_obj.strftime("%m-%d")
                        full_date = date_obj.strftime("%Y-%m-%d")
                        record_value = {
                            "display": formatted_date,  # 显示用的 MM-DD 格式
                            "full": full_date          # 比较用的 YYYY-MM-DD 格式
                        }
                        save_path = _task_save_path(task)
                        latest_records_by_task[task_key] = record_value
                        if save_path:
                            task_latest_records_by_path[save_path] = record_value
                        if same_name_counts.get(task_name, 1) == 1:
                            task_latest_records[task_name] = record_value
                except (ValueError, TypeError, OverflowError):
                    pass  # 忽略无效的时间戳

                # 2. 处理最新转存文件。文件已由 _latest_transfer_for_task 按路径隔离。
                if best_file:
                    file_name_without_ext = os.path.splitext(best_file)[0]
                    processed_name = process_season_episode_info(file_name_without_ext, task_name)
                    save_path = _task_save_path(task)
                    latest_files_by_task[task_key] = processed_name
                    if save_path:
                        task_latest_files_by_path[save_path] = processed_name
                    if same_name_counts.get(task_name, 1) == 1:
                        task_latest_files[task_name] = processed_name

        # 注入"追剧日历"层面的签名信息，便于前端在无新增转存文件时也能检测到新增/删除剧目
        try:
            caldb = CalendarDB()
            cur = caldb.conn.cursor()
            # shows 数量
            try:
                cur.execute('SELECT COUNT(*) FROM shows')
                shows_count = cur.fetchone()[0] if cur.fetchone is not None else 0
            except Exception:
                shows_count = 0
            # tmdb_id 列表（排序后拼接，变化即触发前端刷新）
            tmdb_sig = ''
            try:
                cur.execute('SELECT tmdb_id FROM shows ORDER BY tmdb_id ASC')
                ids = [str(r[0]) for r in cur.fetchall()]
                tmdb_sig = ','.join(ids)
            except Exception:
                tmdb_sig = ''
            # 写入到 latest_files，以复用前端现有签名计算逻辑
            task_latest_files['__calendar_shows__'] = str(shows_count)
            if tmdb_sig:
                task_latest_files['__calendar_tmdb_ids__'] = tmdb_sig
        except Exception:
            pass

        # 路径键直接并入旧映射，兼容旧前端，同时让同名任务可以按 savepath 读取。
        task_latest_records.update(task_latest_records_by_path)
        task_latest_files.update(task_latest_files_by_path)
        task_latest_records.update(latest_records_by_task)
        task_latest_files.update(latest_files_by_task)
        db.close()

        return jsonify({
            "success": True,
            "data": {
                "latest_records": task_latest_records,
                "latest_files": task_latest_files,
                "latest_records_by_path": task_latest_records_by_path,
                "latest_files_by_path": task_latest_files_by_path
            }
        })

    except Exception as e:
        return jsonify({
            "success": False,
            "message": f"获取任务最新信息失败: {str(e)}"
        })


# 获取当日更新的剧集（本地DB，按 transfer_records 当天记录聚合）
@app.route("/api/calendar/today_updates_local")
def get_calendar_today_updates_local():
    try:
        # 计算今天 00:00:00 与 23:59:59 的时间戳（毫秒）范围
        now = datetime.now()
        start_of_day = datetime(now.year, now.month, now.day)
        end_of_day = datetime(now.year, now.month, now.day, 23, 59, 59)
        start_ms = int(start_of_day.timestamp() * 1000)
        end_ms = int(end_of_day.timestamp() * 1000)

        # 读取今日的转存记录
        rdb = RecordDB()
        cur = rdb.conn.cursor()
        cur.execute(
            """
            SELECT task_name, renamed_to, original_name, transfer_time, save_path, task_save_path
            FROM transfer_records
            WHERE task_name NOT IN ('rename', 'undo_rename')
              AND transfer_time >= ? AND transfer_time <= ?
            ORDER BY id DESC
            """,
            (start_ms, end_ms)
        )
        rows = cur.fetchall() or []
        rdb.close()

        # 建立 task_name -> (tmdb_id, show_name) 的映射，优先使用已绑定的 shows
        tmdb_map = {}
        try:
            cal_db = CalendarDB()
            # shows 表有 bound_task_names，逐条解析绑定
            cur2 = cal_db.conn.cursor()
            cur2.execute('SELECT tmdb_id, name, bound_task_names FROM shows')
            show_rows = cur2.fetchall() or []
            cal_db.close()
            for tmdb_id, name, bound in show_rows:
                try:
                    bound_list = []
                    if bound:
                        bound_list = [b.strip() for b in str(bound).split(',') if b and b.strip()]
                    for tname in bound_list:
                        if tname:
                            tmdb_map[tname] = { 'tmdb_id': int(tmdb_id), 'show_name': name or '' }
                except Exception:
                    continue
        except Exception:
            tmdb_map = {}

        # 提取剧集编号/日期
        extractor = TaskExtractor()
        items = []
        configured_tasks = (config_data or {}).get('tasklist', []) if isinstance(config_data, dict) else []
        for task_name, renamed_to, original_name, transfer_time, save_path, owner_path in rows:
            task = _task_for_transfer_record(task_name, save_path, owner_path, configured_tasks)
            if task is None:
                continue
            # 解析进度信息
            base_name = os.path.splitext(renamed_to or '')[0]
            parsed = extractor.extract_progress_from_latest_file(base_name)
            season = parsed.get('season_number')
            ep = parsed.get('episode_number')
            air_date = parsed.get('air_date')
            if not season and not ep and not air_date:
                # 无法解析到有效信息则跳过
                continue
            match = (task.get("calendar_info") or {}).get("match") or {}
            bind = tmdb_map.get(task_name, {})
            items.append({
                'task_name': task_name,
                'task_save_path': _task_save_path(task),
                'save_path': normalize_save_path(save_path),
                'tmdb_id': match.get('tmdb_id') or bind.get('tmdb_id'),
                'show_name': match.get('matched_show_name') or bind.get('show_name') or '',
                'season_number': season,
                'episode_number': ep,
                'air_date': air_date
            })

        return jsonify({ 'success': True, 'data': { 'items': items } })
    except Exception as e:
        return jsonify({ 'success': False, 'message': f'读取当日更新失败: {str(e)}', 'data': { 'items': [] } })


# 删除单条转存记录
@app.route("/delete_history_record", methods=["POST"])
def delete_history_record():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    
    # 获取要删除的记录ID
    record_id = request.json.get("id")
    
    if not record_id:
        return jsonify({"success": False, "message": "未提供要删除的记录ID"})
    
    deleted = _delete_transfer_records([record_id])

    if deleted:
        return jsonify({
            "success": True, 
            "message": "成功删除 1 条记录",
        })
    else:
        return jsonify({
            "success": False, 
            "message": "记录删除失败，可能记录不存在",
        })


# 辅助函数：格式化记录
def format_records(records):
    for record in records:
        # 格式化时间戳为可读形式
        if "transfer_time" in record:
            try:
                # 确保时间戳在合理范围内
                timestamp = int(record["transfer_time"])
                if timestamp > 9999999999:  # 检测是否为毫秒级时间戳（13位）
                    timestamp = timestamp / 1000  # 转换为秒级时间戳
                
                if 0 < timestamp < 4102444800:  # 从1970年到2100年的合理时间戳范围
                    record["transfer_time_readable"] = datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
                else:
                    record["transfer_time_readable"] = "无效日期"
            except (ValueError, TypeError, OverflowError):
                record["transfer_time_readable"] = "无效日期"
                
        if "modify_date" in record:
            try:
                # 确保时间戳在合理范围内
                timestamp = int(record["modify_date"])
                if timestamp > 9999999999:  # 检测是否为毫秒级时间戳（13位）
                    timestamp = timestamp / 1000  # 转换为秒级时间戳
                    
                if 0 < timestamp < 4102444800:  # 从1970年到2100年的合理时间戳范围
                    record["modify_date_readable"] = datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
                else:
                    record["modify_date_readable"] = "无效日期"
            except (ValueError, TypeError, OverflowError):
                record["modify_date_readable"] = "无效日期"
                
        # 格式化文件大小
        if "file_size" in record:
            try:
                record["file_size_readable"] = format_bytes(int(record["file_size"]))
            except (ValueError, TypeError):
                record["file_size_readable"] = "未知大小"


@app.route("/get_user_info")
def get_user_info():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})

    user_info_list = []
    for idx, cookie in enumerate(config_data["cookie"]):
        account = Quark(cookie, idx)
        account_info = account.init()
        if account_info:
            # 检查是否有移动端参数
            has_mparam = bool(account.mparam)
            user_info_list.append({
                "index": idx,
                "nickname": account_info["nickname"],
                "is_active": account.is_active,
                "has_mparam": has_mparam
            })
        else:
            # 检查是否有移动端参数
            has_mparam = bool(account.mparam)
            user_info_list.append({
                "index": idx,
                "nickname": "",
                "is_active": False,
                "has_mparam": has_mparam
            })

    return jsonify({"success": True, "data": user_info_list})


@app.route("/get_accounts_detail")
def get_accounts_detail():
    """获取所有账号的详细信息，包括昵称和空间使用情况"""
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})

    accounts_detail = []
    for idx, cookie in enumerate(config_data["cookie"]):
        account = Quark(cookie, idx)
        account_info = account.init()

        # 如果无法获取账号信息，检查是否有移动端参数
        if not account_info:
            has_mparam = bool(account.mparam)
            # 如果只有移动端参数，跳过此账号（不显示在文件整理页面的账号选择栏中）
            if has_mparam:
                continue
            else:
                # 如果既没有账号信息也没有移动端参数，显示为未登录
                account_detail = {
                    "index": idx,
                    "nickname": "",
                    "is_active": False,
                    "used_space": 0,
                    "total_space": 0,
                    "usage_rate": 0,
                    "display_text": f"账号{idx + 1}（未登录）"
                }
                accounts_detail.append(account_detail)
                continue

        # 成功获取账号信息的情况
        account_detail = {
            "index": idx,
            "nickname": account_info["nickname"],
            "is_active": account.is_active,
            "used_space": 0,
            "total_space": 0,
            "usage_rate": 0,
            "display_text": ""
        }

        # 检查是否有移动端参数
        has_mparam = bool(account.mparam)
        
        if has_mparam:
            # 同时有cookie和移动端参数，尝试获取空间信息
            try:
                growth_info = account.get_growth_info()
                if growth_info:
                    total_capacity = growth_info.get("total_capacity", 0)
                    account_detail["total_space"] = total_capacity
                    # 显示昵称和总容量
                    total_str = format_bytes(total_capacity)
                    account_detail["display_text"] = f"{account_info['nickname']} · {total_str}"
                else:
                    # 获取空间信息失败，只显示昵称
                    account_detail["display_text"] = account_info["nickname"]
            except Exception as e:
                logging.error(f"获取账号 {idx} 空间信息失败: {str(e)}")
                # 获取空间信息失败，只显示昵称
                account_detail["display_text"] = account_info["nickname"]
        else:
            # 只有cookie，没有移动端参数，只显示昵称
            account_detail["display_text"] = account_info["nickname"]

        accounts_detail.append(account_detail)

    return jsonify({"success": True, "data": accounts_detail})


# 重置文件夹（删除文件夹内所有文件和相关记录）
@app.route("/reset_folder", methods=["POST"])
@_transfer_file_operation
def reset_folder():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})

    params = request.get_json(silent=True) or {}
    path = normalize_save_path(params.get("save_path"))
    if not path or path == "/":
        return jsonify({"success": False, "message": "请选择网盘根目录以外的保存目录"})
    try:
        scoped = _validated_destination_request(params)
        account_index = int(params.get("account_index", 0))
        if account_index < 0 or account_index >= len(config_data["cookie"]):
            return jsonify({"success": False, "message": "账号索引无效"})
        rdb = RecordDB()
        try:
            if account_index == 0 and any(paths_overlap(path, move[field]) for move in rdb.get_task_transfer_moves().values()
                                          for field in ("source_path", "target_path")):
                raise ValueError("目录移动等待核验，请到「文件整理」确认旧媒体分类整理结果")
            if scoped:
                name, original, path = scoped
                destinations = rdb.get_task_destinations()
                for other in config_data.get("tasklist") or []:
                    if _task_path_key(other) == (name, original):
                        continue
                    other_pin = destinations.get(_task_path_key(other)) or {}
                    other_path = other_pin.get("effective_save_path") or _task_save_path(other)
                    if save_path_matches(other_path, path) or save_path_matches(path, other_path):
                        return jsonify({"success": False, "message": "实际目录与其他任务共享，无法按任务重置"})
            account = Quark(config_data["cookie"][account_index], account_index)
            fid = _directory_fid(account, path)
            files = account.ls_dir(fid) if fid else []
            if not isinstance(files, list):
                return jsonify({"success": False, "message": "获取文件列表失败"})
            file_ids = [item["fid"] for item in files]
            if file_ids:
                result = account.delete(file_ids)
                if result.get("code") != 0:
                    return jsonify({"success": False, "message": result.get("message") or "重置目录失败"})

            cal_db = CalendarDB()
            released_destination = False
            try:
                if scoped:
                    deleted_records = rdb.delete_records_by_task(name, save_path=original)
                    rename_records = _rename_records_in_directory(rdb, path, scoped, include_subpaths=True)
                    deleted_records += sum(rdb.delete_record(record["id"]) for record in rename_records)
                    cal_db.delete_task_state(name, save_path=original)
                    released_destination = _release_content_guarded_destination(rdb, name, original)
                else:
                    records = rdb.get_records_by_save_path(path, include_subpaths=True)
                    deleted_records = sum(rdb.delete_record(record["id"]) for record in records)
                    cal_db.delete_task_state_by_path(path)
                    for name, original in {(rec["task_name"], rec.get("task_save_path")) for rec in records}:
                        if original and name not in ("rename", "undo_rename"):
                            cal_db.delete_task_state(name, save_path=original)
                            released_destination = (_release_content_guarded_destination(rdb, name, original)
                                                    or released_destination)
            finally:
                cal_db.close()
        finally:
            rdb.close()
        notify_calendar_changed("reset_folder")
        message = f"重置成功，删除了 {len(file_ids)} 个文件和 {deleted_records} 条记录"
        if scoped and released_destination:
            message += "；已清除旧的实际目录结论，下次运行任务时会重新判定"
        return jsonify({
            "success": True,
            "message": message,
            "deleted_files": len(file_ids),
            "deleted_records": deleted_records,
            "destination_released": bool(scoped and released_destination),
        })
    except Exception as exc:
        logging.warning("重置文件夹失败: %s", exc)
        return jsonify({"success": False, "message": f"重置文件夹时出错: {exc}"})


# 获取文件列表

@app.route("/file_list")
def get_file_list():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})

    # 获取请求参数
    folder_id = request.args.get("folder_id", "root")
    sort_by = request.args.get("sort_by", "file_name")
    order = request.args.get("order", "asc")
    page = int(request.args.get("page", 1))
    page_size = int(request.args.get("page_size", 15))
    account_index = int(request.args.get("account_index", 0))
    force_refresh = request.args.get("force_refresh", "false").lower() == "true"  # 新增账号索引参数

    try:
        # 验证账号索引
        if account_index < 0 or account_index >= len(config_data["cookie"]):
            return jsonify({"success": False, "message": "账号索引无效"})

        # 初始化夸克网盘客户端
        account = Quark(config_data["cookie"][account_index], account_index)

        # 获取文件列表
        if folder_id == "root":
            folder_id = "0"  # 根目录的ID为0
            paths = []  # 根目录没有路径
        else:
            # 获取当前文件夹的路径
            paths = account.get_paths(folder_id)

        # 获取性能配置
        perf_config = get_performance_config()
        api_page_size = perf_config.get("api_page_size", 200)
        cache_expire_time = perf_config.get("cache_expire_time", 30)

        # 缓存键
        cache_key = f"{account_index}_{folder_id}_{sort_by}_{order}"
        current_time = time.time()

        # 检查缓存（除非强制刷新）
        if not force_refresh:
            with cache_lock:
                if cache_key in file_list_cache:
                    cache_data, cache_time = file_list_cache[cache_key]
                    if current_time - cache_time < cache_expire_time:
                        # 使用缓存数据
                        cached_files = cache_data
                        total = len(cached_files)
                        start_idx = (page - 1) * page_size
                        end_idx = min(start_idx + page_size, total)
                        paginated_files = cached_files[start_idx:end_idx]

                        return jsonify({
                            "success": True,
                            "data": {
                                "list": paginated_files,
                                "total": total,
                                "paths": paths
                            }
                        })
        else:
            # 强制刷新时，清除当前目录的缓存
            with cache_lock:
                if cache_key in file_list_cache:
                    del file_list_cache[cache_key]

        # 无论分页还是全部模式，都必须获取所有文件才能进行正确的全局排序
        files = account.ls_dir(folder_id, page_size=api_page_size)

        if isinstance(files, dict) and files.get("error"):
            # 检查是否是目录不存在的错误
            error_msg = files.get('error', '未知错误')
            if "不存在" in error_msg or "无效" in error_msg or "找不到" in error_msg:
                return jsonify({"success": False, "message": f"目录不存在或无权限访问: {error_msg}"})
            else:
                return jsonify({"success": False, "message": f"获取文件列表失败: {error_msg}"})

        # 处理文件夹的include_items字段，确保空文件夹显示为0项而不是undefined
        for file_item in files:
            if file_item.get("dir", False):
                # 如果是文件夹，确保include_items字段存在且为数字
                if "include_items" not in file_item or file_item["include_items"] is None:
                    file_item["include_items"] = 0
                elif not isinstance(file_item["include_items"], (int, float)):
                    # 如果include_items不是数字类型，尝试转换为整数，失败则设为0
                    try:
                        file_item["include_items"] = int(file_item["include_items"])
                    except (ValueError, TypeError):
                        file_item["include_items"] = 0

        # 计算总数
        total = len(files)

        # 优化排序：使用更高效的排序方法
        def get_sort_key(file_item):
            if sort_by == "file_name":
                # 使用拼音排序
                return get_filename_pinyin_sort_key(file_item["file_name"])
            elif sort_by == "file_size":
                # 文件夹按项目数量排序，文件按大小排序
                return file_item.get("include_items", 0) if file_item["dir"] else file_item["size"]
            else:  # updated_at
                return file_item["updated_at"]

        # 分离文件夹和文件以优化排序
        if sort_by == "updated_at":
            # 修改日期排序时严格按照日期排序，不区分文件夹和文件
            files.sort(key=get_sort_key, reverse=(order == "desc"))
            sorted_files = files
        else:
            # 其他排序时目录始终在前面，分别排序以提高效率
            directories = [f for f in files if f["dir"]]
            normal_files = [f for f in files if not f["dir"]]

            directories.sort(key=get_sort_key, reverse=(order == "desc"))
            normal_files.sort(key=get_sort_key, reverse=(order == "desc"))

            sorted_files = directories + normal_files

        # 更新缓存
        with cache_lock:
            file_list_cache[cache_key] = (sorted_files, current_time)

        # 分页
        start_idx = (page - 1) * page_size
        end_idx = min(start_idx + page_size, total)
        paginated_files = sorted_files[start_idx:end_idx]

        return jsonify({
            "success": True,
            "data": {
                "list": paginated_files,
                "total": total,
                "paths": paths
            }
        })
        
    except Exception as e:
        logging.error(f">>> 获取文件列表时出错: {str(e)}")
        return jsonify({"success": False, "message": f"获取文件列表时出错: {str(e)}"})


# 预览重命名
@app.route("/preview_rename")
def preview_rename():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    
    # 获取请求参数
    folder_id = request.args.get("folder_id", "root")
    pattern = request.args.get("pattern", "")
    replace = request.args.get("replace", "")
    sequence_start = request.args.get("sequence_start", "")
    naming_mode = request.args.get("naming_mode", "regex")  # regex, sequence, episode
    include_folders = request.args.get("include_folders", "false") == "true"
    filterwords = request.args.get("filterwords", "")
    account_index = int(request.args.get("account_index", 0))  # 新增账号索引参数
    # 可选：仅处理指定文件（文件整理页选中项目时传入，逗号分隔的 fid）
    file_ids_param = request.args.get("file_ids", "").strip()
    selected_file_ids = {fid.strip() for fid in file_ids_param.split(",") if fid.strip()} if file_ids_param else None

    if not pattern:
        pattern = ".*"

    try:
        # 验证账号索引
        if account_index < 0 or account_index >= len(config_data["cookie"]):
            return jsonify({"success": False, "message": "账号索引无效"})

        # 初始化夸克网盘客户端
        account = Quark(config_data["cookie"][account_index], account_index)
        
        # 获取文件列表
        scoped = _validated_destination_request(request.args)
        if scoped:
            expected_fid = _directory_fid(account, scoped[2])
            if not expected_fid or (folder_id != "root" and str(folder_id) != str(expected_fid)):
                return jsonify({"success": False, "message": "获取任务的实际目录失败"})
            folder_id = expected_fid
        elif folder_id == "root":
            folder_id = "0"
        files = account.ls_dir(folder_id)
        if not isinstance(files, list):
            return jsonify({"success": False, "message": "获取文件列表失败"})
        
        # 使用高级过滤函数过滤文件
        filtered_files = advanced_filter_files(files, filterwords)

        # 若指定了选中项目，仅处理这些文件/文件夹
        if selected_file_ids is not None:
            filtered_files = [file for file in filtered_files if file.get("fid") in selected_file_ids]
        
        # 如果不包含文件夹，进一步过滤掉文件夹
        if not include_folders:
            filtered_files = [file for file in filtered_files if not file["dir"]]
        
        # 按不同命名模式处理
        preview_results = []
        
        if naming_mode == "sequence":
            # 顺序命名模式
            # 排序文件（按文件名或修改时间）
            filtered_files.sort(key=lambda x: sort_file_by_name(x["file_name"]))

            start_num, pad_width = parse_sequence_start(sequence_start)
            sequence = start_num - 1
            for file in filtered_files:
                sequence += 1
                new_name = build_sequence_naming_filename(
                    pattern, sequence, file["file_name"], pad_width
                )
                # 应用字幕命名规则
                new_name = apply_subtitle_naming_rule(new_name, config_data["task_settings"])
                preview_results.append({
                    "original_name": file["file_name"],
                    "new_name": new_name,
                    "file_id": file["fid"]
                })
                
        elif naming_mode == "episode":
            # 剧集命名模式
            # 获取用户补充的剧集模式（默认模式由后端内部提供，这里只处理用户补充）
            episode_patterns = []
            raw_patterns = config_data.get("episode_patterns", [])
            for p in raw_patterns:
                if isinstance(p, dict) and p.get("regex"):
                    episode_patterns.append(p)
                elif isinstance(p, str):
                    episode_patterns.append({"regex": p})
                
            
            # 应用高级过滤词过滤（filterwords 已在函数开头获取）
            if filterwords:
                # 使用高级过滤函数
                filtered_files = advanced_filter_files(filtered_files, filterwords)
                # 标记被过滤的文件
                for item in filtered_files:
                    if item not in filtered_files:
                        item["filtered"] = True
            
            # 处理未被过滤的文件
            for file in filtered_files:
                if not file["dir"] and not file.get("filtered"):  # 只处理未被过滤的非目录文件
                    # 从文件名中提取集号
                    episode_num = extract_episode_number(file["file_name"], episode_patterns=episode_patterns)

                    if episode_num is not None:
                        new_name = build_episode_naming_filename(
                            pattern, episode_num, file["file_name"]
                        )
                        # 应用字幕命名规则
                        new_name = apply_subtitle_naming_rule(new_name, config_data["task_settings"])
                        preview_results.append({
                            "original_name": file["file_name"],
                            "new_name": new_name,
                            "file_id": file["fid"]
                        })
                    else:
                        # 没有提取到集号，显示无法识别的提示
                        preview_results.append({
                            "original_name": file["file_name"],
                            "new_name": "× 无法识别剧集编号",
                            "file_id": file["fid"]
                        })
        else:
            # 正则命名模式
            for file in filtered_files:
                try:
                    # 应用正则表达式
                    if replace:
                        new_name = re.sub(pattern, replace, file["file_name"])
                        # 应用字幕命名规则
                        new_name = apply_subtitle_naming_rule(new_name, config_data["task_settings"])
                    else:
                        # 如果没有提供替换表达式，则检查是否匹配
                        if re.search(pattern, file["file_name"]):
                            new_name = file["file_name"]  # 匹配但不替换
                            # 应用字幕命名规则
                            new_name = apply_subtitle_naming_rule(new_name, config_data["task_settings"])
                        else:
                            new_name = ""  # 表示不匹配
                            
                    preview_results.append({
                        "original_name": file["file_name"],
                        "new_name": new_name if new_name != file["file_name"] else "",  # 如果没有改变，返回空表示不重命名
                        "file_id": file["fid"]
                    })
                except Exception as e:
                    # 正则表达式错误
                    preview_results.append({
                        "original_name": file["file_name"],
                        "new_name": "",  # 表示无法重命名
                        "file_id": file["fid"],
                        "error": str(e)
                    })
        
        return jsonify({
            "success": True, 
            "data": preview_results
        })
        
    except Exception as e:
        logging.error(f">>> 预览重命名时出错: {str(e)}")
        return jsonify({"success": False, "message": f"预览重命名时出错: {str(e)}"})


def _rename_records_in_directory(db, path, scoped, *, include_subpaths=False):
    records = db.get_records_by_save_path(path, include_subpaths=include_subpaths)
    expected_owner = scoped[1] if scoped else ""
    return [record for record in records if record["task_name"] == "rename"
            and (not record.get("task_save_path") or record["task_save_path"] == expected_owner)]


def _directory_files_by_id(account, path):
    fid = _directory_fid(account, path)
    files = account.ls_dir(fid) if fid else None
    if not isinstance(files, list):
        raise ValueError("无法读取任务的实际目录")
    return {str(item["fid"]): item for item in files}


# 批量重命名
@app.route("/batch_rename", methods=["POST"])
@_transfer_file_operation
def batch_rename():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    
    # 获取请求参数
    data = request.json
    files = data.get("files", [])
    account_index = int(data.get("account_index", 0))  # 新增账号索引参数

    if not files:
        return jsonify({"success": False, "message": "没有文件需要重命名"})

    try:
        # 验证账号索引
        if account_index < 0 or account_index >= len(config_data["cookie"]):
            return jsonify({"success": False, "message": "账号索引无效"})

        # 初始化夸克网盘客户端
        account = Quark(config_data["cookie"][account_index], account_index)
        
        # 批量重命名
        success_count = 0
        failed_files = []
        scoped = _validated_destination_request(data)
        save_path = scoped[2] if scoped else data.get("save_path", "")
        directory_files = _directory_files_by_id(account, save_path) if scoped else None
        batch_time = int(time.time() * 1000)  # 批次时间戳，确保同一批transfer_time一致
        for file_item in files:
            file_id = file_item.get("file_id")
            new_name = file_item.get("new_name")
            original_name = file_item.get("old_name") or ""
            if file_id and new_name:
                try:
                    if directory_files is not None:
                        item = directory_files.get(str(file_id))
                        if not item or item.get("file_name") != original_name:
                            raise ValueError("文件已变更，请重新预览")
                    result = account.rename(file_id, new_name)
                    if result.get("code") == 0:
                        success_count += 1
                        # 记录重命名
                        record_db.add_record(
                            task_name="rename",
                            original_name=original_name,
                            renamed_to=new_name,
                            file_size=0,
                            modify_date=int(time.time()),
                            file_id=file_id,
                            file_type="file",
                            save_path=save_path,
                            transfer_time=batch_time,
                            task_save_path=scoped[1] if scoped else "",
                        )
                    else:
                        failed_files.append({
                            "file_id": file_id,
                            "new_name": new_name,
                            "error": result.get("message", "未知错误")
                        })
                except Exception as e:
                    failed_files.append({
                        "file_id": file_id,
                        "new_name": new_name,
                        "error": str(e)
                    })
        
        # 如果有成功重命名的文件，触发SSE通知
        if success_count > 0:
            notify_calendar_changed('batch_rename_completed')
        
        return jsonify({
            "success": True, 
            "message": f"成功重命名 {success_count} 个文件，失败 {len(failed_files)} 个",
            "success_count": success_count,
            "failed_files": failed_files
        })
        
    except Exception as e:
        logging.error(f">>> 批量重命名时出错: {str(e)}")
        return jsonify({"success": False, "message": f"批量重命名时出错: {str(e)}"})


# 撤销重命名接口
@app.route("/undo_rename", methods=["POST"])
@_transfer_file_operation
def undo_rename():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    data = request.json
    save_path = data.get("save_path", "")
    account_index = int(data.get("account_index", 0))  # 新增账号索引参数

    if not save_path:
        return jsonify({"success": False, "message": "缺少目录参数"})

    try:
        # 验证账号索引
        if account_index < 0 or account_index >= len(config_data["cookie"]):
            return jsonify({"success": False, "message": "账号索引无效"})

        scoped = _validated_destination_request(data)
        account = Quark(config_data["cookie"][account_index], account_index)
        if scoped:
            save_path = scoped[2]
        directory_files = _directory_files_by_id(account, save_path) if scoped else None
        rename_records = _rename_records_in_directory(record_db, save_path, scoped)
        if not rename_records:
            return jsonify({"success": False, "message": "没有可撤销的重命名记录"})
        # 找到最近一批（transfer_time最大值）
        latest_time = max(r["transfer_time"] for r in rename_records)
        latest_batch = [r for r in rename_records if r["transfer_time"] == latest_time]
        success_count = 0
        failed_files = []
        deleted_ids = []
        for rec in latest_batch:
            file_id = rec["file_id"]
            old_name = rec["original_name"]
            try:
                if directory_files is not None:
                    item = directory_files.get(str(file_id))
                    if not item or item.get("file_name") != rec["renamed_to"]:
                        raise ValueError("文件已变更，无法撤销")
                result = account.rename(file_id, old_name)
                if result.get("code") == 0:
                    success_count += 1
                    deleted_ids.append(rec["id"])
                else:
                    failed_files.append({
                        "file_id": file_id,
                        "old_name": old_name,
                        "error": result.get("message", "未知错误")
                    })
            except Exception as e:
                failed_files.append({
                    "file_id": file_id,
                    "old_name": old_name,
                    "error": str(e)
                })
        # 撤销成功的，直接删除对应rename记录
        for rid in deleted_ids:
            record_db.delete_record(rid)
        return jsonify({
            "success": True,
            "message": f"成功撤销 {success_count} 个文件重命名，失败 {len(failed_files)} 个",
            "success_count": success_count,
            "failed_files": failed_files
        })
    except Exception as e:
        logging.error(f">>> 撤销重命名时出错: {str(e)}")
        return jsonify({"success": False, "message": f"撤销重命名时出错: {str(e)}"})


@app.route("/api/has_rename_record")
def has_rename_record():
    if not is_login():
        return jsonify({"success": False, "has_rename": False, "message": "未登录"})
    try:
        scoped = _validated_destination_request(request.args)
        path = scoped[2] if scoped else request.args.get("save_path", "")
        db = RecordDB()
        try:
            return jsonify({"has_rename": bool(_rename_records_in_directory(db, path, scoped))})
        finally:
            db.close()
    except ValueError as exc:
        return jsonify({"success": False, "has_rename": False, "message": str(exc)})


# 手动同步任务配置与数据库绑定关系
@app.route("/api/calendar/sync_task_config", methods=["POST"])
def sync_task_config_api():
    """手动触发任务配置与数据库绑定关系的同步"""
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    
    try:
        success = sync_task_config_with_database_bindings()
        if success:
            return jsonify({"success": True, "message": "同步完成"})
        else:
            return jsonify({"success": False, "message": "没有需要同步的数据"})
    except Exception as e:
        return jsonify({"success": False, "message": f"同步失败: {str(e)}"})

# 手动同步内容类型数据
# 清除任务列表缓存（在数据更新时调用）
def clear_calendar_tasks_cache():
    """清除任务列表缓存，强制下次请求重新加载数据"""
    global _calendar_tasks_cache
    with _calendar_tasks_cache_lock:
        _calendar_tasks_cache.clear()

# 追剧日历剧集数据缓存机制
_calendar_episodes_cache = {}
_calendar_episodes_cache_lock = Lock()
_calendar_episodes_cache_ttl = 30  # 缓存30秒

def clear_calendar_episodes_cache():
    """清除剧集数据缓存，强制下次请求重新加载数据"""
    global _calendar_episodes_cache
    with _calendar_episodes_cache_lock:
        _calendar_episodes_cache.clear()

def clear_all_calendar_cache():
    """清除所有追剧日历相关缓存（任务列表和剧集数据）"""
    clear_calendar_tasks_cache()
    clear_calendar_episodes_cache()

@app.route("/api/calendar/sync_content_type", methods=["POST"])
def sync_content_type_api():
    """手动触发内容类型数据同步"""
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    
    try:
        success = sync_content_type_between_config_and_database()
        if success:
            # 数据变更时清除缓存，确保前端能获取最新数据
            try:
                notify_calendar_changed('edit_metadata')
            except Exception:
                pass
            return jsonify({"success": True, "message": "内容类型同步完成"})
        else:
            return jsonify({"success": False, "message": "没有需要同步的内容类型数据"})
    except Exception as e:
        return jsonify({"success": False, "message": f"内容类型同步失败: {str(e)}"})

# 追剧日历API路由 - 缓存机制
_calendar_tasks_cache = {}
_calendar_tasks_cache_lock = Lock()
_calendar_tasks_cache_ttl = 30  # 缓存30秒
_last_sync_time = 0
_sync_interval = 300  # 同步操作每5分钟执行一次

@app.route("/api/calendar/tasks")
def get_calendar_tasks():
    """获取追剧日历任务信息（优化版：添加缓存和减少同步频率）"""
    global _calendar_tasks_cache, _last_sync_time
    
    try:
        # 已匹配任务如果名称或路径里有季号，先改回该季，避免海报继续显示节目最新季。
        try:
            if reconcile_task_seasons():
                clear_calendar_tasks_cache()
        except Exception as season_error:
            logging.debug(f"纠正任务季号失败: {season_error}")

        # 一次性迁移历史版本把电影任务降级为 other 的配置。放在缓存检查前，
        # 避免用户需要手动编辑并保存任务才能看到修复结果。
        legacy_movie_tasks = any(
            is_movie_task(task)
            and (
                task.get('content_type') != 'movie'
                or ((task.get('calendar_info') or {}).get('extracted') or {}).get('content_type') != 'movie'
            )
            for task in (config_data.get('tasklist', []) or [])
        )
        if legacy_movie_tasks:
            # 请求线程不做全量 TMDB 补全（会阻塞几十秒），交给后台延后执行
            schedule_calendar_info_ensure('legacy_movie_tasks')

        # 检查缓存是否有效
        current_time = time.time()
        cache_key = 'tasks_data'
        
        with _calendar_tasks_cache_lock:
            # 检查缓存是否存在且未过期
            if cache_key in _calendar_tasks_cache:
                cache_data, cache_time = _calendar_tasks_cache[cache_key]
                if current_time - cache_time < _calendar_tasks_cache_ttl:
                    # 缓存有效，直接返回
                    return jsonify(cache_data)
        
        # 获取任务列表
        tasks = config_data.get('tasklist', [])
        
        # 获取任务的最近转存文件信息
        db = RecordDB()
        cursor = db.conn.cursor()
        
        # 获取每个配置任务自己的最新转存文件；保存路径优先，任务名只作为唯一任务回退。
        task_latest_files = {}
        same_name_counts = {}
        for task in tasks or []:
            name = _task_name(task)
            if name:
                same_name_counts[name] = same_name_counts.get(name, 0) + 1
        for task in tasks or []:
            task_name = _task_name(task)
            latest_time, best_file = _latest_transfer_for_task(
                cursor, task, same_name_counts.get(task_name, 1)
            )
            if latest_time and best_file:
                file_name_without_ext = os.path.splitext(best_file)[0]
                processed_name = process_season_episode_info(file_name_without_ext, task_name)
                save_path = normalize_save_path(task.get('savepath') or task.get('save_path') or '')
                if save_path:
                    task_latest_files[save_path] = processed_name
                # 唯一任务保留旧名称键，兼容旧版调用方。
                if same_name_counts.get(task_name, 1) == 1:
                    task_latest_files[task_name] = processed_name
        
        db.close()
        
        extractor = TaskExtractor()
        tasks_info = extractor.extract_all_tasks_info(tasks, task_latest_files)
        
        # 优化：减少同步操作频率，只在必要时执行（每5分钟最多执行一次）
        # 这样可以避免每次请求都执行耗时的同步操作
        should_sync = (current_time - _last_sync_time) >= _sync_interval
        
        if should_sync:
            try:
                # 首先同步数据库绑定关系到任务配置，如果数据有变更，清除缓存确保前端获取最新数据
                bindings_changed = sync_task_config_with_database_bindings()
                
                # 同步内容类型数据，如果数据有变更，清除缓存确保前端获取最新数据
                content_type_changed = sync_content_type_between_config_and_database()
                
                # 如果任何同步操作修改了数据，清除缓存确保前端获取最新数据
                if bindings_changed or content_type_changed:
                    try:
                        notify_calendar_changed('edit_metadata')
                    except Exception:
                        pass
                
                _last_sync_time = current_time
            except Exception as sync_error:
                # 同步失败不影响数据返回，只记录日志
                logging.debug(f"同步操作失败（不影响数据返回）: {sync_error}")
        
        # 基于 tmdb 绑定补充"实际匹配结果"（show 名称/年份/本地海报）
        try:
            from app.sdk.db import CalendarDB
            cal_db = CalendarDB()
            enriched = []
            # 计算有效“最新季”：若第一集未定档或在未来，则回退到已播季
            def determine_effective_latest_season(tmdb_id, fallback_latest):
                try:
                    cur = cal_db.conn.cursor()
                    cur.execute("""
                        SELECT season_number,
                               MIN(
                                   COALESCE(
                                       NULLIF(air_date_local, ''),
                                       NULLIF(air_date, '')
                                   )
                               ) as first_air
                        FROM episodes
                        WHERE tmdb_id=?
                        GROUP BY season_number
                        ORDER BY season_number DESC
                    """, (int(tmdb_id),))
                    rows = cur.fetchall() or []
                    from datetime import datetime as _dt
                    today = _dt.utcnow().strftime('%Y-%m-%d')
                    for sn, first_air in rows:
                        try:
                            if not sn:
                                continue
                            fa = (first_air or '').strip()
                            if not fa:
                                # 无首播日期视为未定档季，跳过
                                continue
                            if fa > today:
                                # 首集在未来，视为未开播季，跳过
                                continue
                            return int(sn)
                        except Exception:
                            continue
                except Exception:
                    pass
                try:
                    if fallback_latest and int(fallback_latest) > 0:
                        return int(fallback_latest)
                except Exception:
                    pass
                return None

            def assign_task_season(task_view, config_task, show_row):
                """展示季号以任务为准，不用节目表里唯一的最新季。"""
                try:
                    effective = None
                    show_id = None
                    fallback_latest = None
                    if isinstance(show_row, dict):
                        show_id = show_row.get('tmdb_id')
                        fallback_latest = show_row.get('latest_season_number')
                    if show_id:
                        effective = determine_effective_latest_season(show_id, fallback_latest)
                    if isinstance(config_task, dict):
                        source = config_task
                    else:
                        source = {
                            'taskname': task_view.get('task_name') or '',
                            'task_name': task_view.get('task_name') or '',
                            'savepath': task_view.get('save_path') or '',
                            'replace': task_view.get('replace') or '',
                        }
                    season = display_season_for_task(source, effective)
                    if season:
                        task_view['matched_latest_season_number'] = int(season)
                except Exception:
                    pass

            raw_by_index = {}
            raw_by_name = {}
            for idx, raw_task in enumerate(tasks or []):
                raw_by_index[idx] = raw_task
                raw_name = (raw_task.get('taskname') or raw_task.get('task_name') or '').strip()
                if raw_name and raw_name not in raw_by_name:
                    raw_by_name[raw_name] = raw_task

            for t in tasks_info:
                # 1) 同名任务必须按配置索引对齐，任务名只能作缺索引时的回退。
                task_name = (t.get('task_name') or '').strip()
                raw = None
                try:
                    task_index = t.get('task_index')
                    if task_index is not None and str(task_index).strip() != '':
                        raw = raw_by_index.get(int(task_index))
                except (TypeError, ValueError):
                    raw = None
                if raw is None:
                    raw = raw_by_name.get(task_name)
                cal = (raw or {}).get('calendar_info') or {}
                match = cal.get('match') or {}
                tmdb_id = match.get('tmdb_id') or (cal.get('tmdb_id') if isinstance(cal, dict) else None)

                task_name = t.get('task_name', '').strip()
                matched_show = None
                
                # 优先通过任务的 TMDB 匹配结果查找节目
                if tmdb_id:
                    try:
                        show = cal_db.get_show(int(tmdb_id)) or {}
                        if show:
                            matched_show = show
                    except Exception:
                        pass

                # 2) 如果找到匹配的节目，检查是否需要建立绑定关系
                if matched_show:
                    # 检查任务是否已经绑定到该节目，避免重复绑定
                    bound_tasks = cal_db.get_bound_tasks_for_show(matched_show['tmdb_id'])
                    # 清理空格，确保比较准确
                    bound_tasks_clean = [task.strip() for task in bound_tasks if task.strip()]
                    needs_binding = task_name not in bound_tasks_clean
                                        
                    if needs_binding:
                        # 建立任务与节目的绑定关系，同时设置内容类型
                        task_content_type = t.get('content_type', '')
                        cal_db.bind_task_and_content_type(matched_show['tmdb_id'], task_name, task_content_type)
                    
                    t['match_tmdb_id'] = matched_show['tmdb_id']
                    t['matched_show_name'] = matched_show['name']
                    t['matched_year'] = matched_show['year']
                    t['matched_poster_local_path'] = matched_show['poster_local_path']
                    assign_task_season(t, raw, matched_show)
                    # 从数据库获取实际的内容类型（如果已设置）
                    db_content_type = cal_db.get_show_content_type(matched_show['tmdb_id'])
                    t['matched_content_type'] = db_content_type if db_content_type else t.get('content_type', '')
                    # 优先保持任务配置中的类型；仅当任务未设置任何类型时，回退为数据库类型
                    extracted_ct = ((t.get('calendar_info') or {}).get('extracted') or {}).get('content_type')
                    config_ct = extracted_ct or t.get('content_type')
                    if not (config_ct and str(config_ct).strip()):
                        if t.get('matched_content_type'):
                            t['content_type'] = t['matched_content_type']
                    # 从数据库获取 local_air_time 和 air_date_offset 并添加到 calendar_info 中供前端读取
                    try:
                        schedule = cal_db.get_show_air_schedule(int(matched_show.get('tmdb_id'))) or {}
                        local_air_time = schedule.get('local_air_time') or ''
                        air_date_offset = schedule.get('air_date_offset') or 0
                        if not t.get('calendar_info'):
                            t['calendar_info'] = {}
                        t['calendar_info']['local_air_time'] = local_air_time
                        t['calendar_info']['air_date_offset'] = air_date_offset
                    except Exception:
                        pass
                else:
                    # 如果任务配置中没有 TMDB 匹配结果，按任务名精确查找已绑定的节目
                    try:
                        bound_show = cal_db.get_show_by_task_name(task_name) if task_name else None
                        if bound_show:
                            t['match_tmdb_id'] = bound_show.get('tmdb_id')
                            t['matched_show_name'] = bound_show.get('name') or ''
                            t['matched_year'] = bound_show.get('year') or ''
                            t['matched_poster_local_path'] = bound_show.get('poster_local_path') or ''
                            # 查询完整信息以提供任务自己的季数
                            try:
                                full_show = cal_db.get_show(int(bound_show.get('tmdb_id')))
                                if full_show:
                                    assign_task_season(t, raw, full_show)
                                    # 从完整信息中获取 local_air_time 和 air_date_offset
                                    schedule = cal_db.get_show_air_schedule(int(bound_show.get('tmdb_id'))) or {}
                                    local_air_time = schedule.get('local_air_time') or ''
                                    air_date_offset = schedule.get('air_date_offset') or 0
                                    if not t.get('calendar_info'):
                                        t['calendar_info'] = {}
                                    t['calendar_info']['local_air_time'] = local_air_time
                                    t['calendar_info']['air_date_offset'] = air_date_offset
                            except Exception:
                                pass
                            # 从数据库获取实际的内容类型（如果已设置）
                            db_content_type = cal_db.get_show_content_type(bound_show.get('tmdb_id'))
                            t['matched_content_type'] = db_content_type if db_content_type else t.get('content_type', '')
                            # 优先任务配置类型；仅在未配置类型时用数据库类型
                            extracted_ct = ((t.get('calendar_info') or {}).get('extracted') or {}).get('content_type')
                            config_ct = extracted_ct or t.get('content_type')
                            if not (config_ct and str(config_ct).strip()):
                                if t.get('matched_content_type'):
                                    t['content_type'] = t['matched_content_type']
                            
                        else:
                            t['match_tmdb_id'] = None
                            t['matched_show_name'] = ''
                            t['matched_year'] = ''
                            t['matched_poster_local_path'] = ''
                            t['matched_content_type'] = t.get('content_type', '')
                    except Exception:
                        t['match_tmdb_id'] = None
                        t['matched_show_name'] = ''
                        t['matched_year'] = ''
                        t['matched_poster_local_path'] = ''
                        t['matched_content_type'] = t.get('content_type', '')
                if not t.get('matched_latest_season_number'):
                    assign_task_season(t, raw, None)
                enriched.append(t)
            tasks_info = enriched
        except Exception as _e:
            # 若补充失败，不影响主流程
            pass

        # 构建返回数据
        result_data = {
            'success': True,
            'data': {
                # 返回全部任务（包括未匹配/未提取剧名的），用于内容管理页显示
                'tasks': enrich_tasks_with_calendar_meta(tasks_info),
                'content_types': extractor.get_content_types_with_content([t for t in tasks_info if t.get('show_name')])
            }
        }
        
        # 更新缓存
        with _calendar_tasks_cache_lock:
            _calendar_tasks_cache[cache_key] = (result_data, current_time)
        
        return jsonify(result_data)
    except Exception as e:
        # 如果出错，尝试返回缓存数据（如果有）
        with _calendar_tasks_cache_lock:
            if cache_key in _calendar_tasks_cache:
                cache_data, _ = _calendar_tasks_cache[cache_key]
                logging.warning(f'获取追剧日历任务信息失败，返回缓存数据: {str(e)}')
                return jsonify(cache_data)
        
        # 没有缓存，返回错误
        return jsonify({
            'success': False,
            'message': f'获取追剧日历任务信息失败: {str(e)}',
            'data': {'tasks': [], 'content_types': []}
        })

@app.route("/api/calendar/episodes")
def get_calendar_episodes():
    """获取指定日期范围的剧集播出信息"""
    try:
        
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        content_type = request.args.get('content_type', '')
        show_name = request.args.get('show_name', '')
        
        if not start_date or not end_date:
            return jsonify({
                'success': False,
                'message': '请提供开始和结束日期',
                'data': {'episodes': []}
            })
        
        # 获取TMDB配置
        tmdb_api_key = config_data.get('tmdb_api_key', '')
        if not tmdb_api_key:
            return jsonify({
                'success': False,
                'message': 'TMDB API未配置',
                'data': {'episodes': []}
            })
        
        # 获取任务信息
        tasks = config_data.get('tasklist', [])
        extractor = TaskExtractor()
        tasks_info = extractor.extract_all_tasks_info(tasks, {})
        
        # 过滤任务
        if content_type:
            tasks_info = [task for task in tasks_info if task['content_type'] == content_type]
        if show_name:
            tasks_info = [task for task in tasks_info if show_name.lower() in task['show_name'].lower()]
        
        # 获取剧集信息
        poster_language = get_poster_language_setting()
        tmdb_service = TMDBService(tmdb_api_key, poster_language)
        all_episodes = []
        
        for task_info in tasks_info:
            if task_info['show_name'] and task_info['year']:
                show_data = tmdb_service.search_and_get_episodes(
                    task_info['show_name'], 
                    task_info['year']
                )
                if show_data:
                    # 获取剧集的海报信息
                    show_poster_path = show_data['show_info'].get('poster_path', '')
                    
                    # 过滤日期范围内的剧集
                    for episode in show_data['episodes']:
                        # 确保episode有air_date字段
                        if episode.get('air_date') and start_date <= episode['air_date'] <= end_date:
                            episode['task_info'] = {
                                'task_name': task_info['task_name'],
                                'content_type': task_info['content_type'],
                                'progress': task_info
                            }
                            # 添加海报路径信息
                            episode['poster_path'] = show_poster_path
                            all_episodes.append(episode)
        
        # 按播出日期排序
        all_episodes.sort(key=lambda x: x.get('air_date', ''))
        
        return jsonify({
            'success': True,
            'data': {
                'episodes': all_episodes,
                'total': len(all_episodes)
            }
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'message': f'获取剧集播出信息失败: {str(e)}',
            'data': {'episodes': [], 'total': 0}
        })


# 初始化：为任务写入 shows/seasons，下载海报本地化
def process_new_tasks_async():
    """异步处理新任务的元数据匹配和海报下载，不阻塞前端响应"""
    try:
        tmdb_api_key = config_data.get('tmdb_api_key', '')
        if not tmdb_api_key:
            return

        poster_language = get_poster_language_setting()
        tmdb_service = TMDBService(tmdb_api_key, poster_language)
        cal_db = CalendarDB()

        tasks = config_data.get('tasklist', [])
        # 收集需要处理的任务
        tasks_to_process = []
        for task in tasks:
            # 只处理没有完整元数据的任务
            cal = (task or {}).get('calendar_info') or {}
            match = cal.get('match') or {}
            tmdb_id = match.get('tmdb_id')
            
            # 如果已经有完整的元数据，跳过
            if tmdb_id and match.get('matched_show_name'):
                continue
                
            tasks_to_process.append(task)

        # 如果没有需要处理的任务，直接返回
        if not tasks_to_process:
            return

        # 并行处理任务
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            futures = []
            for task in tasks_to_process:
                future = executor.submit(process_single_task_async, task, tmdb_service, cal_db)
                futures.append(future)
            
            # 等待所有任务完成
            for future in concurrent.futures.as_completed(futures):
                try:
                    future.result()
                except Exception as e:
                    logging.warning(f"处理任务失败: {e}")

    except Exception as e:
        logging.warning(f"异步处理新任务失败: {e}")


def process_movie_task_async(task, tmdb_service, cal_db) -> bool:
    """匹配并缓存电影任务的元数据。

    日历数据库原先只存储电视节目。电影在此以一个虚拟的单项季/集表示，
    使任务列表、海报视图和自动执行的完成度都使用同一套数据源。
    """
    try:
        task = task or {}
        task_name = task.get('taskname') or task.get('task_name') or ''
        cal = task.get('calendar_info') or {}
        extracted = cal.get('extracted') or {}
        match = cal.get('match') or {}

        info = TaskExtractor().extract_show_info_from_path(task.get('savepath', ''))
        show_name = extracted.get('show_name') or info.get('show_name') or task_name
        year = extracted.get('year') or info.get('year') or ''
        if not show_name:
            return False

        # 电影类型在任务和 extracted 两处同时保存，避免后续同步逻辑再次把它回退为 other。
        task['content_type'] = 'movie'
        extracted.update({
            'show_name': show_name,
            'year': year,
            'content_type': 'movie',
        })
        cal['extracted'] = extracted

        tmdb_id = match.get('tmdb_id')
        details = None
        try:
            if tmdb_id:
                details = tmdb_service.get_movie_details(int(tmdb_id)) or None
        except Exception:
            tmdb_id = None

        if not details:
            results = tmdb_service.search_movie_all(show_name, year or None)
            if not results and year:
                results = tmdb_service.search_movie_all(show_name, None)
            if not results:
                # 搜索失败不再篡改电影类型，用户仍可在后续刷新或手动编辑中重试。
                task['calendar_info'] = cal
                return False

            selected = None
            if year:
                for candidate in results:
                    if (candidate.get('release_date') or '')[:4] == str(year) and candidate.get('id'):
                        selected = candidate
                        break
            if selected is None:
                selected = next((candidate for candidate in results if candidate.get('id')), None)
            if not selected:
                task['calendar_info'] = cal
                return False

            tmdb_id = int(selected['id'])
            details = tmdb_service.get_movie_details(tmdb_id) or selected

        tmdb_id = int(tmdb_id)
        release_date = (details.get('release_date') or '')[:10]
        movie_name = tmdb_service.get_chinese_movie_title_with_fallback(tmdb_id, show_name)
        if release_date:
            status = '已上映' if release_date <= datetime.now().strftime('%Y-%m-%d') else '待上映'
        else:
            status = '电影'

        existing_show = cal_db.get_show(tmdb_id) or {}
        existing_poster_path = existing_show.get('poster_local_path', '')
        is_custom_poster = bool(existing_show.get('is_custom_poster', 0))
        poster_path = tmdb_service.get_poster_path_with_language(tmdb_id, 'movie')
        poster_local_path = existing_poster_path
        if poster_path:
            poster_local_path = download_poster_local(
                poster_path,
                tmdb_id,
                existing_poster_path,
                is_custom_poster,
            ) or existing_poster_path

        cal_db.upsert_show(
            tmdb_id,
            movie_name,
            release_date[:4],
            status,
            poster_local_path,
            1,
            0,
            existing_show.get('bound_task_names', ''),
            'movie',
            int(is_custom_poster),
        )
        cal_db.upsert_season(tmdb_id, 1, 1, f'/movie/{tmdb_id}', '电影')
        cal_db.upsert_episode(
            tmdb_id=tmdb_id,
            season_number=1,
            episode_number=1,
            name=movie_name,
            overview=details.get('overview') or '',
            air_date=release_date,
            runtime=details.get('runtime'),
            ep_type='movie',
            updated_at=int(time.time()),
        )
        if release_date:
            cal_db.update_episode_air_date_local(tmdb_id, 1, 1, release_date)

        cal['match'] = {
            'matched_show_name': movie_name,
            'matched_year': release_date[:4],
            'tmdb_id': tmdb_id,
            'media_type': 'movie',
            'latest_season_number': 1,
            'latest_season_fetch_url': f'/movie/{tmdb_id}',
        }
        task['calendar_info'] = cal
        task['matched_latest_season_number'] = 1
        if task_name:
            cal_db.bind_task_and_content_type(tmdb_id, task_name, 'movie')
            recompute_task_metrics_and_notify(task_name)

        # process_new_tasks_async 在配置落盘后异步运行，电影匹配结果需要主动保存。
        try:
            Config.write_json(CONFIG_PATH, config_data)
        except Exception as e:
            logging.warning(f"保存电影元数据失败: task={task_name}, err={e}")
        try:
            clear_calendar_tasks_cache()
            notify_calendar_changed('edit_metadata')
        except Exception:
            pass
        return True
    except Exception as e:
        logging.warning(f"处理电影元数据失败: task={task.get('taskname', '')}, err={e}")
        return False


def process_single_task_async(task, tmdb_service, cal_db):
    """处理单个任务的元数据匹配和海报下载"""
    try:
        if is_movie_task(task):
            return process_movie_task_async(task, tmdb_service, cal_db)

        cal = (task or {}).get('calendar_info') or {}
        match = cal.get('match') or {}
        extracted = cal.get('extracted') or {}
        tmdb_id = match.get('tmdb_id')
        
        # 如果还没有提取信息，先提取
        if not extracted.get('show_name'):
            extractor = TaskExtractor()
            task_name = task.get('taskname') or task.get('task_name') or ''
            save_path = task.get('savepath', '')
            info = extractor.extract_show_info_from_path(save_path)
            # 优先使用任务已有的 content_type（从创建位置判定），如果没有则使用从保存路径判定的类型
            existing_content_type = task.get('content_type') or extracted.get('content_type') or info.get('type', 'other')
            # 剧名兜底：保存路径可能只有季目录（如 末日地堡/Season 03），
            # extract_show_info_from_path 已跳过季目录段；若仍提取为空，
            # 回退到任务名（任务名通常就是明确的剧名）。
            path_show_name = info.get('show_name', '') or ''
            task_show_name = extractor.extract_show_name_from_taskname(task_name) or ''
            extracted = {
                'show_name': path_show_name or task_show_name or task_name,
                'year': info.get('year', ''),
                'content_type': existing_content_type,
            }
            cal['extracted'] = extracted
            task['calendar_info'] = cal

        # 如果还没有 TMDB 匹配，进行匹配
        if not tmdb_id and extracted.get('show_name'):
            try:
                show_name = extracted.get('show_name', '')
                year = extracted.get('year') or None
                search_result = None
                
                # 优先级匹配逻辑：先尝试精准匹配（名称+年份），无结果时再按名称匹配
                if year:
                    # 第一步：尝试精准匹配（名称+年份）
                    search_results = tmdb_service.search_tv_show_all(show_name, year)
                    if search_results:
                        # 从结果中找到年份完全匹配的
                        for result in search_results:
                            result_year = None
                            first_air_date = result.get('first_air_date', '')
                            if first_air_date:
                                try:
                                    result_year = first_air_date[:4] if len(first_air_date) >= 4 else None
                                except Exception:
                                    pass
                            
                            if result_year == year and result.get('id'):
                                search_result = result
                                logging.debug(f"TMDB 匹配成功: 任务名称={task.get('taskname', '')}, 节目名称={show_name}, 年份={year}")
                                break
                
                # 第二步：如果精准匹配没有结果，尝试仅名称匹配
                if not search_result:
                    search_results = tmdb_service.search_tv_show_all(show_name, None)
                    if search_results:
                        # 如果有年份信息，选择年份最接近的结果
                        if year:
                            try:
                                target_year = int(year)
                                best_match = None
                                min_year_diff = float('inf')
                                
                                for result in search_results:
                                    if not result.get('id'):
                                        continue
                                    result_year = None
                                    first_air_date = result.get('first_air_date', '')
                                    if first_air_date:
                                        try:
                                            result_year = int(first_air_date[:4]) if len(first_air_date) >= 4 else None
                                        except Exception:
                                            pass
                                    
                                    if result_year:
                                        year_diff = abs(result_year - target_year)
                                        if year_diff < min_year_diff:
                                            min_year_diff = year_diff
                                            best_match = result
                                
                                if best_match:
                                    search_result = best_match
                                    matched_year = best_match.get('first_air_date', '')[:4] if best_match.get('first_air_date') else '未知'
                                    logging.debug(f"TMDB 匹配成功（年份不一致）: 任务名称={task.get('taskname', '')}, 节目名称={show_name}, 期望年份={year}, 匹配年份={matched_year}, 年份差异={min_year_diff}")
                            except (ValueError, TypeError) as e:
                                # 年份解析失败，使用第一个结果
                                search_result = search_results[0] if search_results else None
                                logging.debug(f"TMDB 匹配成功（年份解析失败）: 任务名称={task.get('taskname', '')}, 节目名称={show_name}, 错误={e}")
                        else:
                            # 没有年份信息，直接使用第一个结果
                            search_result = search_results[0] if search_results else None
                            logging.debug(f"TMDB 匹配成功（无年份信息）: 任务名称={task.get('taskname', '')}, 节目名称={show_name}")
                
                # 如果找到了匹配结果，继续处理
                if search_result and search_result.get('id'):
                    tmdb_id = search_result['id']
                    details = tmdb_service.get_tv_show_details(tmdb_id) or {}
                    seasons = details.get('seasons', [])
                    latest_season_number = chosen_season_number(task, seasons)

                    chinese_title = tmdb_service.get_chinese_title_with_fallback(tmdb_id, extracted.get('show_name', ''))
                    
                    cal['match'] = {
                        'matched_show_name': chinese_title,
                        'matched_year': (details.get('first_air_date') or '')[:4],
                        'tmdb_id': tmdb_id,
                        'latest_season_number': latest_season_number,
                        'latest_season_fetch_url': f"/tv/{tmdb_id}/season/{latest_season_number}",
                    }
                    task['calendar_info'] = cal
                    
                    # 立即通知前端元数据匹配完成
                    try:
                        notify_calendar_changed('edit_metadata')
                    except Exception:
                        pass
                else:
                    # 没有找到任何匹配结果，尝试备用逻辑：从任务名称中提取剧名进行匹配
                    task_name = task.get('taskname') or task.get('task_name') or ''
                    task_name_extracted = None
                    if task_name:
                        extractor = TaskExtractor()
                        task_name_extracted = extractor.extract_show_name_from_taskname(task_name)
                    
                    # 如果从任务名称提取到了不同的剧名，再次尝试 TMDB 匹配
                    if task_name_extracted and task_name_extracted != show_name and task_name_extracted.strip():
                        logging.debug(f"尝试备用匹配逻辑 - 任务名称: {task_name}, 从任务名称提取的剧名: {task_name_extracted}, 原保存路径提取的剧名: {show_name}")
                        backup_show_name = task_name_extracted
                        backup_year = year  # 复用保存路径提取的年份
                        backup_search_result = None
                        
                        # 优先级匹配逻辑：先尝试精准匹配（名称+年份），无结果时再按名称匹配
                        if backup_year:
                            # 第一步：尝试精准匹配（名称+年份）
                            backup_search_results = tmdb_service.search_tv_show_all(backup_show_name, backup_year)
                            if backup_search_results:
                                # 从结果中找到年份完全匹配的
                                for result in backup_search_results:
                                    result_year = None
                                    first_air_date = result.get('first_air_date', '')
                                    if first_air_date:
                                        try:
                                            result_year = first_air_date[:4] if len(first_air_date) >= 4 else None
                                        except Exception:
                                            pass
                                    
                                    if result_year == backup_year and result.get('id'):
                                        backup_search_result = result
                                        logging.debug(f"TMDB 备用匹配成功（从任务名称）: 任务名称={task_name}, 节目名称={backup_show_name}, 年份={backup_year}")
                                        break
                        
                        # 第二步：如果精准匹配没有结果，尝试仅名称匹配
                        if not backup_search_result:
                            backup_search_results = tmdb_service.search_tv_show_all(backup_show_name, None)
                            if backup_search_results:
                                # 如果有年份信息，选择年份最接近的结果
                                if backup_year:
                                    try:
                                        target_year = int(backup_year)
                                        best_match = None
                                        min_year_diff = float('inf')
                                        
                                        for result in backup_search_results:
                                            if not result.get('id'):
                                                continue
                                            result_year = None
                                            first_air_date = result.get('first_air_date', '')
                                            if first_air_date:
                                                try:
                                                    result_year = int(first_air_date[:4]) if len(first_air_date) >= 4 else None
                                                except Exception:
                                                    pass
                                            
                                            if result_year:
                                                year_diff = abs(result_year - target_year)
                                                if year_diff < min_year_diff:
                                                    min_year_diff = year_diff
                                                    best_match = result
                                        
                                        if best_match:
                                            backup_search_result = best_match
                                            matched_year = best_match.get('first_air_date', '')[:4] if best_match.get('first_air_date') else '未知'
                                            logging.debug(f"TMDB 备用匹配成功（从任务名称，年份不一致）: 任务名称={task_name}, 节目名称={backup_show_name}, 期望年份={backup_year}, 匹配年份={matched_year}, 年份差异={min_year_diff}")
                                    except (ValueError, TypeError) as e:
                                        # 年份解析失败，使用第一个结果
                                        backup_search_result = backup_search_results[0] if backup_search_results else None
                                        logging.debug(f"TMDB 备用匹配成功（从任务名称，年份解析失败）: 任务名称={task_name}, 节目名称={backup_show_name}, 错误={e}")
                                else:
                                    # 没有年份信息，直接使用第一个结果
                                    backup_search_result = backup_search_results[0] if backup_search_results else None
                                    logging.debug(f"TMDB 备用匹配成功（从任务名称，无年份信息）: 任务名称={task_name}, 节目名称={backup_show_name}")
                        
                        # 如果备用匹配找到了结果，使用备用匹配的结果并执行处理逻辑
                        if backup_search_result and backup_search_result.get('id'):
                            search_result = backup_search_result
                            show_name = backup_show_name  # 更新为从任务名称提取的剧名
                            
                            # 执行处理逻辑（复用第6150-6198行的逻辑）
                            tmdb_id = search_result['id']
                            details = tmdb_service.get_tv_show_details(tmdb_id) or {}
                            seasons = details.get('seasons', [])
                            latest_season_number = chosen_season_number(task, seasons)

                            # 更新 extracted 字典，使用从任务名称提取的剧名，保留原有的 content_type
                            extracted['show_name'] = show_name
                            # 保留原有的 content_type（从创建位置判定），如果不存在或是 'other' 则从任务配置中获取
                            current_content_type = extracted.get('content_type', '')
                            if not current_content_type or current_content_type == 'other':
                                # 优先使用任务配置中的 content_type（从创建位置判定）
                                task_content_type = task.get('content_type')
                                if task_content_type:
                                    extracted['content_type'] = task_content_type
                                elif not current_content_type:
                                    # 如果任务配置中也没有，保持 'other'
                                    extracted['content_type'] = 'other'
                            cal['extracted'] = extracted

                            chinese_title = tmdb_service.get_chinese_title_with_fallback(tmdb_id, show_name)
                            
                            cal['match'] = {
                                'matched_show_name': chinese_title,
                                'matched_year': (details.get('first_air_date') or '')[:4],
                                'tmdb_id': tmdb_id,
                                'latest_season_number': latest_season_number,
                                'latest_season_fetch_url': f"/tv/{tmdb_id}/season/{latest_season_number}",
                            }
                            task['calendar_info'] = cal
                            
                            # 立即通知前端元数据匹配完成
                            try:
                                notify_calendar_changed('edit_metadata')
                            except Exception:
                                pass
                        else:
                            # 备用匹配也失败
                            year_info = f", 年份={year}" if year else ""
                            logging.warning(f"TMDB 匹配失败（包括备用匹配） - 任务名称: {task_name}, 保存路径提取的节目名称: {show_name}{year_info}, 任务名称提取的节目名称: {task_name_extracted}, 失败原因: TMDB 搜索无结果，可能节目名称不匹配或 TMDB 中不存在该节目")
                    else:
                        # 没有从任务名称提取到不同的剧名，或者提取的剧名与保存路径提取的相同
                        year_info = f", 年份={year}" if year else ""
                        logging.warning(f"TMDB 匹配失败 - 任务名称: {task.get('taskname', '')}, 搜索的节目名称: {show_name}{year_info}, 失败原因: TMDB 搜索无结果，可能节目名称不匹配或 TMDB 中不存在该节目")
                        
            except Exception as e:
                # 捕获异常并输出详细的失败原因
                task_name = task.get('taskname') or task.get('task_name') or ''
                show_name = extracted.get('show_name', '')
                year = extracted.get('year') or None
                year_info = f", 年份={year}" if year else ""
                import traceback
                error_detail = str(e)
                error_type = type(e).__name__
                # 获取异常堆栈信息的前几行，用于诊断
                tb_lines = traceback.format_exc().split('\n')
                tb_summary = '; '.join([line.strip() for line in tb_lines[:3] if line.strip()][:2])
                logging.warning(f"TMDB 匹配失败 - 任务名称: {task_name}, 搜索的节目名称: {show_name}{year_info}, 失败原因: 异常类型={error_type}, 错误信息={error_detail}, 堆栈摘要={tb_summary}")

        # 如果启用了 TMDB 服务但最终仍未匹配到任何节目，则将类型矫正为 other
        # 这里仅在本次流程中始终没有获得 tmdb_id 时生效，不影响已匹配成功的任务
        # 但如果用户手动设置了类型（user_manual_content_type），则保留用户设置，不进行自动矫正
        if tmdb_service and not tmdb_id and extracted.get('show_name'):
            # 检查是否为用户手动设置的类型
            user_manual_content_type = cal.get('user_manual_content_type', False)
            # 请求失败（网络/密钥/限流）不等于「TMDB 没有这个条目」，不能据此改写类型。
            if not user_manual_content_type and not _tmdb_request_failed(tmdb_service):
                try:
                    # 矫正 extracted 中的类型
                    extracted['content_type'] = 'other'
                    cal['extracted'] = extracted
                    # 同步任务自身的类型，避免任务列表类型筛选出现误差
                    task['content_type'] = 'other'
                    task['calendar_info'] = cal
                    
                    # 保存配置并清除缓存，确保前端能获取到最新的类型信息
                    global config_data
                    Config.write_json(CONFIG_PATH, config_data)
                    clear_calendar_tasks_cache()
                    # 通知前端更新
                    try:
                        notify_calendar_changed('edit_metadata')
                    except Exception:
                        pass
                except Exception:
                    # 类型矫正失败不影响主流程
                    pass

        # 如果现在有 TMDB ID，下载海报并更新数据库，并在可能的情况下同步 Trakt 播出时间信息
        if tmdb_id:
            try:
                # 重新获取更新后的match信息
                updated_match = cal.get('match') or {}
                logging.debug(f"process_single_task_async - 更新后的match信息: {updated_match}")
                details = tmdb_service.get_tv_show_details(tmdb_id) or {}
                name = tmdb_service.get_chinese_title_with_fallback(tmdb_id, extracted.get('show_name', ''))
                first_air = (details.get('first_air_date') or '')[:4]

                # 从影视发现搜索结果直接创建的任务已经有准确的 TMDB ID，
                # 但尚无节目名称和目标季。此处补全，避免默认错误地固定到第一季。
                latest_season_number = updated_match.get('latest_season_number')
                if not updated_match.get('matched_show_name') or not latest_season_number:
                    latest_season_number = chosen_season_number(task, details.get('seasons') or [])

                    updated_match.update({
                        'matched_show_name': name,
                        'matched_year': first_air,
                        'tmdb_id': tmdb_id,
                        'media_type': updated_match.get('media_type') or 'tv',
                        'latest_season_number': latest_season_number,
                        'latest_season_fetch_url': f'/tv/{tmdb_id}/season/{latest_season_number}',
                    })
                    cal['match'] = updated_match
                    task['calendar_info'] = cal
                    try:
                        Config.write_json(CONFIG_PATH, config_data)
                    except Exception as save_error:
                        logging.warning(f"保存已选 TMDB 元数据失败: task={task.get('taskname', '')}, err={save_error}")

                raw_status = (details.get('status') or '')
                # shows.status 存 TMDB 原始状态：本季终/播出中是「按季+按天」的派生结论，
                # 快照进库会随数据源补集失真（如本季总集数 6→10 后仍显示本季终），
                # 读取时按真实季的 finale 标记与已播/总集数实时判定
                status = raw_status
                # 使用海报语言设置获取海报路径
                poster_path = tmdb_service.get_poster_path_with_language(int(tmdb_id)) if tmdb_service else (details.get('poster_path') or '')
                latest_season_number = latest_season_number or 1
                logging.debug(f"process_single_task_async - 最终使用的季数: {latest_season_number}")

                # 获取现有的绑定关系和内容类型，避免被覆盖
                existing_show = cal_db.get_show(int(tmdb_id))
                existing_bound_tasks = existing_show.get('bound_task_names', '') if existing_show else ''
                existing_content_type = existing_show.get('content_type', '') if existing_show else ''
                existing_poster_path = existing_show.get('poster_local_path', '') if existing_show else ''
                is_custom_poster = bool(existing_show.get('is_custom_poster', 0)) if existing_show else False
                
                poster_local_path = ''
                if poster_path:
                    poster_local_path = download_poster_local(poster_path, int(tmdb_id), existing_poster_path, is_custom_poster)
                cal_db.upsert_show(int(tmdb_id), name, first_air, status, poster_local_path, int(show_season_for_upsert(tmdb_id, latest_season_number)), 0, existing_bound_tasks, existing_content_type)
                
                # 如果海报路径发生变化，触发孤立文件清理
                if poster_local_path and poster_local_path != existing_poster_path:
                    try:
                        cleanup_orphaned_posters()
                    except Exception as e:
                        logging.warning(f"清理孤立海报失败: {e}")
                
                # 更新 seasons 表
                refresh_url = f"/tv/{tmdb_id}/season/{latest_season_number}"
                # 处理季名称
                season_name_raw = ''
                try:
                    for s in (details.get('seasons') or []):
                        if int(s.get('season_number') or 0) == int(latest_season_number):
                            season_name_raw = s.get('name') or ''
                            break
                except Exception:
                    season_name_raw = ''
                try:
                    from sdk.tmdb_service import TMDBService as _T
                    season_name_processed = tmdb_service.process_season_name(season_name_raw) if isinstance(tmdb_service, _T) else season_name_raw
                except Exception:
                    season_name_processed = season_name_raw
                cal_db.upsert_season(
                    int(tmdb_id),
                    int(latest_season_number),
                    details_of_season_episode_count(tmdb_service, tmdb_id, latest_season_number),
                    refresh_url,
                    season_name_processed
                )

                # 立即拉取最新一季的所有集并写入本地，保证前端可立即读取
                try:
                    season = tmdb_service.get_tv_show_episodes(int(tmdb_id), int(latest_season_number)) or {}
                    episodes = season.get('episodes', []) or []
                    # 根因修复：清理本地该季中 TMDB 不存在的多余集
                    try:
                        valid_eps = []
                        for _ep in episodes:
                            try:
                                n = int(_ep.get('episode_number') or 0)
                                if n > 0:
                                    valid_eps.append(n)
                            except Exception:
                                pass
                        cal_db.prune_season_episodes_not_in(int(tmdb_id), int(latest_season_number), valid_eps)
                    except Exception:
                        pass
                    from time import time as _now
                    now_ts = int(_now())
                    for ep in episodes:
                        cal_db.upsert_episode(
                            tmdb_id=int(tmdb_id),
                            season_number=int(latest_season_number),
                            episode_number=int(ep.get('episode_number') or 0),
                            name=ep.get('name') or '',
                            overview=ep.get('overview') or '',
                            air_date=ep.get('air_date') or '',
                            runtime=ep.get('runtime'),
                            ep_type=(ep.get('episode_type') or ep.get('type')),
                            updated_at=now_ts,
                        )

                    # 使用 Trakt 同步节目级播出时间（如已配置 Client ID）
                    try:
                        trakt_cfg = config_data.get("trakt", {}) if isinstance(config_data, dict) else {}
                        client_id = (trakt_cfg.get("client_id") or "").strip()
                        if client_id:
                            local_tz = config_data.get("local_timezone", "Asia/Shanghai")
                            tsvc = TraktService(client_id=client_id)
                            if tsvc.is_configured():
                                logging.debug(f"开始同步 Trakt 播出时间 tmdb_id={tmdb_id}")
                                show_info = tsvc.get_show_by_tmdb_id(int(tmdb_id))
                                if show_info and show_info.get("trakt_id"):
                                    trakt_id = show_info.get("trakt_id")
                                    logging.debug(f"找到 Trakt 节目 tmdb_id={tmdb_id}, trakt_id={trakt_id}")
                                    # 1) 节目级播出时间 -> 本地时区 HH:MM，写入 shows.local_air_time
                                    airtime = tsvc.get_show_airtime(trakt_id)
                                    if airtime and airtime.get("aired_time") and airtime.get("timezone"):
                                        local_air_time = tsvc.convert_show_airtime_to_local(
                                            airtime.get("aired_time"), airtime.get("timezone"), local_tz
                                        ) or airtime.get("aired_time")
                                        logging.debug(f"获取到播出时间 tmdb_id={tmdb_id}, aired_time={airtime.get('aired_time')}, timezone={airtime.get('timezone')}, local_air_time={local_air_time}")
                                        try:
                                            from sdk.db import CalendarDB as _CalDB
                                            _CalDB().update_show_air_schedule(
                                                int(tmdb_id),
                                                local_air_time=local_air_time or "",
                                                air_time_source=airtime.get("aired_time") or "",
                                                air_timezone=airtime.get("timezone") or "",
                                            )
                                            clear_air_schedule_cache()  # 播出时间已变更，失效缓存
                                            logging.debug(f"成功写入播出时间到数据库 tmdb_id={tmdb_id}")
                                        except Exception as _db_err:
                                            logging.warning(f"写入播出时间到数据库失败 tmdb_id={tmdb_id}: {_db_err}")
                                    else:
                                        logging.warning(f"未获取到完整的播出时间信息 tmdb_id={tmdb_id}, airtime={airtime}")
                                else:
                                    logging.debug(f"未找到 Trakt 节目映射 tmdb_id={tmdb_id}, show_info={show_info}")
                            else:
                                logging.debug(f"TraktService 未配置 tmdb_id={tmdb_id}")
                        else:
                            logging.debug(f"Trakt Client ID 未配置，跳过同步 tmdb_id={tmdb_id}")
                    except Exception as _te_outer:
                        logging.warning(f"同步 Trakt 播出时间失败 tmdb_id={tmdb_id}: {_te_outer}")
                        import traceback
                        logging.debug(f"异常堆栈: {traceback.format_exc()}")
                    
                    # 2) 如果有 Trakt 的源时间/时区，计算每集的本地播出日期并更新 air_date_local
                    update_episodes_air_date_local(cal_db, int(tmdb_id), int(latest_season_number), episodes)
                except Exception as _e:
                    logging.warning(f"写入剧集失败 tmdb_id={tmdb_id}: {_e}")
                
                # 绑定任务到节目
                task_final_name = task.get('taskname') or task.get('task_name') or ''
                ct = extracted.get('content_type', '')
                try:
                    cal_db.bind_task_and_content_type(tmdb_id, task_final_name, ct)
                except Exception as e:
                    logging.warning(f"绑定任务失败: {e}")
                
                # 立即通知前端海报下载完成
                try:
                    notify_calendar_changed('edit_metadata')
                except Exception:
                    pass
                    
            except Exception as e:
                logging.warning(f"处理任务海报失败: task={task.get('taskname', '')}, err={e}")

    except Exception as e:
        logging.warning(f"处理单个任务失败: task={task.get('taskname', '')}, err={e}")


def do_calendar_bootstrap() -> tuple:
    """内部方法：执行日历初始化。返回 (success: bool, message: str)"""
    try:
        # 显式初始化：全量刷新（忽略冷却期与预算）
        ensure_calendar_info_for_tasks(force=True)

        tmdb_api_key = config_data.get('tmdb_api_key', '')
        if not tmdb_api_key:
            return False, 'TMDB API未配置'

        poster_language = get_poster_language_setting()
        tmdb_service = TMDBService(tmdb_api_key, poster_language)
        cal_db = CalendarDB()

        tasks = config_data.get('tasklist', [])
        any_written = False
        for task in tasks:
            cal = (task or {}).get('calendar_info') or {}
            match = cal.get('match') or {}
            extracted = cal.get('extracted') or {}
            tmdb_id = match.get('tmdb_id')
            if not tmdb_id:
                continue

            # ensure_calendar_info_for_tasks 已为电影建立单项元数据，不能再用 TV
            # 接口覆盖为同 ID 的电视剧数据。
            if is_movie_task(task):
                any_written = True
                continue

            details = tmdb_service.get_tv_show_details(tmdb_id) or {}
            # 使用新的方法获取中文标题，支持从别名中获取中国地区的别名
            name = tmdb_service.get_chinese_title_with_fallback(tmdb_id, extracted.get('show_name', ''))
            first_air = (details.get('first_air_date') or '')[:4]
            # 将原始状态转换为本地化中文，且对 returning_series 场景做本季终/播出中判断
            raw_status = (details.get('status') or '')
            # shows.status 存 TMDB 原始状态，本季终/播出中由读取侧按真实季实时判定
            status = raw_status
            # 使用海报语言设置获取海报路径
            poster_path = tmdb_service.get_poster_path_with_language(int(tmdb_id)) if tmdb_service else (details.get('poster_path') or '')
            latest_season_number = match.get('latest_season_number') or 1

            # 获取现有的绑定关系和内容类型，避免被覆盖
            existing_show = cal_db.get_show(int(tmdb_id))
            existing_bound_tasks = existing_show.get('bound_task_names', '') if existing_show else ''
            existing_content_type = existing_show.get('content_type', '') if existing_show else ''
            existing_poster_path = existing_show.get('poster_local_path', '') if existing_show else ''
            is_custom_poster = bool(existing_show.get('is_custom_poster', 0)) if existing_show else False
            
            poster_local_path = ''
            if poster_path:
                poster_local_path = download_poster_local(poster_path, int(tmdb_id), existing_poster_path, is_custom_poster)
            cal_db.upsert_show(int(tmdb_id), name, first_air, status, poster_local_path, int(show_season_for_upsert(tmdb_id, latest_season_number)), 0, existing_bound_tasks, existing_content_type)
            refresh_url = f"/tv/{tmdb_id}/season/{latest_season_number}"
            # 处理季名称
            season_name_raw = ''
            try:
                for s in (details.get('seasons') or []):
                    if int(s.get('season_number') or 0) == int(latest_season_number):
                        season_name_raw = s.get('name') or ''
                        break
            except Exception:
                season_name_raw = ''
            try:
                from sdk.tmdb_service import TMDBService as _T
                season_name_processed = tmdb_service.process_season_name(season_name_raw) if isinstance(tmdb_service, _T) else season_name_raw
            except Exception:
                season_name_processed = season_name_raw
            cal_db.upsert_season(
                int(tmdb_id),
                int(latest_season_number),
                details_of_season_episode_count(tmdb_service, tmdb_id, latest_season_number),
                refresh_url,
                season_name_processed
            )

            # 立即拉取最新一季的所有集并写入本地，保证前端可立即读取
            try:
                season = tmdb_service.get_tv_show_episodes(int(tmdb_id), int(latest_season_number)) or {}
                episodes = season.get('episodes', []) or []
                # 根因修复：清理本地该季中 TMDB 不存在的多余集
                try:
                    valid_eps = []
                    for _ep in episodes:
                        try:
                            n = int(_ep.get('episode_number') or 0)
                            if n > 0:
                                valid_eps.append(n)
                        except Exception:
                            pass
                    cal_db.prune_season_episodes_not_in(int(tmdb_id), int(latest_season_number), valid_eps)
                except Exception:
                    pass
                from time import time as _now
                now_ts = int(_now())
                for ep in episodes:
                    cal_db.upsert_episode(
                        tmdb_id=int(tmdb_id),
                        season_number=int(latest_season_number),
                        episode_number=int(ep.get('episode_number') or 0),
                        name=ep.get('name') or '',
                        overview=ep.get('overview') or '',
                        air_date=ep.get('air_date') or '',
                        runtime=ep.get('runtime'),
                        ep_type=(ep.get('episode_type') or ep.get('type')),
                        updated_at=now_ts,
                    )
                # 如果有 Trakt 的源时间/时区，计算每集的本地播出日期并更新 air_date_local
                update_episodes_air_date_local(cal_db, int(tmdb_id), int(latest_season_number), episodes)
                any_written = True
            except Exception as _e:
                logging.warning(f"bootstrap 写入剧集失败 tmdb_id={tmdb_id}: {_e}")
        try:
            if any_written:
                notify_calendar_changed('bootstrap')
        except Exception:
            pass
        return True, 'OK'
    except Exception as e:
        return False, f'bootstrap失败: {str(e)}'


@app.route("/api/calendar/bootstrap", methods=["POST"])
def calendar_bootstrap():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    success, msg = do_calendar_bootstrap()
    return jsonify({"success": success, "message": msg})


def details_of_season_episode_count(tmdb_service: TMDBService, tmdb_id: int, season_number: int) -> int:
    try:
        season = tmdb_service.get_tv_show_episodes(tmdb_id, season_number) or {}
        return len(season.get('episodes', []) or [])
    except Exception:
        return 0


def update_episodes_air_date_local(cal_db: CalendarDB, tmdb_id: int, season_number: int, episodes: list):
    """
    辅助函数：如果有 Trakt 的源时间/时区，计算每集的本地播出日期并更新 air_date_local
    如果用户手动设置了 air_date_offset，优先使用该偏移值而不是重新计算
    
    Args:
        cal_db: CalendarDB 实例
        tmdb_id: 节目 TMDB ID
        season_number: 季号
        episodes: 集列表（包含 air_date 字段）
    """
    try:
        # 从 shows 表读取 Trakt 的源时间/时区和用户手动设置的偏移值
        show = cal_db.get_show(int(tmdb_id))
        if not show:
            return
        air_time_source = show.get('air_time_source') or ''
        air_timezone = show.get('air_timezone') or ''
        # 获取用户手动设置的日期偏移值（如果存在）
        schedule = cal_db.get_show_air_schedule(int(tmdb_id)) or {}
        manual_air_date_offset = schedule.get('air_date_offset')
        # 获取是否手动设置的标记（只有用户在 WebUI 编辑元数据页面修改并保存后才为 True）
        air_date_offset_manually_set = schedule.get('air_date_offset_manually_set', False)
        
        # 重要：判断是否应该自动计算 air_date_offset
        # 判断标准：
        # 1. 默认 is_manually_set 为 False
        # 2. 只有当 air_date_offset_manually_set 为 True 时（用户在 WebUI 编辑元数据页面修改并保存过），才认为是手动设置的
        # 3. 这样初始化时即使 air_date_offset 是 0，也会自动计算正确的偏移值
        is_manually_set = bool(air_date_offset_manually_set)
        
        # 如果 manual_air_date_offset 是 None，设置为 0 用于计算
        if manual_air_date_offset is None:
            manual_air_date_offset = 0
        
        # 如果用户手动设置了偏移值（且没有时区信息），直接使用偏移值计算
        if not air_time_source or not air_timezone:
            if is_manually_set:
                # 用户手动设置了偏移值，使用偏移值计算 air_date_local
                for ep in episodes:
                    ep_air_date = ep.get('air_date') or ''
                    ep_number = ep.get('episode_number') or 0
                    if not ep_number:
                        continue
                    if ep_air_date:
                        try:
                            from datetime import datetime as _dt, timedelta as _td
                            src_date = _dt.strptime(ep_air_date, '%Y-%m-%d').date()
                            adjusted_date = src_date + _td(days=manual_air_date_offset)
                            cal_db.update_episode_air_date_local(
                                int(tmdb_id),
                                int(season_number),
                                int(ep_number),
                                adjusted_date.strftime('%Y-%m-%d')
                            )
                        except Exception as _e_sync:
                            logging.debug(f"使用手动偏移值更新 air_date_local 失败 tmdb_id={tmdb_id}, season={season_number}, ep={ep_number}: {_e_sync}")
                    else:
                        # 如果 air_date 为空，清空 air_date_local
                        try:
                            cal_db.update_episode_air_date_local(
                                int(tmdb_id),
                                int(season_number),
                                int(ep_number),
                                ''
                            )
                        except Exception as _e_clear:
                            logging.debug(f"清空 air_date_local 失败 tmdb_id={tmdb_id}, season={season_number}, ep={ep_number}: {_e_clear}")
                return
            else:
                # 没有时区信息且没有手动偏移值，将 air_date_local 设置为与 air_date 相同的值
                for ep in episodes:
                    ep_air_date = ep.get('air_date') or ''
                    ep_number = ep.get('episode_number') or 0
                    if not ep_number:
                        continue
                    if ep_air_date:
                        try:
                            cal_db.update_episode_air_date_local(
                                int(tmdb_id),
                                int(season_number),
                                int(ep_number),
                                ep_air_date
                            )
                        except Exception as _e_sync:
                            logging.debug(f"同步 air_date 到 air_date_local 失败 tmdb_id={tmdb_id}, season={season_number}, ep={ep_number}: {_e_sync}")
                    else:
                        # 如果 air_date 为空，清空 air_date_local
                        try:
                            cal_db.update_episode_air_date_local(
                                int(tmdb_id),
                                int(season_number),
                                int(ep_number),
                                ''
                            )
                        except Exception as _e_clear:
                            logging.debug(f"清空 air_date_local 失败 tmdb_id={tmdb_id}, season={season_number}, ep={ep_number}: {_e_clear}")
                return
        
        # 获取本地时区配置
        local_tz = config_data.get("local_timezone", "Asia/Shanghai")
        
        try:
            from zoneinfo import ZoneInfo as _ZoneInfo
            from datetime import datetime as _dt, time as _dtime, timedelta as _td
            date_offset = None  # 用于存储计算出的日期偏移
            for ep in episodes:
                ep_air_date = ep.get('air_date') or ''
                ep_number = ep.get('episode_number') or 0
                if not ep_number:
                    continue
                if ep_air_date:
                    try:
                        # 解析 TMDB air_date 作为源时区日期
                        src_date = _dt.strptime(ep_air_date, '%Y-%m-%d').date()
                        
                        # 如果用户手动设置了偏移值（包括手动设置为0），优先使用手动偏移值
                        if is_manually_set:
                            adjusted_date = src_date + _td(days=manual_air_date_offset)
                            air_date_local = adjusted_date.strftime('%Y-%m-%d')
                            date_offset = manual_air_date_offset
                        else:
                            # 否则通过时区转换计算
                            # 解析源时区时间
                            hh, mm = [int(x) for x in air_time_source.split(':')]
                            src_time = _dtime(hour=hh, minute=mm)
                            # 组合成源时区 datetime
                            src_dt = _dt.combine(src_date, src_time)
                            src_dt = src_dt.replace(tzinfo=_ZoneInfo(air_timezone))
                            # 转换到本地时区
                            local_dt = src_dt.astimezone(_ZoneInfo(local_tz))
                            air_date_local = local_dt.strftime('%Y-%m-%d')
                            # 计算日期偏移（如果还未计算）
                            if date_offset is None:
                                local_date = _dt.strptime(air_date_local, '%Y-%m-%d').date()
                                date_offset = (local_date - src_date).days
                        
                        # 更新数据库
                        cal_db.update_episode_air_date_local(
                            int(tmdb_id),
                            int(season_number),
                            int(ep_number),
                            air_date_local
                        )
                    except Exception as _e_local:
                        logging.debug(f"计算本地播出日期失败 tmdb_id={tmdb_id}, season={season_number}, ep={ep_number}: {_e_local}")
                else:
                    # 如果 air_date 为空，清空 air_date_local
                    try:
                        cal_db.update_episode_air_date_local(
                            int(tmdb_id),
                            int(season_number),
                            int(ep_number),
                            ''
                        )
                    except Exception as _e_clear:
                        logging.debug(f"清空 air_date_local 失败 tmdb_id={tmdb_id}, season={season_number}, ep={ep_number}: {_e_clear}")
            
            # 如果计算出了日期偏移且用户没有手动设置，存储到数据库
            # 这里的 date_offset 是通过时区转换计算出的偏移值（例如：美东周日 21:00 -> 北京时间周一 10:00，偏移 +1）
            if date_offset is not None and not is_manually_set:
                try:
                    cal_db.update_show_air_schedule(
                        int(tmdb_id),
                        air_date_offset=date_offset
                    )
                    clear_air_schedule_cache()  # 播出时间已变更，失效缓存
                except Exception as _offset_err:
                    logging.debug(f"存储日期偏移失败 tmdb_id={tmdb_id}: {_offset_err}")
        except Exception as _e_batch:
            logging.debug(f"批量更新本地播出日期失败 tmdb_id={tmdb_id}, season={season_number}: {_e_batch}")
    except Exception as _e:
        logging.debug(f"更新本地播出日期失败 tmdb_id={tmdb_id}: {_e}")


def sync_trakt_airtime_for_all_shows():
    """为所有已有节目同步一次 Trakt 播出时间（首次配置 Client ID 时使用）"""
    try:
        trakt_cfg = config_data.get("trakt", {}) if isinstance(config_data, dict) else {}
        client_id = (trakt_cfg.get("client_id") or "").strip()
        if not client_id:
            logging.debug("Trakt Client ID 未配置，跳过全量播出时间同步")
            return
        local_tz = config_data.get("local_timezone", "Asia/Shanghai")
        tsvc = TraktService(client_id=client_id)
        if not tsvc.is_configured():
            logging.debug("TraktService 未配置，跳过全量播出时间同步")
            return

        cal_db = CalendarDB()
        shows = cal_db.get_all_shows() or []
        if not shows:
            logging.debug("当前无节目可同步 Trakt 播出时间")
            return

        total = len(shows)
        synced = 0
        for show in shows:
            if show.get('content_type') == 'movie':
                continue
            tmdb_id = show.get("tmdb_id")
            if tmdb_id is None or tmdb_id == "":
                continue
            try:
                tmdb_id_int = int(tmdb_id)
            except Exception:
                continue

            try:
                show_info = tsvc.get_show_by_tmdb_id(tmdb_id_int)
                if not show_info or not show_info.get("trakt_id"):
                    logging.debug(f"未找到 Trakt 节目映射 tmdb_id={tmdb_id_int}")
                    continue
                trakt_id = show_info.get("trakt_id")
                airtime = tsvc.get_show_airtime(trakt_id)
                if not airtime or not airtime.get("aired_time") or not airtime.get("timezone"):
                    logging.debug(f"Trakt 未返回播出时间 tmdb_id={tmdb_id_int}")
                    continue

                local_air_time = tsvc.convert_show_airtime_to_local(
                    airtime.get("aired_time"), airtime.get("timezone"), local_tz
                ) or airtime.get("aired_time")

                cal_db.update_show_air_schedule(
                    tmdb_id_int,
                    local_air_time=local_air_time or "",
                    air_time_source=airtime.get("aired_time") or "",
                    air_timezone=airtime.get("timezone") or "",
                )
                clear_air_schedule_cache()  # 播出时间已变更，失效缓存

                # 同步已有集的本地播出日期
                try:
                    cursor = cal_db.conn.cursor()
                    cursor.execute(
                        "SELECT season_number, episode_number, air_date FROM episodes WHERE tmdb_id=?",
                        (tmdb_id_int,),
                    )
                    rows = cursor.fetchall()
                    episodes_by_season = {}
                    for season_number, ep_number, air_date in rows:
                        episodes_by_season.setdefault(season_number, []).append(
                            {"episode_number": ep_number, "air_date": air_date}
                        )
                    for season_number, eps in episodes_by_season.items():
                        update_episodes_air_date_local(cal_db, tmdb_id_int, int(season_number), eps)
                except Exception as _ep_err:
                    logging.debug(f"同步本地播出日期失败 tmdb_id={tmdb_id_int}: {_ep_err}")

                synced += 1
            except Exception as _single_err:
                logging.debug(f"同步单个节目 Trakt 播出时间失败 tmdb_id={tmdb_id_int}: {_single_err}")

        if synced > 0:
            try:
                notify_calendar_changed('trakt_airtime_synced')
            except Exception:
                pass
            try:
                _trigger_airtime_reschedule('trakt_airtime_synced')
            except Exception:
                pass
            # 首次全量同步后立即重算播出/转存进度并热更新
            try:
                recompute_all_seasons_aired_daily()
            except Exception as _recalc_err:
                logging.debug(f"Trakt 全量同步后重算进度失败: {_recalc_err}")

        logging.info(f"Trakt 播出时间全量同步完成，成功 {synced}/{total}")
    except Exception as e:
        logging.warning(f"Trakt 播出时间全量同步失败: {e}")


def get_poster_language_setting():
    """获取海报语言设置"""
    return config_data.get('poster_language', 'zh-CN')

def clear_all_posters():
    """清空所有海报文件"""
    try:
        import shutil
        if os.path.exists(CACHE_IMAGES_DIR):
            shutil.rmtree(CACHE_IMAGES_DIR)
            os.makedirs(CACHE_IMAGES_DIR, exist_ok=True)
        return True
    except Exception as e:
        logging.error(f"清空海报文件失败: {e}")
        return False

def cleanup_orphaned_posters():
    """清理孤立的旧海报文件（不在数据库中的海报文件）"""
    try:
        from app.sdk.db import CalendarDB
        cal_db = CalendarDB()
        
        # 获取数据库中所有正在使用的海报路径
        shows = cal_db.get_all_shows()
        used_posters = set()
        for show in shows:
            poster_path = show.get('poster_local_path', '')
            if poster_path and poster_path.startswith('/cache/images/'):
                poster_name = poster_path.replace('/cache/images/', '')
                used_posters.add(poster_name)
        
        # 扫描缓存目录中的所有文件
        if os.path.exists(CACHE_IMAGES_DIR):
            orphaned_files = []
            for filename in os.listdir(CACHE_IMAGES_DIR):
                if filename not in used_posters:
                    file_path = os.path.join(CACHE_IMAGES_DIR, filename)
                    if os.path.isfile(file_path):
                        orphaned_files.append(file_path)
            
            # 删除孤立文件
            deleted_count = 0
            for file_path in orphaned_files:
                try:
                    os.remove(file_path)
                    deleted_count += 1
                except Exception as e:
                    logging.warning(f"删除孤立海报文件失败: {e}")
            
            # 只在删除了文件时才输出日志
            if deleted_count > 0:
                logging.info(f"海报清理完成，删除了 {deleted_count} 个孤立文件")
            return deleted_count > 0
        
        return False
    except Exception as e:
        logging.error(f"清理孤立海报失败: {e}")
        return False

def redownload_all_posters():
    """重新下载所有海报"""
    try:
        from app.sdk.db import CalendarDB
        cal_db = CalendarDB()
        
        # 获取所有节目
        shows = cal_db.get_all_shows()
        if not shows:
            return True
            
        tmdb_api_key = config_data.get('tmdb_api_key', '')
        if not tmdb_api_key:
            logging.warning("TMDB API未配置，无法重新下载海报")
            return False
            
        poster_language = get_poster_language_setting()
        tmdb_service = TMDBService(tmdb_api_key, poster_language)
        
        success_count = 0

        for show in shows:
            try:
                tmdb_id = show.get('tmdb_id')
                if not tmdb_id:
                    continue
                    
                # 获取新的海报路径
                new_poster_path = tmdb_service.get_poster_path_with_language(
                    int(tmdb_id),
                    'movie' if show.get('content_type') == 'movie' else 'tv',
                )
                if new_poster_path:
                    # 获取现有海报信息
                    existing_poster_path = show.get('poster_local_path', '')
                    is_custom_poster = bool(show.get('is_custom_poster', 0))
                    # 下载新海报
                    poster_local_path = download_poster_local(new_poster_path, int(tmdb_id), existing_poster_path, is_custom_poster)
                    if poster_local_path:
                        # 更新数据库中的海报路径
                        cal_db.update_show_poster(int(tmdb_id), poster_local_path)
                        success_count += 1
                        # 通知前端该节目海报已更新
                        try:
                            notify_calendar_changed(f'poster_updated:{int(tmdb_id)}')
                        except Exception:
                            pass
                        
            except Exception as e:
                logging.error(f"重新下载海报失败 (TMDB ID: {show.get('tmdb_id')}): {e}")
                continue
                
        # 重新下载完成后，清理孤立的旧海报文件
        try:
            cleanup_orphaned_posters()
        except Exception as e:
            logging.warning(f"清理孤立海报失败: {e}")
        
        return success_count > 0
        
    except Exception as e:
        logging.error(f"重新下载所有海报失败: {e}")
        return False

def download_poster_local(poster_path: str, tmdb_id: int = None, existing_poster_path: str = None, is_custom_poster: bool = False) -> str:
    """下载 TMDB 海报到本地 static/cache/images 下，等比缩放为宽400px，返回相对路径。
    
    Args:
        poster_path: TMDB海报路径
        tmdb_id: TMDB ID，用于检查自定义海报标记
        existing_poster_path: 现有的海报路径，用于检查是否需要更新
        is_custom_poster: 是否为自定义海报标记
    """
    try:
        if not poster_path:
            return ''
            
        folder = CACHE_IMAGES_DIR
        # 基于 poster_path 生成文件名
        safe_name = poster_path.strip('/').replace('/', '_') or 'poster.jpg'
        file_path = os.path.join(folder, safe_name)
        
        # 检查文件是否已存在，如果存在则直接返回路径
        if os.path.exists(file_path):
            return f"/cache/images/{safe_name}"
        
        # 如果提供了现有海报路径，检查是否需要更新
        if existing_poster_path and tmdb_id is not None:
            existing_file_name = existing_poster_path.replace('/cache/images/', '')
            new_file_name = safe_name
            
            # 如果文件名不同，说明TMDB海报有变更
            if existing_file_name != new_file_name:
                # 检查是否有自定义海报标记
                if is_custom_poster:
                    return existing_poster_path
                else:
                    # 删除旧文件
                    try:
                        old_file_path = os.path.join(folder, existing_file_name)
                        if os.path.exists(old_file_path):
                            os.remove(old_file_path)
                    except Exception as e:
                        logging.warning(f"删除旧海报文件失败: {e}")
        
        # 文件不存在，需要下载
        base = "https://image.tmdb.org/t/p/w400"
        url = f"{base}{poster_path}"
        r = requests.get(url, timeout=10)
        if r.status_code != 200:
            return ''
            
        # 确保目录存在
        os.makedirs(folder, exist_ok=True)
        
        with open(file_path, 'wb') as f:
            f.write(r.content)
        # 返回用于前端引用的相对路径（通过 /cache/images 暴露）
        return f"/cache/images/{safe_name}"
    except Exception:
        return ''


def download_custom_poster(poster_url: str, tmdb_id: int, target_safe_name: str = None) -> str:
    """下载自定义海报到本地，尽量覆盖原有海报文件名，返回相对路径。

    注意：不引入任何额外依赖，不进行等比缩放。如需缩放应在容器具备工具时再扩展。
    """
    try:
        if not poster_url or not tmdb_id:
            return ''

        folder = CACHE_IMAGES_DIR
        # 目标文件名：若提供则使用现有文件名覆盖；否则根据内容类型/URL推断扩展名
        default_ext = 'jpg'
        safe_name = (target_safe_name or '').strip()
        if not safe_name:
            # 尝试从 URL 推断扩展名
            guessed_ext = None
            try:
                from urllib.parse import urlparse
                path = urlparse(poster_url).path
                base = os.path.basename(path)
                if '.' in base:
                    guessed_ext = base.split('.')[-1].lower()
            except Exception:
                guessed_ext = None
            ext = guessed_ext or default_ext
            # 简单标准化
            if ext in ('jpeg',):
                ext = 'jpg'
            safe_name = f"poster_{tmdb_id}.{ext}"
        file_path = os.path.join(folder, safe_name)

        # 确保目录存在
        os.makedirs(folder, exist_ok=True)

        # 处理 file:// 前缀
        if poster_url.lower().startswith('file://'):
            poster_url = poster_url[7:]

        # 处理本地文件路径
        if poster_url.startswith('/') or poster_url.startswith('./'):
            # 本地文件路径
            if os.path.exists(poster_url):
                # 若提供了目标名但其扩展名与源文件明显不符（例如源为 .avif），则改用基于 tmdb_id 的标准文件名并匹配扩展
                try:
                    src_ext = os.path.splitext(poster_url)[1].lower().lstrip('.')
                except Exception:
                    src_ext = ''
                if src_ext in ('jpeg',):
                    src_ext = 'jpg'
                if src_ext in ('jpg', 'png', 'webp', 'avif'):
                    target_ext = os.path.splitext(safe_name)[1].lower().lstrip('.') if '.' in safe_name else ''
                    if target_ext != src_ext:
                        safe_name = f"poster_{tmdb_id}.{src_ext or default_ext}"
                        file_path = os.path.join(folder, safe_name)
                import shutil
                shutil.copy2(poster_url, file_path)
                return f"/cache/images/{safe_name}"
            else:
                logging.warning(f"本地海报文件不存在: {poster_url}")
                return ''
        else:
            # 网络URL
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
            }
            r = requests.get(poster_url, timeout=15, headers=headers)
            if r.status_code != 200:
                logging.warning(f"下载自定义海报失败: {poster_url}, 状态码: {r.status_code}")
                return ''

            # 检查内容类型是否为图片（无法严格判断扩展名，这里仅基于响应头）
            content_type = (r.headers.get('content-type') or '').lower()
            if not any(img_type in content_type for img_type in ['image/jpeg', 'image/jpg', 'image/png', 'image/webp', 'image/avif']):
                logging.warning(f"自定义海报URL不是有效的图片格式: {poster_url}, 内容类型: {content_type}")
                # 不强制失败，放行保存，部分服务不返回标准content-type
                # return ''

            # 若未指定目标文件名，或指定的扩展与内容类型不一致，则根据 content-type 修正扩展名
            need_fix_ext = False
            if (target_safe_name or '').strip():
                # 校验已有目标名的扩展
                current_ext = os.path.splitext(safe_name)[1].lower().lstrip('.') if '.' in safe_name else ''
                if ('image/avif' in content_type and current_ext != 'avif') or \
                   ('image/webp' in content_type and current_ext != 'webp') or \
                   (('image/jpeg' in content_type or 'image/jpg' in content_type) and current_ext not in ('jpg','jpeg')) or \
                   ('image/png' in content_type and current_ext != 'png'):
                    need_fix_ext = True
            if not (target_safe_name or '').strip() or need_fix_ext:
                ext_map = {
                    'image/jpeg': 'jpg',
                    'image/jpg': 'jpg',
                    'image/png': 'png',
                    'image/webp': 'webp',
                    'image/avif': 'avif',
                }
                chosen_ext = None
                for k, v in ext_map.items():
                    if k in content_type:
                        chosen_ext = v
                        break
                if chosen_ext:
                    base_no_ext = f"poster_{tmdb_id}"
                    safe_name = f"{base_no_ext}.{chosen_ext}"
                    file_path = os.path.join(folder, safe_name)

            with open(file_path, 'wb') as f:
                f.write(r.content)

            # 自定义海报保存成功（静默）
            return f"/cache/images/{safe_name}"

    except Exception as e:
        logging.error(f"下载自定义海报失败: {e}")
        return ''


# 刷新：拉取最新一季所有集，按有无 runtime 进行增量更新
@app.route("/api/calendar/refresh_latest_season")
def calendar_refresh_latest_season():
    try:
        if not is_login():
            return jsonify({"success": False, "message": "未登录"})

        tmdb_id = request.args.get('tmdb_id', type=int)
        if not tmdb_id:
            return jsonify({"success": False, "message": "缺少 tmdb_id"})

        tmdb_api_key = config_data.get('tmdb_api_key', '')
        if not tmdb_api_key:
            return jsonify({"success": False, "message": "TMDB API 未配置"})

        poster_language = get_poster_language_setting()
        tmdb_service = TMDBService(tmdb_api_key, poster_language)
        cal_db = CalendarDB()
        show = cal_db.get_show(int(tmdb_id))
        if not show:
            return jsonify({"success": False, "message": "未初始化该剧（请先 bootstrap）"})

        try:
            show_name_for_log = show.get('name') or f"tmdb:{tmdb_id}"
            logging.info(f">>> 开始执行刷新最新季元数据 [{show_name_for_log}]")
        except Exception:
            pass

        latest_season = int(show['latest_season_number'])
        season = tmdb_service.get_tv_show_episodes(tmdb_id, latest_season) or {}
        episodes = season.get('episodes', []) or []

        from time import time as _now
        now_ts = int(_now())

        any_written = False
        # 根因修复：清理本地该季中 TMDB 不存在的多余集
        try:
            valid_eps = []
            for _ep in episodes:
                try:
                    n = int(_ep.get('episode_number') or 0)
                    if n > 0:
                        valid_eps.append(n)
                except Exception:
                    pass
            cal_db.prune_season_episodes_not_in(int(tmdb_id), int(latest_season), valid_eps)
        except Exception:
            pass
        for ep in episodes:
            cal_db.upsert_episode(
                tmdb_id=int(tmdb_id),
                season_number=latest_season,
                episode_number=int(ep.get('episode_number') or 0),
                name=ep.get('name') or '',
                overview=ep.get('overview') or '',
                air_date=ep.get('air_date') or '',
                runtime=ep.get('runtime'),
                ep_type=(ep.get('episode_type') or ep.get('type')),
                updated_at=now_ts,
            )
        # 如果有 Trakt 的源时间/时区，计算每集的本地播出日期并更新 air_date_local
        update_episodes_air_date_local(cal_db, int(tmdb_id), latest_season, episodes)
        any_written = True

        # 同步更新 seasons 表的季名称与总集数
        try:
            season_name_raw = season.get('name') or ''
            season_name_processed = tmdb_service.process_season_name(season_name_raw)
        except Exception:
            season_name_processed = season.get('name') or ''
        try:
            cal_db.upsert_season(
                int(tmdb_id),
                int(latest_season),
                len(episodes),
                f"/tv/{tmdb_id}/season/{latest_season}",
                season_name_processed
            )
            # 写回 season_metrics（air/total），transferred 留待聚合更新
            try:
                # 使用 is_episode_aired 逐集判断计算已播出集数（考虑播出时间）
                # 修复：不再使用简单的日期比较，而是逐集调用 is_episode_aired 判断是否已播出
                try:
                    from zoneinfo import ZoneInfo as _ZoneInfo
                    local_tz = _ZoneInfo(_get_local_timezone())
                    now_local_dt = datetime.now(local_tz)
                except Exception:
                    now_local_dt = datetime.now()
                aired_cnt = compute_aired_count_by_episode_check(int(tmdb_id), int(latest_season), now_local_dt)
                progress_pct = 0
                from time import time as _now
                cal_db.upsert_season_metrics(int(tmdb_id), int(latest_season), None, aired_cnt, int(len(episodes)), int(progress_pct), int(_now()))
            except Exception:
                pass
        except Exception:
            pass
        # 单节目手动刷新完成后，立即重算已播出/进度并同步前后端
        try:
            recompute_show_aired_progress(int(tmdb_id))
        except Exception as _recalc_err:
            logging.debug(f"刷新后重算播出进度失败 tmdb_id={tmdb_id}: {_recalc_err}")

        try:
            if any_written:
                notify_calendar_changed('refresh_latest_season')
        except Exception:
            pass
        try:
            _trigger_airtime_reschedule('refresh_latest_season', tmdb_id)
        except Exception:
            pass
        try:
            logging.info(f">>> 刷新最新季元数据 [{show_name_for_log}] 执行成功")
        except Exception:
            pass
        return jsonify({"success": True, "updated": len(episodes)})
    except Exception as e:
        return jsonify({"success": False, "message": f"刷新失败: {str(e)}"})


# 工具函数：格式化集范围用于日志
def format_episode_range_for_log(episodes):
    try:
        eps = sorted(set(int(x) for x in episodes if x is not None))
    except Exception:
        return ''
    if not eps:
        return ''
    if len(eps) == 1:
        return f"第 {eps[0]} 集"
    # 检测连续
    is_consecutive = all(eps[i] + 1 == eps[i + 1] for i in range(len(eps) - 1))
    if is_consecutive:
        return f"第 {eps[0]} 至 {eps[-1]} 集"
    return "第 " + "、".join(str(e) for e in eps) + " 集"


def _refresh_single_episode(cal_db, tmdb_id: int, season_number: int, episode_number: int, tmdb_service):
    season = tmdb_service.get_tv_show_episodes(tmdb_id, season_number) or {}
    episodes = season.get('episodes', []) or []
    target_episode = None
    for ep in episodes:
        if int(ep.get('episode_number') or 0) == episode_number:
            target_episode = ep
            break
    if not target_episode:
        raise ValueError(f"未找到第 {season_number} 季第 {episode_number} 集")

    from time import time as _now
    now_ts = int(_now())
    cal_db.upsert_episode(
        tmdb_id=int(tmdb_id),
        season_number=season_number,
        episode_number=episode_number,
        name=target_episode.get('name') or '',
        overview=target_episode.get('overview') or '',
        air_date=target_episode.get('air_date') or '',
        runtime=target_episode.get('runtime'),
        ep_type=(target_episode.get('episode_type') or target_episode.get('type')),
        updated_at=now_ts,
    )
    update_episodes_air_date_local(cal_db, int(tmdb_id), season_number, [target_episode])
    return target_episode


# 强制刷新单集元数据
@app.route("/api/calendar/refresh_episode")
def calendar_refresh_episode():
    try:
        if not is_login():
            return jsonify({"success": False, "message": "未登录"})

        tmdb_id = request.args.get('tmdb_id', type=int)
        season_number = request.args.get('season_number', type=int)
        episode_number = request.args.get('episode_number', type=int)
        
        if not tmdb_id or not season_number or not episode_number:
            return jsonify({"success": False, "message": "缺少必要参数"})

        tmdb_api_key = config_data.get('tmdb_api_key', '')
        if not tmdb_api_key:
            return jsonify({"success": False, "message": "TMDB API 未配置"})

        poster_language = get_poster_language_setting()
        tmdb_service = TMDBService(tmdb_api_key, poster_language)
        cal_db = CalendarDB()
        
        show = cal_db.get_show(int(tmdb_id))
        if not show:
            return jsonify({"success": False, "message": "未初始化该剧（请先 bootstrap）"})

        show_name_for_log = show.get('name') or f"tmdb:{tmdb_id}"
        try:
            logging.info(f">>> 开始执行刷新元数据 [{show_name_for_log} · 第 {season_number} 季 · 第 {episode_number} 集]")
        except Exception:
            pass

        _refresh_single_episode(cal_db, int(tmdb_id), int(season_number), int(episode_number), tmdb_service)

        try:
            notify_calendar_changed('refresh_episode')
        except Exception:
            pass
        try:
            _trigger_airtime_reschedule('refresh_episode', tmdb_id)
        except Exception:
            pass
            
        show_name = show.get('name', '未知剧集')
        try:
            logging.info(f">>> 刷新元数据 [{show_name_for_log} · 第 {season_number} 季 · 第 {episode_number} 集] 执行成功")
        except Exception:
            pass
        return jsonify({"success": True, "message": f"《{show_name}》第 {season_number} 季 · 第 {episode_number} 集刷新成功"})
    except Exception as e:
        return jsonify({"success": False, "message": f"刷新失败: {str(e)}"})


# 批量刷新多集（合并集）
@app.route("/api/calendar/refresh_episodes_batch")
def calendar_refresh_episodes_batch():
    try:
        if not is_login():
            return jsonify({"success": False, "message": "未登录"})

        tmdb_id = request.args.get('tmdb_id', type=int)
        season_number = request.args.get('season_number', type=int)
        episode_numbers_raw = request.args.get('episode_numbers', '')

        if not tmdb_id or not season_number or not episode_numbers_raw:
            return jsonify({"success": False, "message": "缺少必要参数"})

        try:
            episode_numbers = [int(x) for x in str(episode_numbers_raw).split(',') if str(x).strip()]
        except Exception:
            return jsonify({"success": False, "message": "episode_numbers 参数非法"})
        if not episode_numbers:
            return jsonify({"success": False, "message": "缺少有效的集号列表"})

        tmdb_api_key = config_data.get('tmdb_api_key', '')
        if not tmdb_api_key:
            return jsonify({"success": False, "message": "TMDB API 未配置"})

        poster_language = get_poster_language_setting()
        tmdb_service = TMDBService(tmdb_api_key, poster_language)
        cal_db = CalendarDB()

        show = cal_db.get_show(int(tmdb_id))
        if not show:
            return jsonify({"success": False, "message": "未初始化该剧（请先 bootstrap）"})

        show_name_for_log = show.get('name') or f"tmdb:{tmdb_id}"
        ep_range = format_episode_range_for_log(episode_numbers)
        try:
            logging.info(f">>> 开始执行刷新元数据 [{show_name_for_log} · 第 {season_number} 季 · {ep_range}]")
        except Exception:
            pass

        failed = []
        for ep_num in episode_numbers:
            try:
                _refresh_single_episode(cal_db, int(tmdb_id), int(season_number), int(ep_num), tmdb_service)
            except Exception as e:
                failed.append((ep_num, str(e)))

        try:
            notify_calendar_changed('refresh_episode')
        except Exception:
            pass
        try:
            _trigger_airtime_reschedule('refresh_episodes_batch', tmdb_id)
        except Exception:
            pass

        show_name = show.get('name', '未知剧集')
        if failed:
            msg = f"《{show_name}》第 {season_number} 季 · {ep_range}部分刷新失败: {failed}"
            return jsonify({"success": False, "message": msg})
        try:
            logging.info(f">>> 刷新元数据 [{show_name_for_log} · 第 {season_number} 季 · {ep_range}] 执行成功")
        except Exception:
            pass
        return jsonify({"success": True, "message": f"《{show_name}》第 {season_number} 季 · {ep_range}刷新成功"})
    except Exception as e:
        return jsonify({"success": False, "message": f"刷新失败: {str(e)}"})


# 强制刷新整个季的元数据（内容管理视图使用）
@app.route("/api/calendar/refresh_season")
def calendar_refresh_season():
    try:
        if not is_login():
            return jsonify({"success": False, "message": "未登录"})

        tmdb_id = request.args.get('tmdb_id', type=int)
        season_number = request.args.get('season_number', type=int)
        is_auto_refresh = request.args.get('is_auto_refresh', 'false').lower() == 'true'
        is_batch_refresh = request.args.get('is_batch_refresh', 'false').lower() == 'true'
        is_edit_metadata_refresh = request.args.get('is_edit_metadata_refresh', 'false').lower() == 'true'
        
        if not tmdb_id or not season_number:
            return jsonify({"success": False, "message": "缺少必要参数"})

        tmdb_api_key = config_data.get('tmdb_api_key', '')
        if not tmdb_api_key:
            return jsonify({"success": False, "message": "TMDB API 未配置"})

        poster_language = get_poster_language_setting()
        tmdb_service = TMDBService(tmdb_api_key, poster_language)
        cal_db = CalendarDB()
        
        # 验证节目是否存在
        show = cal_db.get_show(int(tmdb_id))
        if not show:
            return jsonify({"success": False, "message": "未初始化该剧（请先 bootstrap）"})

        # 日志：季级刷新（批量刷新时不输出单个任务日志，手动刷新用INFO，自动刷新和编辑元数据触发的刷新用DEBUG）
        if not is_batch_refresh:
            try:
                show_name_for_log = show.get('name') or f"tmdb:{tmdb_id}"
                log_msg = f">>> 开始执行刷新元数据 [{show_name_for_log} · 第 {season_number} 季]"
                if is_auto_refresh or is_edit_metadata_refresh:
                    logging.debug(log_msg)
                else:
                    logging.info(log_msg)
            except Exception:
                pass

        # 获取指定季的所有集数据
        season = tmdb_service.get_tv_show_episodes(tmdb_id, season_number) or {}
        episodes = season.get('episodes', []) or []
        
        if not episodes:
            return jsonify({"success": False, "message": f"第 {season_number} 季没有集数据"})

        # 强制更新该季所有集数据（无论是否有 runtime）
        from time import time as _now
        now_ts = int(_now())
        
        # 根因修复：清理本地该季中 TMDB 不存在的多余集
        try:
            valid_eps = []
            for _ep in episodes:
                try:
                    n = int(_ep.get('episode_number') or 0)
                    if n > 0:
                        valid_eps.append(n)
                except Exception:
                    pass
            cal_db.prune_season_episodes_not_in(int(tmdb_id), int(season_number), valid_eps)
        except Exception:
            pass

        updated_count = 0
        for ep in episodes:
            cal_db.upsert_episode(
                tmdb_id=int(tmdb_id),
                season_number=season_number,
                episode_number=int(ep.get('episode_number') or 0),
                name=ep.get('name') or '',
                overview=ep.get('overview') or '',
                air_date=ep.get('air_date') or '',
                runtime=ep.get('runtime'),
                ep_type=(ep.get('episode_type') or ep.get('type')),
                updated_at=now_ts,
            )
            updated_count += 1
        
        # 如果有 Trakt 的源时间/时区，计算每集的本地播出日期并更新 air_date_local
        update_episodes_air_date_local(cal_db, int(tmdb_id), season_number, episodes)

        # 同步更新 seasons 表的季名称与总集数
        try:
            season_name_raw = season.get('name') or ''
            season_name_processed = tmdb_service.process_season_name(season_name_raw)
        except Exception:
            season_name_processed = season.get('name') or ''
        try:
            cal_db.upsert_season(
                int(tmdb_id),
                int(season_number),
                len(episodes),
                f"/tv/{tmdb_id}/season/{season_number}",
                season_name_processed
            )
            # 写回 season_metrics（使用时区感知的已播出判定）
            try:
                try:
                    from zoneinfo import ZoneInfo as _ZoneInfo
                    _local_tz = _ZoneInfo(_get_local_timezone())
                    _now_local_dt = datetime.now(_local_tz)
                except Exception:
                    _now_local_dt = datetime.now()
                aired_cnt = 0
                cur = cal_db.conn.cursor()
                cur.execute(
                    """
                    SELECT episode_number FROM episodes
                    WHERE tmdb_id=? AND season_number=?
                    """,
                    (int(tmdb_id), int(season_number)),
                )
                ep_list = cur.fetchall() or []
                for (_ep_no,) in ep_list:
                    try:
                        result = is_episode_aired(int(tmdb_id), int(season_number), int(_ep_no), _now_local_dt)
                        if result:
                            aired_cnt += 1
                    except Exception as _ep_err:
                        logging.debug(f"calendar_refresh_season 计算已播出集数异常: tmdb_id={tmdb_id}, season={season_number}, ep={_ep_no}, error={_ep_err}")
                        import traceback
                        logging.debug(f"异常堆栈: {traceback.format_exc()}")
                        continue
                from time import time as _now
                logging.debug(f"calendar_refresh_season 计算完成: tmdb_id={tmdb_id}, season={season_number}, aired_cnt={aired_cnt}, total={len(episodes)}")
                cal_db.upsert_season_metrics(int(tmdb_id), int(season_number), None, aired_cnt, int(len(episodes)), 0, int(_now()))
            except Exception as _metrics_err:
                logging.debug(f"calendar_refresh_season 更新 season_metrics 异常: tmdb_id={tmdb_id}, season={season_number}, error={_metrics_err}")
                import traceback
                logging.debug(f"异常堆栈: {traceback.format_exc()}")
                pass
        except Exception:
            pass

        # 通知日历数据变更
        try:
            notify_calendar_changed('refresh_season')
        except Exception:
            pass
        try:
            _trigger_airtime_reschedule('refresh_season', tmdb_id)
        except Exception:
            pass

        # 获取剧名用于通知
        show_name = show.get('name', '未知剧集')
        if not is_batch_refresh:
            try:
                log_msg = f">>> 刷新元数据 [{show_name_for_log} · 第 {season_number} 季] 执行成功"
                if is_auto_refresh or is_edit_metadata_refresh:
                    logging.debug(log_msg)
                else:
                    logging.info(log_msg)
            except Exception:
                pass
        # 刷新后回填任务进度（若有绑定且匹配到同季）
        try:
            tasks = (config_data or {}).get('tasklist', [])
            bound_tasks = []
            for _t in tasks:
                _name = _t.get('taskname') or _t.get('task_name') or ''
                _cal = (_t.get('calendar_info') or {})
                _match = (_cal.get('match') or {})
                _tid = _match.get('tmdb_id') or _cal.get('tmdb_id')
                _matched_sn = _t.get('matched_latest_season_number')
                if _name and _tid and int(_tid) == int(tmdb_id):
                    # 仅对匹配到同一季的任务执行回填
                    if _matched_sn is None or int(_matched_sn) == int(season_number):
                        bound_tasks.append(_name)
            for _task_name in bound_tasks:
                try:
                    recompute_task_metrics_and_notify(_task_name)
                except Exception:
                    continue
        except Exception:
            pass

        return jsonify({"success": True, "message": f"《{show_name}》第 {season_number} 季刷新成功，共 {updated_count} 集"})
    except Exception as e:
        return jsonify({"success": False, "message": f"刷新失败: {str(e)}"})


# 记录批量刷新开始日志
@app.route("/api/calendar/log_batch_refresh_start", methods=["POST"])
def log_batch_refresh_start():
    try:
        if not is_login():
            return jsonify({"success": False, "message": "未登录"})
        logging.info(">>> 开始执行追剧日历手动刷新")
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "message": f"记录日志失败: {str(e)}"})


# 记录批量刷新结束日志
@app.route("/api/calendar/log_batch_refresh_end", methods=["POST"])
def log_batch_refresh_end():
    try:
        if not is_login():
            return jsonify({"success": False, "message": "未登录"})
        logging.info(">>> 追剧日历手动刷新执行成功")
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "message": f"记录日志失败: {str(e)}"})


# 刷新：拉取剧级别的最新详情并更新 shows 表（用于更新节目状态/中文名/首播年/海报/最新季）
@app.route("/api/calendar/refresh_show")
def calendar_refresh_show():
    try:
        if not is_login():
            return jsonify({"success": False, "message": "未登录"})

        tmdb_id = request.args.get('tmdb_id', type=int)
        if not tmdb_id:
            return jsonify({"success": False, "message": "缺少 tmdb_id"})

        tmdb_api_key = config_data.get('tmdb_api_key', '')
        if not tmdb_api_key:
            return jsonify({"success": False, "message": "TMDB API 未配置"})

        poster_language = get_poster_language_setting()
        tmdb_service = TMDBService(tmdb_api_key, poster_language)
        cal_db = CalendarDB()

        details = tmdb_service.get_tv_show_details(int(tmdb_id)) or {}
        if not details:
            return jsonify({"success": False, "message": "未获取到节目详情"})

        try:
            existing_show = cal_db.get_show(int(tmdb_id))
        except Exception:
            existing_show = None

        # 标题、状态与最新季
        try:
            name = tmdb_service.get_chinese_title_with_fallback(int(tmdb_id), (existing_show or {}).get('name') or '')
        except Exception:
            name = (details.get('name') or details.get('original_name') or (existing_show or {}).get('name') or '')

        first_air = (details.get('first_air_date') or '')[:4]
        raw_status = (details.get('status') or '')
        # shows.status 存 TMDB 原始状态，本季终/播出中由读取侧按真实季实时判定
        localized_status = raw_status

        referenced_seasons = [
            season
            for show_id, season in collect_referenced_seasons(config_data.get('tasklist') or [])
            if int(show_id) == int(tmdb_id)
        ]
        if referenced_seasons:
            latest_season_number = max(referenced_seasons)
        else:
            latest_season_number = 0
            try:
                for s in (details.get('seasons') or []):
                    sn = int(s.get('season_number') or 0)
                    if sn > latest_season_number:
                        latest_season_number = sn
            except Exception:
                latest_season_number = 0
            if latest_season_number <= 0:
                try:
                    latest_season_number = int((existing_show or {}).get('latest_season_number') or 1)
                except Exception:
                    latest_season_number = 1

        # 海报 - 使用海报语言设置获取海报路径
        poster_path = tmdb_service.get_poster_path_with_language(int(tmdb_id)) if tmdb_service else (details.get('poster_path') or '')
        poster_local_path = ''
        try:
            if poster_path:
                existing_poster_path = existing_show.get('poster_local_path', '') if existing_show else ''
                is_custom_poster = bool(existing_show.get('is_custom_poster', 0)) if existing_show else False
                poster_local_path = download_poster_local(poster_path, int(tmdb_id), existing_poster_path, is_custom_poster)
            elif existing_show and existing_show.get('poster_local_path'):
                poster_local_path = existing_show.get('poster_local_path')
        except Exception:
            poster_local_path = (existing_show or {}).get('poster_local_path') or ''

        bound_task_names = (existing_show or {}).get('bound_task_names', '')
        content_type = (existing_show or {}).get('content_type', '')

        cal_db.upsert_show(
            int(tmdb_id),
            name,
            first_air,
            localized_status,
            poster_local_path,
            int(latest_season_number),
            0,
            bound_task_names,
            content_type
        )

        # 如果海报路径发生变化，触发孤立文件清理
        existing_poster_path = existing_show.get('poster_local_path', '') if existing_show else ''
        if poster_local_path and poster_local_path != existing_poster_path:
            try:
                cleanup_orphaned_posters()
            except Exception as e:
                logging.warning(f"清理孤立海报失败: {e}")

        try:
            notify_calendar_changed('refresh_show')
            # 通知前端指定节目海报可能已更新，用于触发按节目维度的缓存穿透
            try:
                if tmdb_id:
                    notify_calendar_changed(f'poster_updated:{int(tmdb_id)}')
            except Exception:
                pass
        except Exception:
            pass

        return jsonify({"success": True, "message": "剧目详情已刷新"})
    except Exception as e:
        return jsonify({"success": False, "message": f"刷新剧失败: {str(e)}"})

# 初始化手动匹配的电影元数据。
# 电影在日历数据库中使用虚拟的第 1 季/第 1 集，和自动电影匹配保持同一数据模型。
def _initialize_manual_movie_metadata(cal_db, tmdb_service, tmdb_id, task_final_name):
    """拉取并写入手动匹配电影的 TMDB 元数据，失败时不修改任务配置。"""
    details = tmdb_service.get_movie_details(int(tmdb_id)) or {}
    if not details:
        return None, '未找到指定 TMDB 电影'

    release_date = (details.get('release_date') or '')[:10]
    fallback_name = details.get('title') or details.get('original_title') or ''
    movie_name = tmdb_service.get_chinese_movie_title_with_fallback(int(tmdb_id), fallback_name)
    if not movie_name:
        movie_name = fallback_name or f'TMDB {int(tmdb_id)}'

    if release_date:
        status = '已上映' if release_date <= datetime.now().strftime('%Y-%m-%d') else '待上映'
    else:
        status = '电影'

    existing_show = cal_db.get_show(int(tmdb_id)) or {}
    existing_poster_path = existing_show.get('poster_local_path') or ''
    is_custom_poster = bool(existing_show.get('is_custom_poster', 0))
    poster_path = tmdb_service.get_poster_path_with_language(int(tmdb_id), 'movie') or details.get('poster_path') or ''
    poster_local_path = existing_poster_path
    if poster_path:
        poster_local_path = download_poster_local(
            poster_path,
            int(tmdb_id),
            existing_poster_path,
            is_custom_poster,
        ) or existing_poster_path

    cal_db.upsert_show(
        int(tmdb_id),
        movie_name,
        release_date[:4],
        status,
        poster_local_path,
        1,
        0,
        existing_show.get('bound_task_names', ''),
        'movie',
        int(is_custom_poster),
    )
    cal_db.upsert_season(int(tmdb_id), 1, 1, f'/movie/{int(tmdb_id)}', '电影')
    cal_db.upsert_episode(
        tmdb_id=int(tmdb_id),
        season_number=1,
        episode_number=1,
        name=movie_name,
        overview=details.get('overview') or '',
        air_date=release_date,
        runtime=details.get('runtime'),
        ep_type='movie',
        updated_at=int(time.time()),
    )
    if release_date:
        cal_db.update_episode_air_date_local(int(tmdb_id), 1, 1, release_date)

    if task_final_name:
        cal_db.bind_task_and_content_type(int(tmdb_id), task_final_name, 'movie')

    return {
        'show': cal_db.get_show(int(tmdb_id)) or {},
        'name': movie_name,
        'year': release_date[:4],
        'details': details,
    }, None


# 编辑追剧日历元数据：修改任务名、任务类型、重绑 TMDB
@app.route("/api/calendar/edit_metadata", methods=["POST"])
@_transfer_file_operation
def calendar_edit_metadata():
    try:
        if not is_login():
            return jsonify({"success": False, "message": "未登录"})

        data = request.get_json(force=True) or {}
        task_name = (data.get('task_name') or '').strip()
        new_task_name = (data.get('new_task_name') or '').strip()
        new_content_type = (data.get('new_content_type') or '').strip()
        new_tmdb_id = data.get('new_tmdb_id')
        new_season_number = data.get('new_season_number')
        custom_poster_url = (data.get('custom_poster_url') or '').strip()
        local_air_time = (data.get('local_air_time') or '').strip()
        task_index = data.get('task_index')

        if not task_name and task_index is None:
            return jsonify({"success": False, "message": "缺少任务名称"})

        global config_data
        tasks = config_data.get('tasklist', [])
        target, locate_error = resolve_task_for_edit(tasks, task_name, task_index)
        if not target:
            return jsonify({"success": False, "message": locate_error or "未找到任务"})
        if not task_name:
            task_name = (target.get('taskname') or target.get('task_name') or '').strip()

        cal = (target.get('calendar_info') or {})
        match = (cal.get('match') or {})
        # 兼容旧字段，避免因结构差异无法读取已匹配的节目
        legacy_match = target.get('match') if isinstance(target.get('match'), dict) else {}
        old_tmdb_id = (
            match.get('tmdb_id')
            or cal.get('tmdb_id')
            or legacy_match.get('tmdb_id')
            or target.get('match_tmdb_id')
            or target.get('tmdb_id')
        )

        explicit_season = None
        if new_season_number is not None and str(new_season_number).strip() != '':
            try:
                explicit_season = int(str(new_season_number).strip())
            except Exception:
                return jsonify({"success": False, "message": "季数必须为数字"})
            if explicit_season <= 0:
                return jsonify({"success": False, "message": "季数必须为数字"})

        # 只改季、配置里还没有 TMDB ID 时，按任务名精确绑定补上。
        # 仍然找不到节目时直接失败，避免界面提示成功但季号没有写入。
        if explicit_season and not new_tmdb_id and not old_tmdb_id:
            try:
                lookup_name = target.get('taskname') or target.get('task_name') or task_name
                bound_show = CalendarDB().get_show_by_task_name(lookup_name)
                if bound_show and bound_show.get('tmdb_id'):
                    old_tmdb_id = bound_show.get('tmdb_id')
            except Exception:
                pass
            if not old_tmdb_id and stored_match_season(target) != explicit_season:
                return jsonify({"success": False, "message": "未匹配到节目，无法修改季数，请先填写 TMDB ID"})

        changed = False
        local_air_time_changed = False
        saved_season_name = ''

        if new_task_name and new_task_name != task_name:
            rdb = RecordDB()
            try:
                if rdb.get_task_transfer_move(*_task_path_key(target)):
                    return jsonify({"success": False, "message": "请先在「文件整理」核验目录移动"}), 409
            finally:
                rdb.close()
            target['taskname'] = new_task_name
            target['task_name'] = new_task_name
            changed = True

        # 处理节目级本地播出时间：写入任务配置，并在存在 TMDB ID 时同步到数据库
        if 'calendar_info' not in target:
            target['calendar_info'] = {}
        if local_air_time or cal.get('local_air_time'):
            # 允许用户清空播出时间（回退到 Trakt 自动推断或全局刷新时间）
            # 从数据库获取当前的播出时间和偏移值，而不是从 cal 中获取（可能不准确）
            old_offset = 0
            old_air_time_only = ''
            if old_tmdb_id:
                try:
                    cal_db_for_offset = CalendarDB()
                    schedule_for_offset = cal_db_for_offset.get_show_air_schedule(int(old_tmdb_id)) or {}
                    old_air_time_only = schedule_for_offset.get('local_air_time') or ''
                    old_offset = schedule_for_offset.get('air_date_offset') or 0
                except Exception:
                    old_air_time_only = str(cal.get('local_air_time') or '').strip()
                    old_offset = cal.get('air_date_offset') or 0
            else:
                old_air_time_only = str(cal.get('local_air_time') or '').strip()
                old_offset = cal.get('air_date_offset') or 0
            
            norm_old = old_air_time_only  # 只使用时间部分，不包含偏移值
            norm_new = str(local_air_time or '').strip()
            
            # 解析新的播出时间字符串，提取时间和日期偏移
            air_time_only_new = norm_new
            air_date_offset_new = 0
            offset_match = re.match(r'^([01]?[0-9]|2[0-3]):([0-5][0-9])\s+([+-])(\d+)d$', norm_new)
            if offset_match:
                air_time_only_new = offset_match.group(1) + ':' + offset_match.group(2)
                sign = offset_match.group(3)
                days = int(offset_match.group(4))
                air_date_offset_new = days if sign == '+' else -days
            
            # 比较时间部分和偏移值，只要有一个不同就需要更新
            time_changed = (air_time_only_new != norm_old) or (air_date_offset_new != old_offset)
            if time_changed:
                # 使用已解析的值
                air_time_only = air_time_only_new
                air_date_offset = air_date_offset_new
                
                target['calendar_info']['local_air_time'] = air_time_only
                target['calendar_info']['air_date_offset'] = air_date_offset
                changed = True
                local_air_time_changed = True
                # 用户手动设置播出时间：仅以本地时间为准，同时清空节目级源时区设置，
                # 后续不再使用 Trakt 的 airs.time / timezone 做日期偏移推导
                try:
                    if old_tmdb_id:
                        cal_db_for_air = CalendarDB()
                        # 保留原有的 air_time_source 和 air_timezone（不清空），但使用手动设置的偏移值
                        # 这样 update_episodes_air_date_local 可以优先使用手动偏移值
                        # 如果日期偏移发生变化，或者时间部分发生变化，都标记为手动设置
                        # 因为用户通过 WebUI 编辑元数据页面修改了播出时间，无论是否改变了偏移值，都应该标记为手动设置
                        should_mark_manually_set = (air_date_offset != old_offset) or (air_time_only_new != norm_old)
                        
                        cal_db_for_air.update_show_air_schedule(
                            int(old_tmdb_id),
                            local_air_time=air_time_only,
                            air_date_offset=air_date_offset,
                            air_date_offset_manually_set=True if should_mark_manually_set else None,
                        )
                        clear_air_schedule_cache()  # 播出时间已变更，失效缓存
                        # 如果日期偏移发生变化，重新计算所有集的 air_date_local
                        if air_date_offset != old_offset:
                            try:
                                cursor = cal_db_for_air.conn.cursor()
                                cursor.execute(
                                    "SELECT season_number, episode_number, air_date FROM episodes WHERE tmdb_id=? AND air_date IS NOT NULL AND air_date != ''",
                                    (int(old_tmdb_id),),
                                )
                                rows = cursor.fetchall()
                                episodes_by_season = {}
                                for season_number, ep_number, air_date in rows:
                                    episodes_by_season.setdefault(season_number, []).append(
                                        {"episode_number": ep_number, "air_date": air_date}
                                    )
                                updated_count = 0
                                for season_number, eps in episodes_by_season.items():
                                    # 使用新的偏移值重新计算 air_date_local
                                    for ep in eps:
                                        try:
                                            from datetime import datetime as _dt, timedelta as _td
                                            src_date = _dt.strptime(ep['air_date'], '%Y-%m-%d').date()
                                            adjusted_date = src_date + _td(days=air_date_offset)
                                            cal_db_for_air.update_episode_air_date_local(
                                                int(old_tmdb_id),
                                                int(season_number),
                                                int(ep['episode_number']),
                                                adjusted_date.strftime('%Y-%m-%d')
                                            )
                                            updated_count += 1
                                        except Exception as _ep_err:
                                            logging.debug(f"更新集日期失败 tmdb_id={old_tmdb_id}, season={season_number}, ep={ep['episode_number']}: {_ep_err}")
                            except Exception as _recalc_date_err:
                                logging.debug(f"重新计算集日期失败 tmdb_id={old_tmdb_id}: {_recalc_date_err}")
                        # 变更播出时间后，立即重算该节目的已播/进度并通知前端，确保热更新
                        try:
                            recompute_show_aired_progress(int(old_tmdb_id))
                        except Exception as _recalc_err:
                            logging.debug(f"重算节目进度失败 tmdb_id={old_tmdb_id}: {_recalc_err}")
                        try:
                            notify_calendar_changed('update_airtime')
                        except Exception:
                            pass
                        try:
                            _trigger_airtime_reschedule('update_airtime', old_tmdb_id)
                        except Exception as _sched_err:
                            logging.debug(f"重建播出时间调度失败 tmdb_id={old_tmdb_id}: {_sched_err}")
                except Exception as e:
                    logging.warning(f"同步本地播出时间到数据库失败: {e}")

        valid_types = {'movie', 'tv', 'anime', 'variety', 'documentary', 'other', ''}
        # 重新绑定 TMDB 时先暂存类型，待新 ID 校验成功后再写入配置。
        # 否则新 ID 无效时，旧任务会在当前进程内提前变更类型。
        pending_content_type = new_content_type if new_tmdb_id and new_content_type in valid_types else ''
        if new_content_type in valid_types and not new_tmdb_id:
            extracted = (target.setdefault('calendar_info', {}).setdefault('extracted', {}))
            if extracted.get('content_type') != new_content_type:
                # 同步到任务配置中的 extracted 与顶层 content_type，保证前端与其他逻辑可见
                extracted['content_type'] = new_content_type
                target['content_type'] = new_content_type
                # 标记为用户手动设置的类型，避免被自动矫正为 other
                target['calendar_info']['user_manual_content_type'] = True
                # 未匹配任务：没有 old_tmdb_id 时，不访问数据库，仅更新配置
                # 已匹配任务：若已有绑定的 tmdb_id，则立即同步到数据库
                try:
                    # 有新的 TMDB ID 时，等新媒体验证并写入成功后再同步旧记录，
                    # 避免新 ID 无效时把旧节目的类型提前改掉。
                    if old_tmdb_id and not new_tmdb_id:
                        cal_db = CalendarDB()
                        cal_db.update_show_content_type(int(old_tmdb_id), new_content_type)
                        # 同步任务名与内容类型绑定关系
                        task_final_name = target.get('taskname') or target.get('task_name') or task_name
                        cal_db.bind_task_and_content_type(int(old_tmdb_id), task_final_name, new_content_type)
                except Exception as e:
                    logging.warning(f"同步内容类型到数据库失败: {e}")
                changed = True

        # 手动匹配时，用户选择的类型优先；没有本次类型变更时兼容已有匹配和旧字段。
        extracted_content_type = ((target.get('calendar_info') or {}).get('extracted') or {}).get('content_type') or ''
        current_content_type = target.get('content_type') or extracted_content_type or ''
        current_media_type = match.get('media_type') or legacy_match.get('media_type') or ''
        effective_content_type = new_content_type or current_media_type or current_content_type
        if effective_content_type != 'movie' and is_movie_task(target):
            effective_content_type = 'movie'

        did_rematch = False
        new_tid = None
        season_no = None
        cal_db = CalendarDB()
        tmdb_api_key = config_data.get('tmdb_api_key', '')
        poster_language = get_poster_language_setting()
        tmdb_service = TMDBService(tmdb_api_key, poster_language) if tmdb_api_key else None
        movie_rematched = False

        # 电影使用 /movie/{id} 和虚拟 S01E01，不能进入下面的电视剧季刷新流程。
        if (
            new_tmdb_id
            and str(new_tmdb_id).strip() != '0'
            and effective_content_type == 'movie'
        ):
            try:
                new_tid = int(str(new_tmdb_id).strip())
            except Exception:
                return jsonify({"success": False, "message": "TMDB ID 非法"})
            if not tmdb_service:
                return jsonify({"success": False, "message": "TMDB API 未配置，无法初始化新电影"})

            task_final_name = target.get('taskname') or target.get('task_name') or new_task_name or task_name
            movie_result, movie_error = _initialize_manual_movie_metadata(
                cal_db,
                tmdb_service,
                new_tid,
                task_final_name,
            )
            if movie_error:
                return jsonify({"success": False, "message": movie_error})

            if 'calendar_info' not in target:
                target['calendar_info'] = {}
            if 'match' not in target['calendar_info']:
                target['calendar_info']['match'] = {}
            target['calendar_info']['match'].update({
                'tmdb_id': new_tid,
                'matched_show_name': movie_result['name'],
                'matched_year': movie_result['year'],
                'media_type': 'movie',
                'latest_season_number': 1,
                'latest_season_fetch_url': f'/movie/{new_tid}',
            })
            target['calendar_info']['extracted'] = target['calendar_info'].get('extracted') or {}
            target['calendar_info']['extracted']['content_type'] = 'movie'
            target['content_type'] = 'movie'

            season_no = 1
            did_rematch = True
            changed = True
            movie_rematched = True

            # 新电影已经成功写入后才解除旧绑定，避免新 ID 无效时破坏旧匹配。
            if old_tmdb_id and int(old_tmdb_id) != new_tid:
                try:
                    cal_db.unbind_task_from_show(int(old_tmdb_id), task_final_name)
                except Exception as e:
                    logging.warning(f"解绑旧节目任务失败: {e}")
                try:
                    purge_calendar_by_tmdb_id_internal(int(old_tmdb_id))
                except Exception as e:
                    logging.warning(f"清理旧 tmdb 失败: {e}")

        # 场景一：提供 new_tmdb_id（重绑节目，可同时指定季数）
        if new_tmdb_id and not movie_rematched:
            try:
                new_tid = int(str(new_tmdb_id).strip())
            except Exception:
                return jsonify({"success": False, "message": "TMDB ID 非法"})
            
            # 特殊处理：tmdb_id 为 0 表示取消匹配
            if new_tid == 0:
                if old_tmdb_id:
                    # 解绑旧节目的任务引用
                    try:
                        try:
                            _task_final_name = target.get('taskname') or target.get('task_name') or new_task_name or task_name
                        except Exception:
                            _task_final_name = task_name
                        cal_db.unbind_task_from_show(int(old_tmdb_id), _task_final_name)
                    except Exception as e:
                        logging.warning(f"解绑旧节目任务失败: {e}")
                    
                    # 清理旧节目的所有数据与海报（强制清理，因为我们已经解绑了任务）
                    try:
                        purge_calendar_by_tmdb_id_internal(int(old_tmdb_id), force=True)
                    except Exception as e:
                        logging.warning(f"清理旧节目数据失败: {e}")
                
                # 清空任务配置中的匹配信息
                if 'calendar_info' not in target:
                    target['calendar_info'] = {}
                if 'match' in target['calendar_info']:
                    target['calendar_info']['match'] = {}
                target['calendar_info'].pop('user_manual_season', None)
                
                changed = True
                msg = '已取消匹配，并清除了原有的节目数据'
                return jsonify({"success": True, "message": msg})
            
            season_no = explicit_season or chosen_season_number(target, None)

            # 若 tmdb 发生变更，先解绑旧节目的任务引用；实际清理延后到配置写盘之后
            old_to_purge_tmdb_id = None
            if old_tmdb_id and int(old_tmdb_id) != new_tid:
                # 先记录旧节目，待新 TMDB 校验、写入和配置更新成功后再解绑，避免失败时破坏旧绑定。
                try:
                    old_to_purge_tmdb_id = int(old_tmdb_id)
                except Exception:
                    old_to_purge_tmdb_id = None

            show = cal_db.get_show(new_tid)
            if not show:
                if not tmdb_service:
                    return jsonify({"success": False, "message": "TMDB API 未配置，无法初始化新节目"})
                # 直接从 TMDB 获取详情并写入本地，而不是调用全量 bootstrap
                details = tmdb_service.get_tv_show_details(new_tid) or {}
                if not details:
                    return jsonify({"success": False, "message": "未找到指定 TMDB 节目"})
                try:
                    chinese_title = tmdb_service.get_chinese_title_with_fallback(new_tid, details.get('name') or details.get('original_name') or '')
                except Exception:
                    chinese_title = details.get('name') or details.get('original_name') or ''
                poster_local_path = ''
                try:
                    poster_local_path = download_poster_local(details.get('poster_path') or '')
                except Exception:
                    poster_local_path = ''
                first_air = (details.get('first_air_date') or '')[:4]
                status = details.get('status') or ''
                # 以 season_no 作为最新季写入 shows
                cal_db.upsert_show(int(new_tid), chinese_title, first_air, status, poster_local_path, int(show_season_for_upsert(new_tid, season_no)), 0, '', (target.get('content_type') or ''))
                show = cal_db.get_show(new_tid)
                if not show:
                    return jsonify({"success": False, "message": "未找到指定 TMDB 节目"})

            if pending_content_type:
                extracted = target.setdefault('calendar_info', {}).setdefault('extracted', {})
                extracted['content_type'] = pending_content_type
                target['content_type'] = pending_content_type
                target['calendar_info']['user_manual_content_type'] = True

            task_final_name = target.get('taskname') or target.get('task_name') or new_task_name or task_name
            ct = (target.get('calendar_info') or {}).get('extracted', {}).get('content_type', '')
            try:
                cal_db.bind_task_and_content_type(new_tid, task_final_name, ct)
            except Exception as e:
                logging.warning(f"绑定任务失败: {e}")

            if 'calendar_info' not in target:
                target['calendar_info'] = {}
            if 'match' not in target['calendar_info']:
                target['calendar_info']['match'] = {}
            target['calendar_info']['match'].update({
                'tmdb_id': new_tid,
                'matched_show_name': show.get('name', ''),
                'matched_year': show.get('year', '')
            })
            target['calendar_info']['match']['latest_season_number'] = season_no
            target['calendar_info']['match']['latest_season_fetch_url'] = f"/tv/{new_tid}/season/{season_no}"
            if explicit_season:
                target['calendar_info']['user_manual_season'] = True

            try:
                season = tmdb_service.get_tv_show_episodes(new_tid, season_no) if tmdb_service else None
                eps = (season or {}).get('episodes', []) or []
                from time import time as _now
                now_ts = int(_now())
                # 只删除没有任何任务引用的季，第一季和第二季同时存在时都保留
                try:
                    cal_db.purge_seasons_not_in(int(new_tid), keep_seasons_for_show(new_tid, season_no))
                except Exception:
                    pass
                # 根因修复：清理本地该季中 TMDB 不存在的多余集
                try:
                    valid_eps = []
                    for _ep in eps:
                        try:
                            n = int(_ep.get('episode_number') or 0)
                            if n > 0:
                                valid_eps.append(n)
                        except Exception:
                            pass
                    cal_db.prune_season_episodes_not_in(int(new_tid), int(season_no), valid_eps)
                except Exception:
                    pass
                for ep in eps:
                    cal_db.upsert_episode(
                        tmdb_id=int(new_tid),
                        season_number=int(season_no),
                        episode_number=int(ep.get('episode_number') or 0),
                        name=ep.get('name') or '',
                        overview=ep.get('overview') or '',
                        air_date=ep.get('air_date') or '',
                        runtime=ep.get('runtime'),
                        ep_type=(ep.get('episode_type') or ep.get('type')),
                        updated_at=now_ts,
                    )
                # 如果有 Trakt 的源时间/时区，计算每集的本地播出日期并更新 air_date_local
                update_episodes_air_date_local(cal_db, int(new_tid), int(season_no), eps)
                try:
                    sname_raw = (season or {}).get('name') or ''
                    sname = tmdb_service.process_season_name(sname_raw) if tmdb_service else sname_raw
                    saved_season_name = sname or saved_season_name
                    cal_db.upsert_season(int(new_tid), int(season_no), len(eps), f"/tv/{new_tid}/season/{season_no}", sname)
                    cal_db.update_show_latest_season_number(int(new_tid), int(show_season_for_upsert(new_tid, season_no)))
                    # 写回 season_metrics（air/total），transferred 留给聚合环节补齐
                    try:
                        # 使用 is_episode_aired 逐集判断计算已播出集数（考虑播出时间）
                        # 修复：不再使用简单的日期比较，而是逐集调用 is_episode_aired 判断是否已播出
                        try:
                            from zoneinfo import ZoneInfo as _ZoneInfo
                            local_tz = _ZoneInfo(_get_local_timezone())
                            now_local_dt = datetime.now(local_tz)
                        except Exception:
                            now_local_dt = datetime.now()
                        aired_cnt = compute_aired_count_by_episode_check(int(new_tid), int(season_no), now_local_dt)
                        progress_pct = 0  # 此处无 transferred_count，百分比暂置 0，由聚合环节补齐
                        from time import time as _now
                        cal_db.upsert_season_metrics(int(new_tid), int(season_no), None, aired_cnt, int(len(eps)), int(progress_pct), int(_now()))
                    except Exception:
                        pass
                except Exception:
                    pass
            except Exception as e:
                logging.warning(f"刷新新季失败: {e}")

            did_rematch = True
            changed = True
            # 如果需要，延后清理旧节目的数据（此时任务配置已指向新节目，避免被清理函数误判仍被引用）
            if old_to_purge_tmdb_id is not None:
                try:
                    cal_db.unbind_task_from_show(int(old_to_purge_tmdb_id), task_final_name)
                except Exception as e:
                    logging.warning(f"解绑旧节目任务失败: {e}")
                try:
                    purge_calendar_by_tmdb_id_internal(int(old_to_purge_tmdb_id))
                except Exception as e:
                    logging.warning(f"清理旧 tmdb 失败: {e}")
            # 基于最新任务映射清理孤儿季与指标
            try:
                _tasks = config_data.get('tasklist', [])
                _valid_names = []
                _valid_pairs = []
                for _t in _tasks:
                    _n = _t.get('taskname') or _t.get('task_name') or ''
                    _cal = (_t.get('calendar_info') or {})
                    _match = (_cal.get('match') or {})
                    _tid = _match.get('tmdb_id') or _cal.get('tmdb_id')
                    _sn = _match.get('latest_season_number') or _cal.get('latest_season_number')
                    if _n:
                        _valid_names.append(_n)
                    if _tid and _sn:
                        try:
                            _valid_pairs.append((int(_tid), int(_sn)))
                        except Exception:
                            pass
                CalendarDB().cleanup_orphan_data(_valid_pairs, _valid_names)
                # 清理孤立数据后，也清理可能残留的孤立海报文件
                try:
                    cleanup_orphaned_posters()
                except Exception:
                    pass
            except Exception:
                pass
        # 场景二：未提供 new_tmdb_id，但提供了 new_season_number（仅修改季数）
        elif (not movie_rematched) and (new_season_number is not None) and (str(new_season_number).strip() != '') and old_tmdb_id:
            try:
                season_no = int(new_season_number)
            except Exception:
                return jsonify({"success": False, "message": "季数必须为数字"})

            # 检查是否与当前匹配的季数相同，如果相同则跳过处理
            current_match_season = (
                match.get('latest_season_number')
                or legacy_match.get('latest_season_number')
                or target.get('matched_latest_season_number')
                or cal.get('latest_season_number')
            )
            if current_match_season and int(current_match_season) == season_no:
                # 季数未变化，跳过处理
                pass
            else:
                if not tmdb_service:
                    return jsonify({"success": False, "message": "TMDB API 未配置"})

                # 先拉季数据。失败时不改任务季号，避免提示成功但实际没写上。
                try:
                    season = tmdb_service.get_tv_show_episodes(int(old_tmdb_id), int(season_no)) or {}
                    eps = season.get('episodes', []) or []
                    from time import time as _now
                    now_ts = int(_now())
                except Exception as e:
                    return jsonify({"success": False, "message": f"刷新季数据失败: {e}"})

                if 'calendar_info' not in target:
                    target['calendar_info'] = {}
                if 'match' not in target['calendar_info']:
                    target['calendar_info']['match'] = {}
                show_row = cal_db.get_show(int(old_tmdb_id)) or {}
                target['calendar_info']['match'].update({
                    'tmdb_id': int(old_tmdb_id),
                    'latest_season_number': int(season_no),
                    'latest_season_fetch_url': f"/tv/{int(old_tmdb_id)}/season/{int(season_no)}",
                })
                if show_row.get('name') and not target['calendar_info']['match'].get('matched_show_name'):
                    target['calendar_info']['match']['matched_show_name'] = show_row.get('name') or ''
                    target['calendar_info']['match']['matched_year'] = show_row.get('year') or ''
                target['calendar_info']['user_manual_season'] = True

                try:
                    cal_db.update_show_latest_season_number(
                        int(old_tmdb_id),
                        int(show_season_for_upsert(old_tmdb_id, season_no)),
                    )
                except Exception:
                    pass

                # 只删除没有任何任务引用的季，不能把另一季任务的数据清掉
                try:
                    cal_db.purge_seasons_not_in(int(old_tmdb_id), keep_seasons_for_show(old_tmdb_id, season_no))
                except Exception:
                    pass
                try:
                    valid_eps = []
                    for _ep in eps:
                        try:
                            n = int(_ep.get('episode_number') or 0)
                            if n > 0:
                                valid_eps.append(n)
                        except Exception:
                            pass
                    cal_db.prune_season_episodes_not_in(int(old_tmdb_id), int(season_no), valid_eps)
                except Exception:
                    pass
                for ep in eps:
                    try:
                        episode_number = int(ep.get('episode_number') or 0)
                    except (TypeError, ValueError):
                        continue
                    if episode_number <= 0:
                        continue
                    cal_db.upsert_episode(
                        tmdb_id=int(old_tmdb_id),
                        season_number=int(season_no),
                        episode_number=episode_number,
                        name=ep.get('name') or '',
                        overview=ep.get('overview') or '',
                        air_date=ep.get('air_date') or '',
                        runtime=ep.get('runtime'),
                        ep_type=(ep.get('episode_type') or ep.get('type')),
                        updated_at=now_ts,
                    )
                update_episodes_air_date_local(cal_db, int(old_tmdb_id), int(season_no), eps)
                try:
                    sname_raw = (season or {}).get('name') or ''
                    sname = tmdb_service.process_season_name(sname_raw) if sname_raw else ''
                    if not sname:
                        sname = f'第{int(season_no)}季'
                    saved_season_name = sname
                    cal_db.upsert_season(int(old_tmdb_id), int(season_no), len(eps), f"/tv/{old_tmdb_id}/season/{season_no}", sname)
                except Exception:
                    pass

                changed = True
                # 基于最新任务映射清理孤儿季与指标
                try:
                    _tasks = config_data.get('tasklist', [])
                    _valid_names = []
                    _valid_pairs = []
                    for _t in _tasks:
                        _n = _t.get('taskname') or _t.get('task_name') or ''
                        _cal = (_t.get('calendar_info') or {})
                        _match = (_cal.get('match') or {})
                        _tid = _match.get('tmdb_id') or _cal.get('tmdb_id')
                        _sn = _match.get('latest_season_number') or _cal.get('latest_season_number')
                        if _n:
                            _valid_names.append(_n)
                        if _tid and _sn:
                            try:
                                _valid_pairs.append((int(_tid), int(_sn)))
                            except Exception:
                                pass
                    CalendarDB().cleanup_orphan_data(_valid_pairs, _valid_names)
                    # 清理孤立数据后，也清理可能残留的孤立海报文件
                    try:
                        cleanup_orphaned_posters()
                    except Exception:
                        pass
                except Exception:
                    pass

        # 处理自定义海报
        if custom_poster_url:
            # 获取当前任务的TMDB ID
            current_tmdb_id = None
            if new_tmdb_id:
                current_tmdb_id = int(new_tmdb_id)
            elif old_tmdb_id:
                current_tmdb_id = int(old_tmdb_id)

            if current_tmdb_id:
                try:
                    # 尝试读取现有节目，若有已有海报，则覆盖同名文件以实现原位替换
                    show_row = None
                    try:
                        show_row = cal_db.get_show(int(current_tmdb_id))
                    except Exception:
                        show_row = None

                    target_safe_name = None
                    if show_row and (show_row.get('poster_local_path') or '').strip():
                        try:
                            existing_path = (show_row.get('poster_local_path') or '').strip()
                            # 期望格式：/cache/images/<filename>
                            target_safe_name = existing_path.split('/')[-1]
                        except Exception:
                            target_safe_name = None

                    # 覆盖保存（不进行缩放，不新增依赖）
                    saved_path = download_custom_poster(custom_poster_url, current_tmdb_id, target_safe_name)

                    if saved_path:
                        # 更新数据库路径，标记为自定义海报
                        try:
                            cal_db.update_show_poster(int(current_tmdb_id), saved_path, is_custom_poster=1)
                        except Exception as e:
                            logging.warning(f"更新海报路径失败: {e}")
                        
                        # 若文件名发生变化则需要删除旧文件
                        try:
                            existing_path = ''
                            if show_row:
                                existing_path = (show_row.get('poster_local_path') or '').strip()
                            if saved_path != existing_path:
                                # 删除旧文件（若存在且在缓存目录下）
                                try:
                                    if existing_path and existing_path.startswith('/cache/images/'):
                                        old_name = existing_path.replace('/cache/images/', '')
                                        old_path = os.path.join(CACHE_IMAGES_DIR, old_name)
                                        if os.path.exists(old_path):
                                            os.remove(old_path)
                                except Exception as e:
                                    logging.warning(f"删除旧海报失败: {e}")
                        except Exception:
                            # 即使对比失败也不影响功能
                            pass
                        
                        # 用户上传自定义海报后，总是触发孤立文件清理
                        try:
                            cleanup_orphaned_posters()
                        except Exception as e:
                            logging.warning(f"清理孤立海报失败: {e}")

                        # 成功更新自定义海报（静默）
                        changed = True
                        # 仅当自定义海报保存成功时，通知前端该节目海报已更新
                        try:
                            notify_calendar_changed(f'poster_updated:{int(current_tmdb_id)}')
                        except Exception:
                            pass
                    else:
                        logging.warning(f"自定义海报保存失败: {custom_poster_url}")
                except Exception as e:
                    logging.error(f"处理自定义海报失败: {e}")
            else:
                logging.warning("无法处理自定义海报：缺少TMDB ID")

        if changed:
            with Config.locked_file(CONFIG_PATH):
                Config._replace_json(CONFIG_PATH, config_data)
                final_name, path = _task_path_key(target)
                if final_name != task_name:
                    rdb = RecordDB()
                    try:
                        rdb.rename_task_destination(task_name, final_name, path)
                    finally:
                        rdb.close()

        # 任务改名时迁移手动状态；重新匹配节目或季号后，旧终结状态不能带到新任务范围。
        try:
            status_db = CalendarDB()
            final_task_name_for_status = _task_name(target)
            final_save_path_for_status = _task_save_path(target)
            season_was_changed = (
                new_season_number is not None
                and str(new_season_number).strip() != ''
                and old_tmdb_id is not None
            )
            if did_rematch or season_was_changed:
                status_db.delete_task_status_override(task_name, save_path=final_save_path_for_status)
                if final_task_name_for_status != task_name:
                    status_db.delete_task_status_override(final_task_name_for_status, save_path=final_save_path_for_status)
            elif final_task_name_for_status != task_name:
                status_db.rename_task_status_override(
                    task_name,
                    final_task_name_for_status,
                    save_path=final_save_path_for_status,
                )
        except Exception:
            pass

        try:
            sync_task_config_with_database_bindings()
        except Exception as e:
            logging.warning(f"同步绑定失败: {e}")

        try:
            notify_calendar_changed('edit_metadata')
        except Exception:
            pass

        if local_air_time_changed and old_tmdb_id:
            try:
                _trigger_airtime_reschedule('edit_metadata_local_air_time', old_tmdb_id)
            except Exception:
                pass

        # 确定最终的 tmdb_id 和 season_number，用于前端刷新
        # 只有在需要刷新元数据的情况下才返回有效的 tmdb_id 和 season_number：
        # 1. 重新匹配了 TMDB（did_rematch）
        # 2. 修改了季数（new_season_number）
        # 3. 修改了自定义海报（custom_poster_url）- 需要刷新以更新海报
        # 其他情况（如只修改任务名、内容类型、本地播出时间）不应该触发刷新
        final_tmdb_id = None
        final_season_number = None
        if did_rematch and new_tid:
            # 如果重新匹配，使用新的 tmdb_id 和 season_number
            final_tmdb_id = new_tid
            final_season_number = season_no
        elif (new_season_number is not None) and (str(new_season_number).strip() != '') and old_tmdb_id:
            # 如果只修改了季数，使用当前的 tmdb_id 和新的季数
            try:
                final_tmdb_id = old_tmdb_id
                final_season_number = int(new_season_number)
            except Exception:
                pass
        elif custom_poster_url and old_tmdb_id:
            # 如果修改了自定义海报，需要刷新以更新海报（但不需要刷新元数据）
            # 这里不返回 tmdb_id 和 season_number，因为海报更新不需要刷新元数据
            # 海报更新会通过 notify_calendar_changed('poster_updated:...') 通知前端
            pass

        msg = '元数据更新成功'
        if did_rematch:
            msg = '元数据更新成功，已重新匹配并刷新元数据'
        if custom_poster_url:
            if '已重新匹配' in msg:
                msg = '元数据更新成功，已重新匹配并刷新元数据，自定义海报已更新'
            else:
                msg = '元数据更新成功，自定义海报已更新'

        response_season = display_season_for_task(target, final_season_number)
        if response_season is None and final_season_number:
            try:
                response_season = int(final_season_number)
            except (TypeError, ValueError):
                response_season = None
        if not saved_season_name and response_season:
            try:
                season_show_id = final_tmdb_id or old_tmdb_id
                if season_show_id:
                    season_row = CalendarDB().get_season(int(season_show_id), int(response_season)) or {}
                    saved_season_name = season_row.get('season_name') or ''
            except Exception:
                pass
        if not saved_season_name and response_season:
            saved_season_name = f'第{int(response_season)}季'
        
        # 返回修改状态和需要刷新的节目信息。season_number 始终是这个任务自己的季。
        result = {
            "success": True,
            "message": msg,
            "changed": changed,
            "tmdb_id": final_tmdb_id,
            "season_number": response_season,
            "season_name": saved_season_name,
            "content_type": target.get('content_type') or ((target.get('calendar_info') or {}).get('extracted') or {}).get('content_type') or '',
            "user_manual_season": bool((target.get('calendar_info') or {}).get('user_manual_season')),
        }
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "message": f"保存失败: {str(e)}"})

# 获取节目信息（用于获取最新季数）
@app.route("/api/calendar/show_info")
def get_calendar_show_info():
    try:
        if not is_login():
            return jsonify({"success": False, "message": "未登录"})

        tmdb_id = request.args.get('tmdb_id', type=int)
        if not tmdb_id:
            return jsonify({"success": False, "message": "缺少 tmdb_id"})

        cal_db = CalendarDB()
        show = cal_db.get_show(int(tmdb_id))
        if not show:
            return jsonify({"success": False, "message": "未找到该节目"})

        return jsonify({
            "success": True,
            "data": {
                "tmdb_id": show['tmdb_id'],
                "name": show['name'],
                "year": show['year'],
                # 存储值可能为原始英文或历史派生快照，统一归一化+本地化后返回
                "status": localize_show_status(_normalize_stored_show_status(show['status'])),
                "latest_season_number": show['latest_season_number'],
                "poster_local_path": show['poster_local_path']
            }
        })
    except Exception as e:
        return jsonify({"success": False, "message": f"获取节目信息失败: {str(e)}"})


# --------- 日历刷新调度：按性能设置的周期自动刷新最新季 ---------
CALENDAR_LAST_FULL_REFRESH_META_KEY = 'last_full_refresh_at'


def get_calendar_last_full_refresh_at():
    """读取上次服务端全量 TMDB 刷新时间（unix 秒）。失败或缺失时返回 0。"""
    try:
        raw = CalendarDB().get_meta(CALENDAR_LAST_FULL_REFRESH_META_KEY)
        if raw is None or raw == '':
            return 0
        return int(float(raw))
    except Exception:
        return 0


def set_calendar_last_full_refresh_at(ts=None):
    """写入上次服务端全量 TMDB 刷新时间（unix 秒）。"""
    try:
        CalendarDB().set_meta(CALENDAR_LAST_FULL_REFRESH_META_KEY, int(ts if ts is not None else time.time()))
    except Exception:
        pass


def restart_calendar_refresh_job():
    try:
        global _calendar_refresh_last_interval
        # 读取用户配置的刷新周期（秒），默认21600秒（6小时）
        perf = config_data.get('performance', {}) if isinstance(config_data, dict) else {}
        interval_seconds = int(perf.get('calendar_refresh_interval_seconds', 21600))
        if interval_seconds <= 0:
            # 非法或关闭则移除
            try:
                scheduler.remove_job('calendar_refresh_job')
            except Exception:
                pass
            # 只在状态改变时输出日志
            if _calendar_refresh_last_interval is not None:
                logging.info("已关闭追剧日历元数据自动刷新")
                _calendar_refresh_last_interval = None
            return

        # 重置任务
        try:
            scheduler.remove_job('calendar_refresh_job')
        except Exception:
            pass

        now_ts = time.time()
        last_ts = get_calendar_last_full_refresh_at()
        run_now, delay_seconds = compute_calendar_refresh_schedule(now_ts, last_ts, interval_seconds)
        if delay_seconds is None:
            return

        if run_now:
            running = False
            try:
                running = _calendar_refresh_thread is not None and _calendar_refresh_thread.is_alive()
            except Exception:
                running = False
            tmdb_api_key = ''
            try:
                tmdb_api_key = (config_data.get('tmdb_api_key') or '').strip()
            except Exception:
                tmdb_api_key = ''
            if not running and tmdb_api_key:
                run_calendar_refresh_all_internal_wrapper()
            next_run = datetime.now() + timedelta(seconds=interval_seconds)
        else:
            next_run = datetime.now() + timedelta(seconds=delay_seconds)

        scheduler.add_job(
            run_calendar_refresh_all_internal_wrapper,
            IntervalTrigger(seconds=interval_seconds),
            id='calendar_refresh_job',
            replace_existing=True,
            misfire_grace_time=None,
            coalesce=True,
            max_instances=1,
            next_run_time=next_run,
        )
        if scheduler.state == 0:
            scheduler.start()
        # 友好提示：仅在周期变化时输出日志（避免重复输出）
        try:
            if IS_FLASK_SERVER_PROCESS:
                if _calendar_refresh_last_interval != interval_seconds:
                    logging.info(f"已启动追剧日历自动刷新，周期 {interval_seconds} 秒")
                    _calendar_refresh_last_interval = interval_seconds
        except Exception:
            pass
    except Exception as e:
        logging.warning(f"配置自动刷新任务失败: {e}")


def run_calendar_refresh_all_internal_wrapper():
    """
    追剧日历自动刷新的包装函数，用于检查上一次任务是否还在运行
    """
    global _calendar_refresh_thread
    
    logging.info(">>> 开始执行追剧日历自动刷新")
    
    # 检查上一次任务是否还在运行
    if _calendar_refresh_thread is not None:
        try:
            if _calendar_refresh_thread.is_alive():  # 线程还在运行
                logging.warning(">>> 检测到上一次追剧日历自动刷新仍在运行，将忽略并继续执行新任务")
                # 注意：Python 线程无法强制终止，只能记录警告
                # 但由于调度器会继续执行，不会阻塞后续任务
            else:  # 线程已结束（正常或异常退出）
                logging.debug(">>> 上一次追剧日历自动刷新已结束")
        except Exception as e:
            logging.warning(f">>> 检查上一次追剧日历自动刷新任务状态时出错: {e}")
        finally:
            # 无论什么情况，都清除线程对象，确保下次能正常运行
            _calendar_refresh_thread = None
    
    # 在新线程中执行任务，记录线程对象以便下次检查
    def run_in_thread():
        global _calendar_refresh_thread
        try:
            run_calendar_refresh_all_internal()
            logging.info(">>> 追剧日历自动刷新执行成功")
        except Exception as e:
            logging.error(f">>> 追剧日历自动刷新执行异常: {str(e)}")
            import traceback
            logging.error(f">>> 异常堆栈: {traceback.format_exc()}")
        finally:
            # 任务完成，清除线程对象
            _calendar_refresh_thread = None
    
    _calendar_refresh_thread = Thread(target=run_in_thread, daemon=True)
    _calendar_refresh_thread.start()
    # 不等待线程完成，让调度器认为任务已启动
    # 这样即使任务运行时间很长，也不会阻塞后续任务


def run_calendar_refresh_all_internal():
    try:
        tmdb_api_key = config_data.get('tmdb_api_key', '')
        if not tmdb_api_key:
            return
        poster_language = get_poster_language_setting()
        tmdb_service = TMDBService(tmdb_api_key, poster_language)
        db = CalendarDB()
        shows = []
        # 简单读取所有已初始化的剧目
        try:
            cur = db.conn.cursor()
            cur.execute('SELECT tmdb_id, content_type FROM shows')
            shows = cur.fetchall()
        except Exception:
            shows = []
        try:
            task_status_override_map = db.get_task_status_override_map()
        except Exception:
            task_status_override_map = {}
        try:
            task_display_cache_map = db.get_task_display_cache_map()
        except Exception:
            task_display_cache_map = {}
        any_written = False
        status_changed_any = False
        for tmdb_id, content_type in shows:
            if content_type == 'movie':
                continue
            try:
                # 只刷新仍处于 active 生命周期的任务季。
                # 任务是单季的；本季终/已完结任务不会因为节目后续新季而继续刷新。
                with app.app_context():
                    current_show = db.get_show(int(tmdb_id)) or {}
                    current_show_status = str(current_show.get('status') or '').strip()
                    # 兼容中/英两种存储形态：归一化派生快照后本地化，再判断是否终态跳过刷新
                    terminal_like = localize_show_status(_normalize_stored_show_status(current_show_status))
                    if terminal_like in ('本季终', '已完结', '已取消', '已上映'):
                        continue

                    referenced = []
                    seen_referenced = set()
                    for task in config_data.get('tasklist') or []:
                        if not isinstance(task, dict):
                            continue
                        task_match = ((task.get('calendar_info') or {}).get('match') or {})
                        task_tmdb_id = task_match.get('tmdb_id') or (task.get('calendar_info') or {}).get('tmdb_id')
                        if not task_tmdb_id or int(task_tmdb_id) != int(tmdb_id):
                            continue
                        season_number = stored_match_season(task)
                        if not season_number:
                            continue
                        task_key = (_task_name(task), _task_save_path(task))
                        override = task_status_override_map.get(task_key) or {}
                        if _valid_task_status_override(override, task_tmdb_id, season_number):
                            continue
                        cached = task_display_cache_map.get(task_key) or {}
                        season_row = db.get_season(int(task_tmdb_id), int(season_number)) or {}
                        task_content_type = 'movie' if is_movie_task(task) else (task.get('content_type') or cached.get('content_type') or '')
                        cache_is_terminal = _valid_task_display_cache(
                            cached,
                            task,
                            task_tmdb_id,
                            season_number,
                            task_content_type,
                            current_show_status,
                            season_row.get('episode_count') or 0,
                            season_row.get('season_name') or '',
                            '',
                        )
                        if cache_is_terminal:
                            continue
                        pair = int(season_number)
                        if pair not in seen_referenced:
                            referenced.append(pair)
                            seen_referenced.add(pair)
                    if not referenced:
                        continue
                    from time import time as _now
                    now_ts = int(_now())
                    for season_number in referenced:
                        season = tmdb_service.get_tv_show_episodes(int(tmdb_id), int(season_number)) or {}
                        episodes = season.get('episodes', []) or []
                        if not episodes:
                            continue
                        valid_eps = []
                        for ep in episodes:
                            try:
                                episode_number = int(ep.get('episode_number') or 0)
                                if episode_number > 0:
                                    valid_eps.append(episode_number)
                            except Exception:
                                continue
                        try:
                            db.prune_season_episodes_not_in(int(tmdb_id), int(season_number), valid_eps)
                        except Exception:
                            pass
                        for ep in episodes:
                            db.upsert_episode(
                                tmdb_id=int(tmdb_id),
                                season_number=int(season_number),
                                episode_number=int(ep.get('episode_number') or 0),
                                name=ep.get('name') or '',
                                overview=ep.get('overview') or '',
                                air_date=ep.get('air_date') or '',
                                runtime=ep.get('runtime'),
                                ep_type=(ep.get('episode_type') or ep.get('type')),
                                updated_at=now_ts,
                            )
                            any_written = True
                        try:
                            season_name_raw = season.get('name') or ''
                            season_name = tmdb_service.process_season_name(season_name_raw)
                        except Exception:
                            season_name = season.get('name') or ''
                        db.upsert_season(
                            int(tmdb_id),
                            int(season_number),
                            len(valid_eps),
                            f"/tv/{tmdb_id}/season/{season_number}",
                            season_name,
                        )
                        # 如果有 Trakt 的源时间/时区，计算每集的本地播出日期并更新 air_date_local
                        # 如果没有时区信息，将 air_date_local 设置为与 air_date 相同的值
                        update_episodes_air_date_local(db, int(tmdb_id), int(season_number), episodes)
                    try:
                        db.touch_show_refreshed_at(int(tmdb_id), now_ts)
                    except Exception:
                        pass

                    # 新增：节目状态变更检测与更新（存 TMDB 原始状态；本季终/播出中由读取侧按真实季实时判定。
                    # 旧数据存的是当时的派生快照/本地化值，与原始状态不一致时一并迁移为原始值）
                    try:
                        existing_show = db.get_show(int(tmdb_id)) or {}
                        raw_details = tmdb_service.get_tv_show_details(int(tmdb_id)) or {}
                        raw_status = (raw_details.get('status') or '')

                        old_status = (existing_show or {}).get('status') or ''
                        if raw_status and raw_status != old_status:
                            # 仅更新 status 等必要字段，其他沿用原值
                            db.upsert_show(
                                tmdb_id=int(tmdb_id),
                                name=(existing_show or {}).get('name') or '',
                                year=(existing_show or {}).get('year') or '',
                                status=raw_status,
                                poster_local_path=(existing_show or {}).get('poster_local_path') or '',
                                latest_season_number=int((existing_show or {}).get('latest_season_number') or 1),
                                last_refreshed_at=now_ts,
                                bound_task_names=(existing_show or {}).get('bound_task_names') or '',
                                content_type=(existing_show or {}).get('content_type') or '',
                                is_custom_poster=int((existing_show or {}).get('is_custom_poster') or 0),
                            )
                            status_changed_any = True
                    except Exception:
                        # 状态更新失败不影响整体刷新
                        pass
            except Exception as e:
                logging.warning(f"自动刷新失败 tmdb_id={tmdb_id}: {e}")
        try:
            set_calendar_last_full_refresh_at()
        except Exception:
            pass
        try:
            if any_written:
                notify_calendar_changed('auto_refresh')
            if status_changed_any:
                notify_calendar_changed('status_updated')
        except Exception:
            pass
        try:
            _trigger_airtime_reschedule('auto_refresh')
        except Exception:
            pass
    except Exception as e:
        logging.warning(f"自动刷新任务异常: {e}")


def restart_emby_refresh_job():
    """Emby 媒体库数据定时拉取任务"""
    try:
        global _emby_refresh_last_interval
        perf = config_data.get('performance', {}) if isinstance(config_data, dict) else {}
        interval_seconds = int(perf.get('emby_library_refresh_interval_seconds', DEFAULT_EMBY_REFRESH_SECONDS))
        if interval_seconds <= 0:
            try:
                scheduler.remove_job('emby_refresh_job')
            except Exception:
                pass
            if _emby_refresh_last_interval is not None:
                logging.info("已关闭 Emby 媒体库自动拉取")
                _emby_refresh_last_interval = None
            return
        try:
            scheduler.remove_job('emby_refresh_job')
        except Exception:
            pass
        scheduler.add_job(
            run_emby_refresh_wrapper,
            IntervalTrigger(seconds=interval_seconds),
            id='emby_refresh_job',
            replace_existing=True,
            misfire_grace_time=None,
            coalesce=True,
            max_instances=1,
        )
        if scheduler.state == 0:
            scheduler.start()
        try:
            if IS_FLASK_SERVER_PROCESS:
                if _emby_refresh_last_interval != interval_seconds:
                    logging.info(f"已启动 Emby 媒体库自动拉取，周期 {interval_seconds} 秒")
                    _emby_refresh_last_interval = interval_seconds
        except Exception:
            pass
    except Exception as e:
        logging.warning(f"配置 Emby 媒体库自动拉取任务失败: {e}")


def run_emby_refresh_wrapper():
    """Emby 媒体库缓存自动拉取的包装函数"""
    global _emby_refresh_thread
    logging.info(">>> 开始执行 Emby 媒体库自动拉取")
    if _emby_refresh_thread is not None:
        try:
            if _emby_refresh_thread.is_alive():
                logging.warning(">>> 检测到上一次 Emby 媒体库自动拉取仍在运行，将忽略本次执行")
                return
        except Exception as e:
            logging.warning(f">>> 检查上一次 Emby 媒体库自动拉取状态时出错: {e}")
        finally:
            _emby_refresh_thread = None

    def run_in_thread():
        global _emby_refresh_thread
        try:
            run_emby_refresh_internal()
            logging.info(">>> Emby 媒体库自动拉取执行成功")
        except Exception as e:
            logging.error(f">>> Emby 媒体库自动拉取执行异常: {str(e)}")
            import traceback
            logging.error(f">>> 异常堆栈: {traceback.format_exc()}")
        finally:
            _emby_refresh_thread = None

    _emby_refresh_thread = Thread(target=run_in_thread, daemon=True)
    _emby_refresh_thread.start()


def run_emby_refresh_internal():
    """执行 Emby 媒体库数据拉取并写入本地缓存"""
    try:
        emby_svc = EmbyService.from_config(config_data)
        if not emby_svc.is_configured():
            logging.info("Emby 未配置，跳过媒体库拉取")
            return
        db = CalendarDB()
        result = emby_svc.refresh_local_cache(db)
        if result.get('success'):
            logging.info(f"Emby 媒体库缓存更新完成: {result.get('message', '')}")
        else:
            logging.warning(f"Emby 媒体库缓存更新失败: {result.get('message', '')}")
        try:
            db.close()
        except Exception:
            pass
    except Exception as e:
        logging.warning(f"Emby 媒体库拉取任务异常: {e}")


def restart_feiniu_refresh_job():
    """飞牛影视媒体库数据定时拉取任务"""
    try:
        global _feiniu_refresh_last_interval
        perf = config_data.get('performance', {}) if isinstance(config_data, dict) else {}
        interval_seconds = int(perf.get('feiniu_library_refresh_interval_seconds', DEFAULT_FEINIU_REFRESH_SECONDS))
        if interval_seconds <= 0:
            try:
                scheduler.remove_job('feiniu_refresh_job')
            except Exception:
                pass
            if _feiniu_refresh_last_interval is not None:
                logging.info("已关闭飞牛影视媒体库自动拉取")
                _feiniu_refresh_last_interval = None
            return
        try:
            scheduler.remove_job('feiniu_refresh_job')
        except Exception:
            pass
        scheduler.add_job(
            run_feiniu_refresh_wrapper,
            IntervalTrigger(seconds=interval_seconds),
            id='feiniu_refresh_job',
            replace_existing=True,
            misfire_grace_time=None,
            coalesce=True,
            max_instances=1,
        )
        if scheduler.state == 0:
            scheduler.start()
        try:
            if IS_FLASK_SERVER_PROCESS:
                if _feiniu_refresh_last_interval != interval_seconds:
                    logging.info(f"已启动飞牛影视媒体库自动拉取，周期 {interval_seconds} 秒")
                    _feiniu_refresh_last_interval = interval_seconds
        except Exception:
            pass
    except Exception as e:
        logging.warning(f"配置飞牛影视媒体库自动拉取任务失败: {e}")


def run_feiniu_refresh_wrapper():
    """飞牛影视媒体库缓存自动拉取的包装函数"""
    global _feiniu_refresh_thread
    logging.info(">>> 开始执行飞牛影视媒体库自动拉取")
    if _feiniu_refresh_thread is not None:
        try:
            if _feiniu_refresh_thread.is_alive():
                logging.warning(">>> 检测到上一次飞牛影视媒体库自动拉取仍在运行，将忽略本次执行")
                return
        except Exception as e:
            logging.warning(f">>> 检查上一次飞牛影视媒体库自动拉取状态时出错: {e}")
        finally:
            _feiniu_refresh_thread = None

    def run_in_thread():
        global _feiniu_refresh_thread
        try:
            run_feiniu_refresh_internal()
            logging.info(">>> 飞牛影视媒体库自动拉取执行成功")
        except Exception as e:
            logging.error(f">>> 飞牛影视媒体库自动拉取执行异常: {str(e)}")
            import traceback
            logging.error(f">>> 异常堆栈: {traceback.format_exc()}")
        finally:
            _feiniu_refresh_thread = None

    _feiniu_refresh_thread = Thread(target=run_in_thread, daemon=True)
    _feiniu_refresh_thread.start()


def run_feiniu_refresh_internal():
    """执行飞牛影视媒体库数据拉取并写入本地缓存"""
    try:
        feiniu_svc = FeiniuService.from_config(config_data)
        if not feiniu_svc.is_configured():
            logging.info("飞牛影视未配置，跳过媒体库拉取")
            return
        db = CalendarDB()
        try:
            result = feiniu_svc.refresh_local_cache(db)
        finally:
            try:
                db.close()
            except Exception:
                pass
        if result.get('success'):
            logging.info(f"飞牛影视媒体库缓存更新完成: {result.get('message', '')}")
        else:
            logging.warning(f"飞牛影视媒体库缓存更新失败: {result.get('message', '')}")
    except Exception as e:
        logging.warning(f"飞牛影视媒体库拉取任务异常: {e}")


# 本地缓存读取：获取最新一季的本地剧集数据
@app.route("/api/calendar/episodes_local")
def get_calendar_episodes_local():
    """获取本地剧集数据（优化版：添加缓存机制）"""
    global _calendar_episodes_cache
    
    try:
        # 检查缓存是否有效
        current_time = time.time()
        tmdb_id = request.args.get('tmdb_id')
        cache_key = f'episodes_data_{tmdb_id or "all"}'
        
        with _calendar_episodes_cache_lock:
            # 检查缓存是否存在且未过期
            if cache_key in _calendar_episodes_cache:
                cache_data, cache_time = _calendar_episodes_cache[cache_key]
                if current_time - cache_time < _calendar_episodes_cache_ttl:
                    # 缓存有效，直接返回
                    return jsonify(cache_data)
        
        db = CalendarDB()
        # 建立 tmdb_id -> 任务信息 映射，用于前端筛选（任务名/类型）
        tmdb_to_taskinfo = {}
        try:
            tasks = config_data.get('tasklist', [])
            for t in tasks:
                cal = (t.get('calendar_info') or {})
                match = (cal.get('match') or {})
                extracted = (cal.get('extracted') or {})
                tid = match.get('tmdb_id')
                if tid:
                    tmdb_to_taskinfo[int(tid)] = {
                        'task_name': t.get('taskname') or t.get('task_name') or '',
                        'save_path': _task_save_path(t),
                        'content_type': extracted.get('content_type') or extracted.get('type') or 'other',
                        'progress': {}
                    }
            # 若未能建立完整映射，尝试基于 shows 表名称与任务 extracted.show_name 做一次兜底绑定
            if not tmdb_to_taskinfo:
                try:
                    cur = db.conn.cursor()
                    cur.execute('SELECT tmdb_id, name FROM shows')
                    rows = cur.fetchall() or []
                    for tid, name in rows:
                        name = name or ''
                        # 找到名称一致的任务
                        tgt = next((t for t in tasks if ((t.get('calendar_info') or {}).get('extracted') or {}).get('show_name') == name), None)
                        if tgt:
                            extracted = ((tgt.get('calendar_info') or {}).get('extracted') or {})
                            tmdb_to_taskinfo[int(tid)] = {
                                'task_name': tgt.get('taskname') or tgt.get('task_name') or '',
                                'save_path': _task_save_path(tgt),
                                'content_type': extracted.get('content_type') or extracted.get('type') or 'other',
                                'progress': {}
                            }
                except Exception:
                    pass
        except Exception:
            tmdb_to_taskinfo = {}
        # 读取任务最新转存文件，构建 save_path -> 解析进度 映射。
        # 同名多季任务不能再按 task_name 分组。
        progress_by_task = {}
        try:
            # 直接读取数据库，避免依赖登录校验的接口调用
            extractor = TaskExtractor()
            rdb = RecordDB()
            cursor = rdb.conn.cursor()
            latest_files = {}
            task_name_counts = {}
            for configured_task in tasks:
                configured_name = _task_name(configured_task)
                if configured_name:
                    task_name_counts[configured_name] = task_name_counts.get(configured_name, 0) + 1
            for configured_task in tasks:
                task_name = _task_name(configured_task)
                latest_time, best_file = _latest_transfer_for_task(
                    cursor, configured_task, task_name_counts.get(task_name, 1)
                )
                if latest_time and best_file:
                    file_name_without_ext = os.path.splitext(best_file)[0]
                    processed_name = process_season_episode_info(file_name_without_ext, task_name)
                    task_path = _task_save_path(configured_task)
                    latest_files[task_path or task_name] = processed_name
            rdb.close()
            for tname, latest in (latest_files or {}).items():
                parsed = extractor.extract_progress_from_latest_file(latest)
                if parsed and (parsed.get('episode_number') or parsed.get('air_date')):
                    progress_by_task[tname] = parsed
        except Exception:
            progress_by_task = {}

        # 获取日历时区模式配置
        calendar_timezone_mode = config_data.get('calendar_timezone_mode', 'original')

        # 统一获取当前本地时间，用于批量计算 is_aired 保持与后端统计逻辑一致
        try:
            from zoneinfo import ZoneInfo as _ZoneInfo
            local_tz = _ZoneInfo(_get_local_timezone())
            now_local_dt = datetime.now(local_tz)
        except Exception:
            now_local_dt = datetime.now()
        
        # 批量计算 is_aired 的辅助函数（避免重复数据库查询）
        def batch_compute_is_aired(episodes_list, db_instance):
            """批量计算所有集的 is_aired，复用数据库连接和批量查询优化性能"""
            if not episodes_list:
                return
            try:
                # 收集所有需要查询的 (tmdb_id, season_number, episode_number) 三元组
                episode_keys = []
                for e in episodes_list:
                    try:
                        tmdb_id_i = int(e.get('tmdb_id'))
                        season_no_i = int(e.get('season_number'))
                        ep_no = int(e.get('episode_number'))
                        episode_keys.append((tmdb_id_i, season_no_i, ep_no, e))
                    except Exception:
                        continue
                
                if not episode_keys:
                    return
                
                # 批量查询所有集的 air_date_local（一次性查询）
                cur = db_instance.conn.cursor()
                air_dates_map = {}
                try:
                    # SQLite 不支持元组 IN，使用 OR 条件组合（性能仍然比逐集查询好很多）
                    if len(episode_keys) <= 500:  # 限制批量大小，避免 SQL 过长
                        conditions = []
                        params = []
                        for tmdb_id_i, season_no_i, ep_no, _ in episode_keys:
                            conditions.append("(tmdb_id=? AND season_number=? AND episode_number=?)")
                            params.extend([tmdb_id_i, season_no_i, ep_no])
                        sql = f"""
                            SELECT tmdb_id, season_number, episode_number, air_date_local
                            FROM episodes
                            WHERE {' OR '.join(conditions)}
                        """
                        cur.execute(sql, params)
                        for row in cur.fetchall():
                            tmdb_id_i, season_no_i, ep_no, air_date_local = row
                            air_dates_map[(int(tmdb_id_i), int(season_no_i), int(ep_no))] = air_date_local
                    else:
                        # 如果集数太多，分批查询（每批500个）
                        batch_size = 500
                        for i in range(0, len(episode_keys), batch_size):
                            batch = episode_keys[i:i + batch_size]
                            conditions = []
                            params = []
                            for tmdb_id_i, season_no_i, ep_no, _ in batch:
                                conditions.append("(tmdb_id=? AND season_number=? AND episode_number=?)")
                                params.extend([tmdb_id_i, season_no_i, ep_no])
                            sql = f"""
                                SELECT tmdb_id, season_number, episode_number, air_date_local
                                FROM episodes
                                WHERE {' OR '.join(conditions)}
                            """
                            cur.execute(sql, params)
                            for row in cur.fetchall():
                                tmdb_id_i, season_no_i, ep_no, air_date_local = row
                                air_dates_map[(int(tmdb_id_i), int(season_no_i), int(ep_no))] = air_date_local
                except Exception:
                    # 如果批量查询失败，回退到逐集查询（兼容性）
                    for tmdb_id_i, season_no_i, ep_no, _ in episode_keys:
                        try:
                            cur.execute(
                                "SELECT air_date_local FROM episodes WHERE tmdb_id=? AND season_number=? AND episode_number=?",
                                (tmdb_id_i, season_no_i, ep_no)
                            )
                            row = cur.fetchone()
                            if row:
                                air_dates_map[(tmdb_id_i, season_no_i, ep_no)] = row[0]
                        except Exception:
                            pass
                
                # 批量查询所有节目的播出时间配置（一次性查询，避免重复）
                unique_tmdb_ids = list(set([k[0] for k in episode_keys]))
                schedules_map = {}
                try:
                    if unique_tmdb_ids:
                        placeholders = ','.join(['?' for _ in unique_tmdb_ids])
                        cur.execute(
                            f"SELECT tmdb_id, local_air_time FROM shows WHERE tmdb_id IN ({placeholders})",
                            unique_tmdb_ids
                        )
                        for row in cur.fetchall():
                            schedules_map[int(row[0])] = (row[1] or '').strip() or None
                except Exception:
                    # 回退到逐节目查询（使用 get_show_air_schedule 获取完整配置）
                    for tmdb_id_i in unique_tmdb_ids:
                        try:
                            schedule = db_instance.get_show_air_schedule(tmdb_id_i) or {}
                            schedules_map[tmdb_id_i] = (schedule.get('local_air_time') or '').strip() or None
                        except Exception:
                            schedules_map[tmdb_id_i] = None
                
                # 获取全局播出集数刷新时间（只需获取一次）
                perf = config_data.get("performance", {}) if isinstance(config_data, dict) else {}
                refresh_time_str = perf.get("aired_refresh_time", "00:00")
                
                # 在内存中批量计算 is_aired，并同时为前端注入节目级播出时间（local_air_time）
                for tmdb_id_i, season_no_i, ep_no, episode_obj in episode_keys:
                    try:
                        air_date_local = air_dates_map.get((tmdb_id_i, season_no_i, ep_no))
                        if not air_date_local:
                            episode_obj['is_aired'] = False
                            continue
                        
                        # 获取节目级播出时间
                        local_air_time = schedules_map.get(tmdb_id_i)
                        # 将节目级播出时间原样注入到每一集对象中，供前端悬停提示展示
                        # 仅在存在节目级配置时注入；若配置为空则保持该字段缺失，前端仍按原逻辑不显示时间
                        if local_air_time:
                            episode_obj['local_air_time'] = local_air_time
                        time_to_use = local_air_time if local_air_time else refresh_time_str
                        
                        # 解析时间（HH:MM）
                        hh, mm = 0, 0
                        try:
                            parts = str(time_to_use).split(":")
                            if len(parts) == 2:
                                hh = int(parts[0])
                                mm = int(parts[1])
                        except Exception:
                            hh, mm = 0, 0
                        
                        # 组合日期和时间，与当前时间比较
                        dt_str = f"{air_date_local} {hh:02d}:{mm:02d}:00"
                        dt_ep_local = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
                        if getattr(now_local_dt, "tzinfo", None) is not None:
                            dt_ep_local = dt_ep_local.replace(tzinfo=now_local_dt.tzinfo)
                        episode_obj['is_aired'] = dt_ep_local.timestamp() <= now_local_dt.timestamp()
                    except Exception:
                        episode_obj['is_aired'] = False
            except Exception:
                # 如果批量计算失败，回退到逐集调用 is_episode_aired（兼容性保证）
                for e in episodes_list:
                    try:
                        tmdb_id_i = int(e.get('tmdb_id'))
                        season_no_i = int(e.get('season_number'))
                        ep_no = int(e.get('episode_number'))
                        e['is_aired'] = bool(is_episode_aired(tmdb_id_i, season_no_i, ep_no, now_local_dt))
                    except Exception:
                        e['is_aired'] = False
        
        if tmdb_id:
            show = db.get_show(int(tmdb_id))
            if not show:
                return jsonify({'success': True, 'data': {'episodes': [], 'total': 0}})
            eps = db.list_latest_season_episodes(int(tmdb_id), int(show['latest_season_number']))
            # 根据 calendar_timezone_mode 选择使用 air_date 还是 air_date_local
            # air_date_local 应该已经包含了偏移值，直接使用即可
            for e in eps:
                if calendar_timezone_mode == 'local' and e.get('air_date_local'):
                    e['display_air_date'] = e['air_date_local']
                else:
                    e['display_air_date'] = e.get('air_date') or ''
                # 补充 tmdb_id 和 season_number（批量计算需要）
                e['tmdb_id'] = int(tmdb_id)
                e['season_number'] = int(show['latest_season_number'])
            # 批量计算 is_aired（优化性能）
            batch_compute_is_aired(eps, db)
            # 注入任务信息与标准化进度
            info = tmdb_to_taskinfo.get(int(tmdb_id))
            if info:
                for e in eps:
                    e['task_info'] = info
                    # 合并标准化进度
                    tname = info.get('task_name') or ''
                    task_path = info.get('save_path') or ''
                    p = progress_by_task.get(task_path) or progress_by_task.get(tname)
                    if p:
                        e['task_info']['progress'] = p
            result_data = {'success': True, 'data': {'episodes': eps, 'total': len(eps), 'show': show}}
            
            # 更新缓存
            with _calendar_episodes_cache_lock:
                _calendar_episodes_cache[cache_key] = (result_data, current_time)
            
            return jsonify(result_data)
        else:
            # 返回全部最新季汇总（供周视图合并展示）
            eps = db.list_all_latest_episodes()
            # 根据 calendar_timezone_mode 选择使用 air_date 还是 air_date_local
            # air_date_local 应该已经包含了偏移值，直接使用即可
            for e in eps:
                if calendar_timezone_mode == 'local' and e.get('air_date_local'):
                    e['display_air_date'] = e['air_date_local']
                else:
                    e['display_air_date'] = e.get('air_date') or ''
            # 批量计算 is_aired（优化性能）
            batch_compute_is_aired(eps, db)
            for e in eps:
                info = tmdb_to_taskinfo.get(int(e.get('tmdb_id')))
                if info:
                    e['task_info'] = info
                    tname = info.get('task_name') or ''
                    task_path = info.get('save_path') or ''
                    p = progress_by_task.get(task_path) or progress_by_task.get(tname)
                    if p:
                        e['task_info']['progress'] = p
            result_data = {'success': True, 'data': {'episodes': eps, 'total': len(eps)}}
            
            # 更新缓存
            with _calendar_episodes_cache_lock:
                _calendar_episodes_cache[cache_key] = (result_data, current_time)
            
            return jsonify(result_data)
    except Exception as e:
        # 如果出错，尝试返回缓存数据（如果有）
        with _calendar_episodes_cache_lock:
            if cache_key in _calendar_episodes_cache:
                cache_data, _ = _calendar_episodes_cache[cache_key]
                logging.warning(f'获取本地剧集数据失败，返回缓存数据: {str(e)}')
                return jsonify(cache_data)
        
        # 没有缓存，返回错误
        return jsonify({'success': False, 'message': f'读取本地剧集失败: {str(e)}', 'data': {'episodes': [], 'total': 0}})


# 清理缓存：按 tmdb_id 删除对应剧目的所有本地缓存
@app.route("/api/calendar/purge_tmdb", methods=["POST"])
def purge_calendar_tmdb():
    try:
        tmdb_id = request.args.get('tmdb_id') or (request.json or {}).get('tmdb_id')
        if not tmdb_id:
            return jsonify({'success': False, 'message': '缺少 tmdb_id'})
        force = False
        try:
            fv = request.args.get('force') or (request.json or {}).get('force')
            force = True if str(fv).lower() in ('1', 'true', 'yes') else False
        except Exception:
            force = False
        ok = purge_calendar_by_tmdb_id_internal(int(tmdb_id), force=force)
        try:
            if ok:
                notify_calendar_changed('purge_tmdb')
        except Exception:
            pass
        return jsonify({'success': ok})
    except Exception as e:
        return jsonify({'success': False, 'message': f'清理失败: {str(e)}'})


# 清理缓存：按任务名查找 config 中的 tmdb_id 并清理
@app.route("/api/calendar/purge_by_task", methods=["POST"])
def purge_calendar_by_task():
    try:
        task_name = request.args.get('task_name') or (request.json or {}).get('task_name')
        if not task_name:
            return jsonify({'success': False, 'message': '缺少 task_name'})
        force = False
        try:
            fv = request.args.get('force') or (request.json or {}).get('force')
            force = True if str(fv).lower() in ('1', 'true', 'yes') else False
        except Exception:
            force = False
        save_path = request.args.get('save_path') or (request.json or {}).get('save_path') or ''
        # 在配置中查找对应任务
        tasks = config_data.get('tasklist', [])
        target = next((t for t in tasks if t.get('taskname') == task_name or t.get('task_name') == task_name), None)
        if not target:
            # 任务已不在配置中：按任务名兜底清理任务级数据（指标/快照/转存记录）
            _purge_task_state_safe(task_name, save_path or None)
            # 若任务不存在，但用户希望强制清理：尝试按 tmdb_id 反查无引用 show 并清理（更安全）
            if force:
                # 扫描 shows 表，删除未被任何任务引用的记录（孤儿）
                purged = purge_orphan_calendar_shows_internal()
                try:
                    if purged > 0:
                        notify_calendar_changed('purge_orphans')
                except Exception:
                    pass
                return jsonify({'success': True, 'message': f'任务不存在，已强制清理孤儿记录 {purged} 条'})
            return jsonify({'success': True, 'message': '任务不存在，视为已清理'})
        # 删除任务前的任务级数据清理：指标/终态快照/手动状态与转存记录一并移除，
        # 避免残留数据被同名/同路径的新任务继承（进度串数据）
        remaining_tasks = [t for t in tasks if t is not target]
        _purge_task_state_safe(
            task_name,
            save_path or target.get('savepath') or target.get('save_path') or '',
            remaining_tasks=remaining_tasks,
        )
        cal = (target or {}).get('calendar_info') or {}
        tmdb_id = cal.get('match', {}).get('tmdb_id') or cal.get('tmdb_id')
        if not tmdb_id:
            return jsonify({'success': True, 'message': '任务未绑定 tmdb_id，无需清理'})
        ok = purge_calendar_by_tmdb_id_internal(int(tmdb_id), force=force)
        try:
            if ok:
                notify_calendar_changed('purge_by_task')
        except Exception:
            pass
        return jsonify({'success': ok})
    except Exception as e:
        return jsonify({'success': False, 'message': f'清理失败: {str(e)}'})

@app.route("/api/calendar/purge_by_tasks", methods=["POST"])
def purge_calendar_by_tasks():
    """批量删除任务前的日历数据清理：一次请求清理多个任务，替代逐任务调用 purge_by_task。"""
    try:
        raw_items = (request.json or {}).get('task_names') or []
        if not isinstance(raw_items, list) or not raw_items:
            return jsonify({'success': False, 'message': '缺少 task_names'})
        # 兼容两种形式：纯任务名列表，或 {task_name, save_path} 对象列表（带路径可精确清理）
        items = []
        for raw in raw_items:
            if isinstance(raw, dict):
                name = raw.get('task_name') or raw.get('taskname')
                if name:
                    items.append((str(name), raw.get('save_path') or raw.get('savepath') or ''))
            elif raw:
                items.append((str(raw), ''))
        if not items:
            return jsonify({'success': False, 'message': '缺少 task_names'})
        name_set = {name for name, _ in items}
        tasks = config_data.get('tasklist', [])
        remaining_tasks = [t for t in tasks if (t.get('taskname') or t.get('task_name')) not in name_set]
        # 任务级数据清理：指标/终态快照/手动状态与转存记录一并移除，
        # 避免残留数据被同名/同路径的新任务继承（进度串数据）
        for name, path in items:
            _purge_task_state_safe(name, path or None, remaining_tasks=remaining_tasks)
        # 多个任务可能绑定同一部剧（tmdb_id 相同），去重后清理一次即可
        tmdb_ids = set()
        for t in tasks:
            name = t.get('taskname') or t.get('task_name')
            if name not in name_set:
                continue
            cal = t.get('calendar_info') or {}
            tmdb_id = cal.get('match', {}).get('tmdb_id') or cal.get('tmdb_id')
            if tmdb_id:
                try:
                    tmdb_ids.add(int(tmdb_id))
                except (TypeError, ValueError):
                    continue
        purged = 0
        failed = 0
        for tmdb_id in tmdb_ids:
            try:
                if purge_calendar_by_tmdb_id_internal(tmdb_id, force=False):
                    purged += 1
                else:
                    failed += 1
            except Exception:
                failed += 1
        try:
            if purged > 0:
                notify_calendar_changed('purge_by_task')
        except Exception:
            pass
        message = f'已清理 {purged} 部剧的日历数据'
        if failed > 0:
            message += f'，{failed} 部清理失败'
        return jsonify({'success': True, 'message': message, 'purged_count': purged})
    except Exception as e:
        return jsonify({'success': False, 'message': f'批量清理失败: {str(e)}'})
# 影视发现 API 路由

def _normalize_tmdb_search_item(item, media_type):
    """将 TMDB 搜索结果转换为影视发现页使用的统一卡片结构。"""
    try:
        tmdb_id = int(item.get('id'))
    except (TypeError, ValueError):
        return None

    if media_type == 'movie':
        title = (item.get('title') or item.get('original_title') or '').strip()
        date = item.get('release_date') or ''
        label = '电影'
    else:
        title = (item.get('name') or item.get('original_name') or '').strip()
        date = item.get('first_air_date') or ''
        label = '剧集'

    if not title:
        return None

    year = str(date)[:4] if date else ''
    poster_path = item.get('poster_path') or ''
    poster_url = f'https://image.tmdb.org/t/p/w500{poster_path}' if poster_path else ''
    vote_average = item.get('vote_average')
    rating = {'value': vote_average} if vote_average not in (None, '', 0, 0.0) else None

    return {
        # 电影和剧集的 TMDB ID 可能相同，卡片 key 需要带上媒体类型。
        'id': f'tmdb-{media_type}-{tmdb_id}',
        'tmdb_id': tmdb_id,
        'media_type': media_type,
        'content_type': 'movie' if media_type == 'movie' else 'tv',
        'title': title,
        'original_title': item.get('original_title') or item.get('original_name') or '',
        'year': year,
        'url': f'https://www.themoviedb.org/{media_type}/{tmdb_id}',
        'pic': {'normal': poster_url},
        'rating': rating,
        'card_subtitle': f"{year or '未知年份'} / {label}",
        'overview': item.get('overview') or '',
        'source': 'tmdb',
    }


@app.route('/api/tmdb/search')
def search_tmdb_discovery():
    """搜索 TMDB 中的电影或剧集，供影视发现页直接创建任务。"""
    if not is_login():
        return jsonify({'success': False, 'message': '未登录'}), 401

    query = str(request.args.get('query', '') or '').strip()
    if not query:
        return jsonify({'success': False, 'message': '请输入影视名称'}), 400
    if len(query) > 120:
        return jsonify({'success': False, 'message': '搜索关键词不能超过 120 个字符'}), 400

    media_type = str(request.args.get('type', 'all') or 'all').strip().lower()
    if media_type not in ('all', 'movie', 'tv'):
        return jsonify({'success': False, 'message': '不支持的影视类型'}), 400

    try:
        limit = int(request.args.get('limit', 20))
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, 50))

    tmdb_api_key = (config_data.get('tmdb_api_key') or '').strip()
    if not tmdb_api_key:
        return jsonify({'success': False, 'message': '请先在系统配置中填写 TMDB API 密钥'}), 400

    tmdb_service = TMDBService(tmdb_api_key, get_poster_language_setting())
    page_count = max(1, (limit + 19) // 20)
    results = []
    seen = set()

    for page in range(1, page_count + 1):
        if media_type == 'movie':
            raw_items = tmdb_service.search_movies(query, page)
        elif media_type == 'tv':
            raw_items = tmdb_service.search_tv_shows(query, page)
        else:
            raw_items = tmdb_service.search_multi(query, page)

        for raw_item in raw_items:
            item_media_type = media_type if media_type != 'all' else raw_item.get('media_type')
            if item_media_type not in ('movie', 'tv'):
                continue
            normalized = _normalize_tmdb_search_item(raw_item, item_media_type)
            if not normalized:
                continue
            key = (normalized['media_type'], normalized['tmdb_id'])
            if key in seen:
                continue
            seen.add(key)
            results.append(normalized)
            if len(results) >= limit:
                break
        if len(results) >= limit:
            break

    tmdb_error = getattr(tmdb_service, 'last_error', None)
    if not results and tmdb_error:
        message = tmdb_error
        status_code = 400 if 'API 密钥' in message else 502
        return jsonify({
            'success': False,
            'message': message,
            'data': {'items': []},
        }), status_code

    return jsonify({
        'success': True,
        'data': {
            'items': results,
            'total': len(results),
            'query': query,
        }
    })


# 豆瓣API路由

# 通用电影接口
@app.route("/api/douban/movie/recent_hot")
def get_movie_recent_hot():
    """获取电影榜单 - 通用接口"""
    try:
        category = request.args.get('category', '热门')
        type_param = request.args.get('type', '全部')
        limit = int(request.args.get('limit', 20))
        start = int(request.args.get('start', 0))

        # 映射category到main_category
        category_mapping = {
            '热门': 'movie_hot',
            '最新': 'movie_latest',
            '豆瓣高分': 'movie_top',
            '冷门佳片': 'movie_underrated'
        }

        main_category = category_mapping.get(category, 'movie_hot')
        result = douban_service.get_list_data(main_category, type_param, limit, start)

        return jsonify(result)
    except Exception as e:
        return jsonify({
            'success': False,
            'message': f'获取电影榜单失败: {str(e)}',
            'data': {'items': []}
        })

@app.route("/api/douban/movie/<movie_type>/<sub_category>")
def get_movie_list(movie_type, sub_category):
    """获取电影榜单"""
    try:
        limit = int(request.args.get('limit', 20))
        start = int(request.args.get('start', 0))

        main_category = f"movie_{movie_type}"
        result = douban_service.get_list_data(main_category, sub_category, limit, start)

        return jsonify(result)
    except Exception as e:
        return jsonify({
            'success': False,
            'message': f'获取电影榜单失败: {str(e)}',
            'data': {'items': []}
        })


# 通用电视剧接口
@app.route("/api/douban/tv/recent_hot")
def get_tv_recent_hot():
    """获取电视剧榜单 - 通用接口"""
    try:
        category = request.args.get('category', 'tv')
        type_param = request.args.get('type', 'tv')
        limit = int(request.args.get('limit', 20))
        start = int(request.args.get('start', 0))

        # 映射category到main_category
        if category == 'tv':
            main_category = 'tv_drama'
        elif category == 'show':
            main_category = 'tv_variety'
        elif category == 'tv_drama':
            main_category = 'tv_drama'
        elif category == 'tv_variety':
            main_category = 'tv_variety'
        else:
            main_category = 'tv_drama'

        result = douban_service.get_list_data(main_category, type_param, limit, start)

        return jsonify(result)
    except Exception as e:
        return jsonify({
            'success': False,
            'message': f'获取电视剧榜单失败: {str(e)}',
            'data': {'items': []}
        })

@app.route("/api/douban/tv/<tv_type>/<sub_category>")
def get_tv_list(tv_type, sub_category):
    """获取电视剧/综艺榜单"""
    try:
        limit = int(request.args.get('limit', 20))
        start = int(request.args.get('start', 0))

        main_category = f"tv_{tv_type}"
        result = douban_service.get_list_data(main_category, sub_category, limit, start)

        return jsonify(result)
    except Exception as e:
        return jsonify({
            'success': False,
            'message': f'获取电视剧榜单失败: {str(e)}',
            'data': {'items': []}
        })


@app.route("/api/proxy/douban-image")
def proxy_douban_image():
    """代理豆瓣图片请求，设置正确的 Referer 头以绕过防盗链限制"""
    try:
        image_url = request.args.get('url')
        if not image_url:
            return Response('缺少图片URL参数', status=400, mimetype='text/plain')
        
        # 验证URL是否为豆瓣图片地址
        if not (image_url.startswith('http://') or image_url.startswith('https://')):
            return Response('无效的图片URL', status=400, mimetype='text/plain')
        
        # 检查是否为豆瓣图片域名（douban.com, doubanio.com等）
        douban_domains = ['douban.com', 'doubanio.com']
        is_douban_image = any(domain in image_url for domain in douban_domains)
        
        if not is_douban_image:
            # 如果不是豆瓣图片，可以选择直接重定向或拒绝
            # 这里我们选择直接代理，但不设置Referer
            headers = {
                'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 14_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/14.0 Mobile/15E148 Safari/604.1'
            }
        else:
            # 豆瓣图片需要设置Referer为豆瓣域名
            headers = {
                'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 14_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/14.0 Mobile/15E148 Safari/604.1',
                'Referer': 'https://movie.douban.com/'
            }
        
        # 请求图片（带全局并发限制与有限次重试，缓解瞬时高并发和临时网络抖动）
        max_retries = 3  # 总共尝试 1 + 3 次
        response = None
        last_exc = None
        # 全局信号量：限制同时向豆瓣发起的请求数量
        with _douban_proxy_semaphore:
            for attempt in range(max_retries + 1):
                try:
                    response = requests.get(image_url, headers=headers, timeout=10, stream=True)
                    break
                except (requests.exceptions.ConnectionError, requests.exceptions.ReadTimeout) as e:
                    last_exc = e
                    # 最后一轮仍失败则抛出，由外层捕获并记录日志
                    if attempt >= max_retries:
                        raise
                    # 简单退避等待一小段时间再重试
                    time.sleep(0.5 * (attempt + 1))

        if response is None:
            # 理论上不应到这里，防御性处理
            raise last_exc or Exception("未知的豆瓣图片请求错误")

        if response.status_code != 200:
            return Response(
                f'图片加载失败: {response.status_code}',
                status=response.status_code,
                mimetype='text/plain'
            )
        
        # 获取图片的Content-Type
        content_type = response.headers.get('Content-Type', 'image/jpeg')
        
        # 设置响应头，允许跨域（如果需要）
        resp = Response(
            stream_with_context(response.iter_content(chunk_size=8192)),
            content_type=content_type
        )
        resp.headers['Cache-Control'] = 'public, max-age=3600'
        
        return resp
        
    except Exception as e:
        logging.error(f"代理豆瓣图片失败: {str(e)}")
        return Response(f'代理图片失败: {str(e)}', status=500, mimetype='text/plain')


# ==================== Emby 媒体库联动 API ====================

def _attach_douban_imdb_ids(item_list, cal_db):
    """给豆瓣榜单卡补上 IMDb ID（带缓存），供 Emby 入库比对绕开译名差异。"""
    entries = []
    for item in item_list or []:
        if not isinstance(item, dict):
            continue
        if item.get('tmdb_id'):
            # TMDB 卡片本身就有精确 ID，不需要再查豆瓣
            continue
        subject_id = DoubanService._subject_id_of(item)
        if not subject_id:
            continue
        entries.append({
            'id': subject_id,
            'title': item.get('title', ''),
            'year': item.get('year', ''),
            'is_tv': not EmbyService._is_movie_item(item),
        })
    if not entries:
        return {}
    try:
        return douban_service.resolve_imdb_ids(entries, cal_db)
    except Exception as e:
        logging.warning(f"补全豆瓣 IMDb ID 失败: {e}")
        return {}


@app.route("/api/emby/check_items", methods=["POST"])
def emby_check_items():
    """批量检查影视发现页 items 在 Emby 媒体库中的入库状态"""
    if not is_login():
        return jsonify({'success': False, 'message': '未登录'}), 401
    try:
        items = request.get_json(silent=True) or {}
        item_list = items.get('items', []) if isinstance(items, dict) else items
        if not item_list:
            return jsonify({'success': True, 'data': {'status_map': {}, 'configured': False}})
        emby_svc = EmbyService.from_config(config_data)
        if not emby_svc.is_configured():
            return jsonify({'success': True, 'data': {'status_map': {}, 'configured': False}})
        cal_db = CalendarDB()
        try:
            # 豆瓣卡先补 IMDb ID，再交给匹配器做 IMDb 优先比对
            imdb_map = _attach_douban_imdb_ids(item_list, cal_db)
            if imdb_map:
                for item in item_list:
                    if not isinstance(item, dict):
                        continue
                    subject_id = DoubanService._subject_id_of(item)
                    info = imdb_map.get(subject_id) if subject_id else None
                    if info and info.get('imdb_id'):
                        item['imdb_id'] = info['imdb_id']
            status_map = emby_svc.match_items(item_list, cal_db)
        finally:
            try:
                cal_db.close()
            except Exception:
                pass
        return jsonify({'success': True, 'data': {'status_map': status_map, 'configured': True}})
    except Exception as e:
        logging.error(f"Emby 入库状态检查失败: {str(e)}")
        return jsonify({'success': False, 'message': f'检查失败: {str(e)}'})


@app.route("/api/emby/refresh_cache", methods=["POST"])
def emby_refresh_cache():
    """手动触发 Emby 媒体库缓存立即拉取"""
    if not is_login():
        return jsonify({'success': False, 'message': '未登录'}), 401
    try:
        emby_svc = EmbyService.from_config(config_data)
        if not emby_svc.is_configured():
            return jsonify({'success': False, 'message': 'Emby 未配置，请先在插件设置中填写 URL 和 Token'})
        cal_db = CalendarDB()
        try:
            result = emby_svc.refresh_local_cache(cal_db)
        finally:
            try:
                cal_db.close()
            except Exception:
                pass
        return jsonify({'success': result.get('success', False), 'message': result.get('message', ''), 'count': result.get('count', 0)})
    except Exception as e:
        logging.error(f"手动刷新 Emby 媒体库缓存失败: {str(e)}")
        return jsonify({'success': False, 'message': f'刷新失败: {str(e)}'})


@app.route("/api/emby/cache_status")
def emby_cache_status():
    """获取 Emby 媒体库缓存状态（条目数量、是否已配置）"""
    if not is_login():
        return jsonify({'success': False, 'message': '未登录'}), 401
    try:
        emby_svc = EmbyService.from_config(config_data)
        configured = emby_svc.is_configured()
        cal_db = CalendarDB()
        try:
            count = cal_db.get_emby_item_count()
        finally:
            try:
                cal_db.close()
            except Exception:
                pass
        return jsonify({'success': True, 'data': {'configured': configured, 'count': count}})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


def _media_source_services():
    """(来源标识, 服务类) 列表，顺序决定前端提示顺序"""
    return (("emby", EmbyService), ("feiniu", FeiniuService))


def _collect_media_status(item_list, cal_db):
    """同时匹配 Emby / 飞牛影视 的入库状态并合并。"""
    per_source = {}
    configured = {}
    empty_sources = set()
    errors = {}
    for source, service_cls in _media_source_services():
        label = MEDIA_SOURCE_LABELS.get(source, source)
        try:
            service = service_cls.from_config(config_data)
        except Exception as exc:
            configured[source] = False
            errors[source] = str(exc)
            logging.warning(f"{label} 服务初始化失败: {exc}")
            continue
        configured[source] = service.is_configured()
        if not configured[source]:
            continue
        if not item_list:
            # 空列表只关心 configured（前端据此决定角标显隐），不触发匹配
            continue
        try:
            per_source[source] = service.match_items(item_list, cal_db)
            count = (cal_db.get_emby_item_count() if source == 'emby'
                     else cal_db.get_feiniu_item_count())
            if count == 0:
                empty_sources.add(source)
        except Exception as exc:
            errors[source] = str(exc)
            logging.warning(f"{label} 入库匹配失败: {exc}")
    status_map = merge_status_maps(per_source, configured, empty_sources)
    return status_map, configured, errors


@app.route("/api/media/check_items", methods=["POST"])
def media_check_items():
    """批量检查影视发现页 items 在各媒体服务器（Emby / 飞牛影视）中的入库状态"""
    if not is_login():
        return jsonify({'success': False, 'message': '未登录'}), 401
    try:
        payload = request.get_json(silent=True) or {}
        item_list = payload.get('items', []) if isinstance(payload, dict) else payload
        if not isinstance(item_list, list):
            item_list = []
        item_list = [item for item in item_list if isinstance(item, dict)]
        cal_db = CalendarDB()
        try:
            if item_list:
                # 豆瓣卡先补 IMDb ID，再交给匹配器做 IMDb 优先比对
                imdb_map = _attach_douban_imdb_ids(item_list, cal_db)
                if imdb_map:
                    for item in item_list:
                        subject_id = DoubanService._subject_id_of(item)
                        info = imdb_map.get(subject_id) if subject_id else None
                        if info and info.get('imdb_id'):
                            item['imdb_id'] = info['imdb_id']
            status_map, configured, errors = _collect_media_status(item_list, cal_db)
        finally:
            try:
                cal_db.close()
            except Exception:
                pass
        return jsonify({'success': True, 'data': {
            'status_map': status_map,
            'configured': configured,
            'errors': errors,
        }})
    except Exception as e:
        logging.error(f"媒体库入库状态检查失败: {str(e)}")
        return jsonify({'success': False, 'message': f'检查失败: {str(e)}'})


@app.route("/api/media/refresh_cache", methods=["POST"])
def media_refresh_cache():
    """手动触发指定媒体服务器的媒体库缓存拉取（source: emby / feiniu / all）"""
    if not is_login():
        return jsonify({'success': False, 'message': '未登录'}), 401
    try:
        payload = request.get_json(silent=True) or {}
        source = str(payload.get('source') or 'all').strip().lower() if isinstance(payload, dict) else 'all'
        if source not in ('emby', 'feiniu', 'all'):
            return jsonify({'success': False, 'message': 'source 参数无效'}), 400
        targets = ('emby', 'feiniu') if source == 'all' else (source,)
        results = {}
        cal_db = CalendarDB()
        try:
            for target in targets:
                label = MEDIA_SOURCE_LABELS.get(target, target)
                service_cls = EmbyService if target == 'emby' else FeiniuService
                try:
                    service = service_cls.from_config(config_data)
                except Exception as exc:
                    results[target] = {'success': False, 'count': 0,
                                       'message': f'{label} 配置读取失败: {exc}'}
                    continue
                if not service.is_configured():
                    results[target] = {'success': False, 'count': 0,
                                       'message': f'{label} 未配置，请先在插件设置中填写'}
                    continue
                try:
                    results[target] = service.refresh_local_cache(cal_db)
                except Exception as exc:
                    logging.error(f"{label} 媒体库缓存刷新失败: {exc}")
                    results[target] = {'success': False, 'count': 0,
                                       'message': f'刷新失败: {exc}'}
        finally:
            try:
                cal_db.close()
            except Exception:
                pass
        success = any((result or {}).get('success') for result in results.values())
        messages = []
        for target in targets:
            result = results.get(target) or {}
            label = MEDIA_SOURCE_LABELS.get(target, target)
            text = result.get('message') or ('成功' if result.get('success') else '失败')
            messages.append(f"{label}：{text}")
        return jsonify({'success': success, 'message': '；'.join(messages), 'results': results})
    except Exception as e:
        logging.error(f"手动刷新媒体库缓存失败: {str(e)}")
        return jsonify({'success': False, 'message': f'刷新失败: {str(e)}'})


@app.route("/api/media/cache_status")
def media_cache_status():
    """获取各媒体服务器缓存状态（是否配置、条目数量）"""
    if not is_login():
        return jsonify({'success': False, 'message': '未登录'}), 401
    try:
        sources = {}
        cal_db = CalendarDB()
        try:
            for source, service_cls in _media_source_services():
                label = MEDIA_SOURCE_LABELS.get(source, source)
                try:
                    service = service_cls.from_config(config_data)
                    configured = service.is_configured()
                except Exception:
                    configured = False
                try:
                    count = (cal_db.get_emby_item_count() if source == 'emby'
                             else cal_db.get_feiniu_item_count())
                except Exception:
                    count = 0
                sources[source] = {'label': label, 'configured': configured, 'count': count}
        finally:
            try:
                cal_db.close()
            except Exception:
                pass
        return jsonify({'success': True, 'data': {'sources': sources}})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


@app.route("/api/douban/imdb_map", methods=["POST"])
def douban_imdb_map():
    """为豆瓣条目批量解析 IMDb ID（带本地缓存），供入库比对使用。

    请求体: {"items": [{id, title, year, is_tv}, ...]}
    返回: {"success": true, "data": {"imdb_map": {subject_id: {imdb_id, status, cached}}}}
    """
    if not is_login():
        return jsonify({'success': False, 'message': '未登录'}), 401
    try:
        payload = request.get_json(silent=True) or {}
        entries = payload.get('items', []) if isinstance(payload, dict) else payload
        if not isinstance(entries, list) or not entries:
            return jsonify({'success': True, 'data': {'imdb_map': {}}})
        # 单次最多解析 60 条，避免请求体过大
        entries = [e for e in entries if isinstance(e, dict)][:60]
        try:
            max_fetch = int(payload.get('max_fetch', 40)) if isinstance(payload, dict) else 40
        except (TypeError, ValueError):
            max_fetch = 40
        cal_db = CalendarDB()
        try:
            imdb_map = douban_service.resolve_imdb_ids(
                entries, cal_db, max_fetch=max(0, min(max_fetch, 60))
            )
        finally:
            try:
                cal_db.close()
            except Exception:
                pass
        return jsonify({'success': True, 'data': {'imdb_map': imdb_map}})
    except Exception as e:
        logging.error(f"解析豆瓣 IMDb ID 失败: {str(e)}")
        return jsonify({'success': False, 'message': f'解析失败: {str(e)}'})


@app.route("/api/calendar/update_content_type", methods=["POST"])
def update_show_content_type():
    """更新节目的内容类型"""
    try:
        data = request.get_json()
        tmdb_id = data.get('tmdb_id')
        content_type = data.get('content_type')
        
        if not tmdb_id or not content_type:
            return jsonify({
                'success': False,
                'message': '缺少必要参数：tmdb_id 或 content_type'
            })
        
        from app.sdk.db import CalendarDB
        cal_db = CalendarDB()
        
        # 更新内容类型
        success = cal_db.update_show_content_type(int(tmdb_id), content_type)
        
        if success:
            # 数据变更时清除缓存，确保前端能获取最新数据
            try:
                notify_calendar_changed('edit_metadata')
            except Exception:
                pass
            return jsonify({
                'success': True,
                'message': '内容类型更新成功'
            })
        else:
            return jsonify({
                'success': False,
                'message': '节目不存在或更新失败'
            })
            
    except Exception as e:
        return jsonify({
            'success': False,
            'message': f'更新内容类型失败: {str(e)}'
        })

@app.route("/api/calendar/content_types")
def get_content_types():
    """获取所有节目内容类型"""
    try:
        from app.sdk.db import CalendarDB
        cal_db = CalendarDB()
        content_types = cal_db.get_all_content_types()
        return jsonify({
            'success': True,
            'data': content_types
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'message': f'获取节目内容类型失败: {str(e)}'
        })

def cleanup_episode_patterns_config(config_data):
    """清理剧集识别规则配置"""
    try:
        # 需要清理的默认剧集识别规则（按部分规则匹配）
        default_pattern_parts = [
            "第(\\d+)集",
            "第(\\d+)期", 
            "第(\\d+)话",
            "(\\d+)集",
            "(\\d+)期",
            "(\\d+)话",
            "[Ee][Pp]?(\\d+)",
            "(\\d+)[-_\\s]*4[Kk]",
            "(\\d+)[-_\\\\s]*4[Kk]",
            "\\[(\\d+)\\]",
            "【(\\d+)】",
            "_?(\\d+)_?"
        ]
        
        cleaned_tasks = 0
        
        # 1. 清理任务级别的 config_data.episode_patterns
        if 'tasklist' in config_data:
            for task in config_data['tasklist']:
                if 'config_data' in task and 'episode_patterns' in task['config_data']:
                    del task['config_data']['episode_patterns']
                    cleaned_tasks += 1
                    # 如果 config_data 为空，删除整个 config_data
                    if not task['config_data']:
                        del task['config_data']
        
        # 2. 清理全局配置中的默认规则
        if 'episode_patterns' in config_data:
            current_patterns = config_data['episode_patterns']
            if isinstance(current_patterns, list):
                # 过滤掉包含默认规则的配置
                filtered_patterns = []
                for pattern in current_patterns:
                    if isinstance(pattern, dict) and 'regex' in pattern:
                        pattern_regex = pattern['regex']
                        # 用竖线分割规则
                        pattern_parts = pattern_regex.split('|')
                        # 过滤掉默认规则部分，保留自定义规则
                        custom_parts = [part.strip() for part in pattern_parts if part.strip() not in default_pattern_parts]
                        
                        if custom_parts:
                            # 如果有自定义规则，保留并重新组合
                            filtered_patterns.append({
                                'regex': '|'.join(custom_parts)
                            })
                    elif isinstance(pattern, str):
                        pattern_regex = pattern
                        # 用竖线分割规则
                        pattern_parts = pattern_regex.split('|')
                        # 过滤掉默认规则部分，保留自定义规则
                        custom_parts = [part.strip() for part in pattern_parts if part.strip() not in default_pattern_parts]
                        
                        if custom_parts:
                            # 如果有自定义规则，保留并重新组合
                            filtered_patterns.append('|'.join(custom_parts))
                
                # 更新配置
                if filtered_patterns:
                    config_data['episode_patterns'] = filtered_patterns
                else:
                    # 如果没有剩余规则，清空配置
                    config_data['episode_patterns'] = []
        
        # 静默执行清理操作，不输出日志
        
        return True
        
    except Exception as e:
        logging.error(f"清理剧集识别规则配置失败: {str(e)}")
        return False

@app.route("/api/calendar/cleanup_orphaned_posters", methods=["POST"])
def cleanup_orphaned_posters_api():
    """手动清理孤立的旧海报文件"""
    try:
        if not is_login():
            return jsonify({"success": False, "message": "未登录"})
        
        success = cleanup_orphaned_posters()
        if success:
            return jsonify({"success": True, "message": "孤立海报文件清理完成"})
        else:
            return jsonify({"success": True, "message": "没有发现需要清理的孤立文件"})
    except Exception as e:
        return jsonify({"success": False, "message": f"清理孤立海报失败: {str(e)}"})

if __name__ == "__main__":
    IS_FLASK_SERVER_PROCESS = True
    init()
    reload_tasks()
    # 启动时清扫历史遗留的孤儿数据：已删除任务的转存记录/指标/终态快照/节目绑定
    try:
        _sweep_orphan_task_data('startup')
    except Exception:
        pass
    # 在 reload_tasks() 之后重新注册会被清空的后台任务（避免 remove_all_jobs 的影响）
    try:
        restart_calendar_refresh_job()
    except Exception:
        pass
    try:
        restart_emby_refresh_job()
    except Exception:
        pass
    try:
        restart_feiniu_refresh_job()
    except Exception:
        pass
    try:
        restart_daily_aired_update_job()
    except Exception:
        pass
    # 初始化全局db对象，确保所有接口可用
    record_db = RecordDB()
    app.run(debug=DEBUG, host="0.0.0.0", port=PORT)
