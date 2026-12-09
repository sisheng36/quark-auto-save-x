#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Emby 媒体库服务模块
用于定时拉取 Emby 媒体库数据到本地缓存，并在影视发现页匹配入库状态。
匹配逻辑见 media_matcher.MediaLibraryMatcher（与飞牛影视共用）。
"""

import time
import logging
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from typing import List, Optional

try:
    from sdk.media_matcher import MediaLibraryMatcher
except ImportError:  # 兼容 app.sdk.* 导入路径
    from .media_matcher import MediaLibraryMatcher

logger = logging.getLogger(__name__)


class EmbyService(MediaLibraryMatcher):
    def __init__(self, url: str = "", token: str = ""):
        self.url = url or ""
        self.token = token or ""
        # 标准化 URL，避免末尾斜杠导致路径拼接出现 //
        if self.url:
            self.url = self.url.strip()
            if not self.url.startswith(("http://", "https://")):
                self.url = f"http://{self.url}"
            self.url = self.url.rstrip("/")
        # 复用会话，开启重试
        self.session = requests.Session()
        retries = Retry(total=3, backoff_factor=0.5,
                        status_forcelist=[429, 500, 502, 503, 504],
                        allowed_methods=["GET"])
        adapter = HTTPAdapter(max_retries=retries, pool_connections=10, pool_maxsize=20)
        self.session.mount('http://', adapter)
        self.session.mount('https://', adapter)
        self.last_error = None

    @classmethod
    def from_config(cls, config_data: dict) -> "EmbyService":
        """从 config_data 中读取 Emby 插件配置并实例化"""
        plugins = config_data.get('plugins', {}) if isinstance(config_data, dict) else {}
        emby_cfg = plugins.get('emby', {})
        url = emby_cfg.get('url', '')
        token = emby_cfg.get('token', '')
        return cls(url=url, token=token)

    def is_configured(self) -> bool:
        """检查 Emby 是否已配置（url + token 均非空）"""
        return bool(self.url and self.token)

    def _load_items(self, cal_db):
        """读取 Emby 媒体库本地缓存（供共享匹配器使用）"""
        return cal_db.get_all_emby_items()

    def _get(self, endpoint: str, params: dict = None) -> Optional[dict]:
        """发送 GET 请求到 Emby"""
        url = f"{self.url}/emby/{endpoint.lstrip('/')}"
        headers = {"X-Emby-Token": self.token}
        try:
            response = self.session.get(url, headers=headers, params=params or {}, timeout=30)
            if response.status_code == 200 and 'application/json' in response.headers.get('Content-Type', ''):
                return response.json()
            else:
                self.last_error = f"Emby 请求失败 HTTP {response.status_code}"
                logger.warning(f"Emby 请求失败: {url} -> {response.status_code}")
                return None
        except Exception as e:
            self.last_error = str(e)
            logger.warning(f"Emby 请求出错: {e}")
            return None

    # ==================== 数据拉取 ====================

    def fetch_library_items(self) -> List[dict]:
        """分页拉取所有 Series + Movie + Season，含 ProviderIds、ProductionYear。

        季条目一起拉：季这一级通常没有 ProviderIds（实测 1577 季里 0 个有 Imdb），
        但季号与 SeriesId 是后续「IMDb 反查 → 季号」落库需要的。
        """
        all_items = []
        start_index = 0
        page_size = 1000
        while True:
            data = self._get("Items", {
                "Recursive": "true",
                "IncludeItemTypes": "Series,Movie,Season",
                "Fields": "ProviderIds,ProductionYear,SeriesId,IndexNumber,ParentId",
                "StartIndex": start_index,
                "Limit": page_size,
            })
            if not data:
                break
            items = data.get("Items", [])
            total = data.get("TotalRecordCount", 0)
            all_items.extend(items)
            start_index += page_size
            if start_index >= total or not items:
                break
        return all_items

    def fetch_seasons(self, series_emby_id: str) -> List[int]:
        """拉取某 Series 的季号列表"""
        data = self._get("Items", {
            "ParentId": series_emby_id,
            "IncludeItemTypes": "Season",
            "Fields": "IndexNumber",
            "SortBy": "IndexNumber",
            "SortOrder": "Ascending",
        })
        if not data:
            return []
        seasons = []
        for item in data.get("Items", []):
            idx = item.get("IndexNumber")
            if idx is not None:
                seasons.append(int(idx))
        return sorted(seasons)

    def lookup_by_imdb(self, imdb_id: str) -> Optional[dict]:
        """按 IMDb ID 反查 Emby 条目（AnyProviderIdEquals）。

        豆瓣多季剧集的条目里填的是「该季第一集」的 IMDb，整剧 Series 上并没有这个 ID，
        所以只能反查。返回：
          {item_type, emby_id, series_emby_id, season_number}
        item_type 为 Series 表示这是整剧 ID；为 Episode 时 season_number 即该集所在季。
        """
        imdb_id = str(imdb_id or "").strip().lower()
        if not imdb_id:
            return None
        data = self._get("Items", {
            "Recursive": "true",
            "AnyProviderIdEquals": f"imdb.{imdb_id}",
            "Fields": "ProviderIds,SeriesId,ParentIndexNumber,IndexNumber",
            "Limit": 10,
        })
        if not data:
            return None
        items = data.get("Items") or []
        if not items:
            return None
        # 这个 ID 本身就挂在 Series 上 → 整剧 ID，按整剧匹配（S1 也走这条，无需季级兜底）
        series_own = [
            it for it in items
            if it.get("Type") == "Series"
            and self._normalize_imdb_id((it.get("ProviderIds") or {}).get("Imdb", "")) == imdb_id
        ]
        if series_own:
            return {
                "item_type": "Series",
                "emby_id": str(series_own[0].get("Id", "")),
                "series_emby_id": str(series_own[0].get("Id", "")),
                "season_number": None,
            }
        # 否则这是「某一季第一集」的 ID：优先取第 2 季及以后的集，
        # 第 1 季的季 IMDb 与整剧 ID 容易混淆，且 S1 本来就能靠整剧匹配命中。
        episodes = [it for it in items if it.get("Type") == "Episode"]
        later_seasons = [
            it for it in episodes
            if (it.get("ParentIndexNumber") or 0) >= 2 and it.get("SeriesId")
        ]
        picked = None
        if later_seasons:
            later_seasons.sort(key=lambda it: (it.get("ParentIndexNumber") or 0, it.get("IndexNumber") or 0))
            picked = later_seasons[0]
        elif episodes:
            episodes.sort(key=lambda it: (it.get("ParentIndexNumber") or 0, it.get("IndexNumber") or 0))
            picked = episodes[0]
        if picked:
            return {
                "item_type": "Episode",
                "emby_id": str(picked.get("Id", "")),
                "series_emby_id": str(picked.get("SeriesId", "") or ""),
                "season_number": int(picked.get("ParentIndexNumber") or 0) or None,
            }
        series = [it for it in items if it.get("Type") == "Series"]
        if series:
            return {
                "item_type": "Series",
                "emby_id": str(series[0].get("Id", "")),
                "series_emby_id": str(series[0].get("Id", "")),
                "season_number": None,
            }
        return None

    def refresh_local_cache(self, cal_db) -> dict:
        """
        全量拉取 Emby 媒体库数据并写入本地缓存。
        返回 {success, count, message}
        """
        if not self.is_configured():
            return {"success": False, "count": 0, "message": "Emby 未配置"}
        try:
            raw_items = self.fetch_library_items()
            if not raw_items:
                return {"success": False, "count": 0, "message": "Emby 媒体库为空或拉取失败"}
            now = int(time.time())
            # 季条目只在内存里映射，本身不写入缓存表
            seasons_by_series = {}
            for raw in raw_items:
                if raw.get("Type") != "Season":
                    continue
                series_emby_id = str(raw.get("SeriesId", "") or raw.get("ParentId", "") or "")
                idx = raw.get("IndexNumber")
                if not series_emby_id or idx is None:
                    continue
                seasons_by_series.setdefault(series_emby_id, set()).add(int(idx))

            # 旧缓存的季级 IMDb：季列表没变就沿用，避免每次刷新都重新反查
            previous = {}
            try:
                previous = cal_db.get_emby_season_imdb_map() or {}
            except Exception as e:
                logger.warning(f"读取上次季级 IMDb 缓存失败: {e}")

            normalized = []
            for raw in raw_items:
                emby_id = str(raw.get("Id", ""))
                if not emby_id:
                    continue
                item_type = raw.get("Type", "")
                if item_type == "Season":
                    continue
                provider_ids = raw.get("ProviderIds", {}) or {}
                provider_tmdb = str(provider_ids.get("Tmdb", "") or "")
                provider_imdb = str(provider_ids.get("Imdb", "") or "")
                provider_tvdb = str(provider_ids.get("Tvdb", "") or "")
                year = str(raw.get("ProductionYear", "") or "")
                name = raw.get("Name", "") or ""
                original_title = raw.get("OriginalTitle", "") or ""
                season_numbers = ""
                season_imdb_ids = ""
                if item_type == "Series":
                    seasons = sorted(seasons_by_series.get(emby_id) or self.fetch_seasons(emby_id))
                    season_numbers = ",".join(str(s) for s in seasons)
                    cached = previous.get(emby_id) or {}
                    # 季列表没变 → 直接复用上次反查结果
                    if cached.get("season_numbers") == season_numbers:
                        season_imdb_ids = cached.get("season_imdb_ids", "") or ""
                normalized.append({
                    "emby_id": emby_id,
                    "name": name,
                    "original_title": original_title,
                    "year": year,
                    "item_type": item_type,
                    "provider_tmdb": provider_tmdb,
                    "provider_imdb": provider_imdb,
                    "provider_tvdb": provider_tvdb,
                    "season_numbers": season_numbers,
                    "season_imdb_ids": season_imdb_ids,
                    "last_updated": now,
                })
            # 全量替换：清空旧数据 → 写入新数据
            cal_db.clear_emby_items()
            cal_db.upsert_emby_items_batch(normalized)
            logger.info(f"Emby 媒体库缓存已更新，共 {len(normalized)} 条")
            filled = self._fill_season_imdb_ids(cal_db, normalized)
            message = f"已缓存 {len(normalized)} 条"
            if filled:
                message += f"，补全 {filled} 部剧的季 IMDb"
            return {"success": True, "count": len(normalized), "message": message}
        except Exception as e:
            self.last_error = str(e)
            logger.error(f"刷新 Emby 媒体库缓存失败: {e}")
            return {"success": False, "count": 0, "message": f"刷新失败: {e}"}

    def _fill_season_imdb_ids(self, cal_db, normalized: List[dict],
                              budget: int = 400, workers: int = 8) -> int:
        """为「第 2 季及以后、且还没记录季 IMDb」的剧集补全季级 IMDb。

        思路（实测 Emby 4.10）：季条目没有 Imdb，集上写的是单集 IMDb，而豆瓣季条目
        填的正是「该季第一集」的 IMDb。所以按季取第一集，读出它的 IMDb 就是季 ID。
        每季只发 1 个 Limit=1 的小请求，不拉全量集；并发跑，单部剧几毫秒。
        budget 兜底限制单轮最多补多少部剧，剩下的下次刷新继续。
        """
        pending = []
        for item in normalized:
            if item.get("item_type") != "Series":
                continue
            if item.get("season_imdb_ids"):
                continue
            seasons = [int(s) for s in str(item.get("season_numbers", "")).split(",")
                       if s.strip().isdigit()]
            if any(s >= 2 for s in seasons):
                pending.append(item)
        if not pending:
            return 0

        targets = pending[:max(0, int(budget))]
        mapping_by_id = {}
        if targets:
            from concurrent.futures import ThreadPoolExecutor
            try:
                with ThreadPoolExecutor(max_workers=max(1, min(int(workers), len(targets)))) as pool:
                    futures = {
                        pool.submit(self._fetch_season_imdb_ids, item["emby_id"]): item
                        for item in targets
                    }
                    for future, item in futures.items():
                        try:
                            mapping = future.result()
                        except Exception as e:
                            logger.debug(f"补全季 IMDb 失败 {item.get('name')}: {e}")
                            continue
                        if mapping:
                            mapping_by_id[item["emby_id"]] = mapping
            except Exception as e:
                logger.warning(f"季 IMDb 并发补全不可用，改为串行: {e}")
                for item in targets:
                    try:
                        mapping = self._fetch_season_imdb_ids(item["emby_id"])
                    except Exception:
                        continue
                    if mapping:
                        mapping_by_id[item["emby_id"]] = mapping

        updated = []
        for item in targets:
            mapping = mapping_by_id.get(item["emby_id"])
            if not mapping:
                continue
            item["season_imdb_ids"] = mapping
            updated.append({"emby_id": item["emby_id"], "season_imdb_ids": mapping})
        if not updated:
            return 0
        try:
            cal_db.upsert_emby_season_imdb_batch(updated)
        except Exception as e:
            logger.warning(f"写入季级 IMDb 失败: {e}")
            return 0
        return len(updated)

    def _fetch_season_imdb_ids(self, series_emby_id: str) -> str:
        """读某剧第 2 季起每季第一集的 IMDb，拼成 "2:tt123,3:tt456"（失败返回空串）。"""
        data = self._get("Items", {
            "ParentId": series_emby_id,
            "IncludeItemTypes": "Season",
            "Fields": "IndexNumber",
            "SortBy": "IndexNumber",
            "SortOrder": "Ascending",
        })
        if not data:
            return ""
        seasons = []
        for season in data.get("Items") or []:
            idx = season.get("IndexNumber")
            if idx is None or int(idx) < 2:
                continue
            seasons.append((int(idx), str(season.get("Id", "") or "")))
        pairs = []
        for number, season_emby_id in sorted(seasons):
            if not season_emby_id:
                continue
            episodes = self._get("Items", {
                "ParentId": season_emby_id,
                "IncludeItemTypes": "Episode",
                "Fields": "ProviderIds",
                "SortBy": "ParentIndexNumber,IndexNumber",
                "SortOrder": "Ascending",
                "Limit": 1,
            })
            items = (episodes or {}).get("Items") or []
            if not items:
                continue
            imdb = self._normalize_imdb_id(
                (items[0].get("ProviderIds") or {}).get("Imdb", ""))
            if imdb:
                pairs.append(f"{number}:{imdb}")
        return ",".join(pairs)
