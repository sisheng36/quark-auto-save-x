#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞牛影视（fnOS trim.media）媒体库服务模块

用于定时拉取飞牛影视媒体库数据到本地缓存，并在影视发现页匹配入库状态。
匹配逻辑复用 media_matcher.MediaLibraryMatcher（与 Emby 共用）。

接口契约（飞牛影视 0.9.x 真机实测，2026 年仍有效的公开逆向实现）：
- 登录：POST /v/api/v1/login，body 明文密码 + app_name=trimemedia-web → data.token
- 鉴权：Authorization: <token> + Cookie: mode=relay; Trim-MC-token=<token>
- 签名：Authx: nonce=<6位>&timestamp=<毫秒>&sign=md5(...)，见 _make_authx
- 媒体库：GET /v/api/v1/mediadb/list
- 条目：POST /v/api/v1/item/list（ancestor_guid 分页 + tags.type 过滤）
- 季：POST /v/api/v1/item/list（tags.type=["Season"]，库级）；回退
  GET /v/api/v1/season/list/<剧 guid>

说明：飞牛 v2 的 loginByPassword（SHA256）在真机上会返回 -15，官方客户端仍走
v1 明文登录，因此这里固定使用 v1。
"""

import hashlib
import json
import logging
import random
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests

try:
    from sdk.media_matcher import MediaLibraryMatcher
except ImportError:  # 兼容 app.sdk.* 导入路径
    from .media_matcher import MediaLibraryMatcher

logger = logging.getLogger(__name__)

# 飞牛影视私有接口的固定签名材料（逆向自官方 Web 端）。
# 版本升级若轮换，可在配置文件 plugins.feiniu 中手写 api_key/api_secret 覆盖。
DEFAULT_API_KEY = "NDzZTVxnRKP8Z0jXg1VAMonaG8akvh"
DEFAULT_API_SECRET = "16CCEB3D-AB42-077D-36A1-F355324E4237"

APP_NAME = "trimemedia-web"
CLIENT_VERSION = "616"
USER_AGENT = "trimemedia-web"
LOGIN_PATH = "/v/api/v1/login"

REQUEST_TIMEOUT = (15, 30)
PAGE_SIZE = 100
MAX_PAGES = 200
MAX_ITEMS = 10000
MAX_REDIRECTS = 3

SEASON_FETCH_BUDGET = 400
SEASON_WORKERS = 8
SEASON_CACHE_TTL = 7 * 24 * 3600
TOKEN_TTL = 1800

_REDIRECT_CODES = (301, 302, 303, 307, 308)
_AUTH_EXPIRED_KEYWORDS = ("auth expired", "登录已过期", "会话过期", "会话已过期", "token expired")

# 进程级 token 缓存：{(base_url, username, sha256(password)): (token, expires_at)}
# 避免手动刷新、反复编辑配置时频繁登录触发飞牛「连续登录失败临时封禁」。
_token_cache: Dict[Tuple[str, str, str], Tuple[str, float]] = {}
_token_cache_lock = threading.Lock()


class FeiniuError(Exception):
    """飞牛影视接口/配置错误（可直接展示给用户）"""


class FeiniuSignError(FeiniuError):
    """签名校验失败（code=5000，偶发，可重试一次）"""


class FeiniuAuthExpired(FeiniuError):
    """token 过期（code=-2 / HTTP 401），可清 token 重登一次）"""


class FeiniuService(MediaLibraryMatcher):
    """飞牛影视媒体库服务"""

    def __init__(self, url: str = "", username: str = "", password: str = "",
                 api_key: str = "", api_secret: str = ""):
        self.url = self._normalize_url(url)
        self.username = str(username or "").strip()
        self.password = str(password or "")
        self.api_key = str(api_key or "").strip() or DEFAULT_API_KEY
        self.api_secret = str(api_secret or "").strip() or DEFAULT_API_SECRET
        self.token = ""
        self.last_error = None
        self._ssl_verified = True
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "x-trim-client": "web",
            "x-trim-client-version": CLIENT_VERSION,
        })

    # ==================== 配置 ====================

    @staticmethod
    def _normalize_url(url: str) -> str:
        """归一化服务器地址：补协议、去引号/空白、去尾斜杠、去掉误粘贴的 /v 后缀。"""
        value = str(url or "").strip().replace("：", ":")
        value = value.strip("\"'")
        if not value:
            return ""
        if not value.startswith(("http://", "https://")):
            value = f"http://{value}"
        value = value.rstrip("/")
        if value.endswith("/v"):
            value = value[:-2].rstrip("/")
        return value

    @classmethod
    def from_config(cls, config_data: dict) -> "FeiniuService":
        """从 config_data 的 plugins.feiniu 读取配置并实例化"""
        plugins = config_data.get("plugins", {}) if isinstance(config_data, dict) else {}
        cfg = plugins.get("feiniu", {}) or {}
        return cls(
            url=cfg.get("url", ""),
            username=cfg.get("username", ""),
            password=cfg.get("password", ""),
            api_key=cfg.get("api_key", ""),
            api_secret=cfg.get("api_secret", ""),
        )

    def is_configured(self) -> bool:
        """检查飞牛影视是否已配置（地址 + 用户名 + 密码均非空）"""
        return bool(self.url and self.username and self.password)

    def _load_items(self, cal_db):
        """读取飞牛影视媒体库本地缓存（供共享匹配器使用）"""
        return cal_db.get_all_feiniu_items()

    # ==================== 签名与请求 ====================

    def _make_authx(self, path: str, body_bytes: bytes = b"",
                    nonce: Optional[str] = None, ts: Optional[str] = None) -> str:
        """生成 Authx 头。

        sign = MD5(api_key + "_" + path + "_" + nonce + "_" + ts + "_" +
                   MD5(body) + "_" + api_secret)
        """
        if nonce is None:
            nonce = str(random.randint(100000, 999999))
        if ts is None:
            ts = str(int(time.time() * 1000))
        body_hash = hashlib.md5(body_bytes or b"").hexdigest()
        raw = "_".join([self.api_key, path, nonce, ts, body_hash, self.api_secret])
        sign = hashlib.md5(raw.encode("utf-8")).hexdigest()
        return f"nonce={nonce}&timestamp={ts}&sign={sign}"

    @staticmethod
    def _encode_body(body: Any) -> bytes:
        """序列化请求体；签名与发送使用完全相同的字节"""
        if body is None:
            return b""
        return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def _request_headers(self, path: str, body_bytes: bytes) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Authx": self._make_authx(path, body_bytes),
            "User-Agent": USER_AGENT,
            "x-trim-client": "web",
            "x-trim-client-version": CLIENT_VERSION,
        }
        if self.token:
            headers["Authorization"] = self.token
            headers["Cookie"] = f"mode=relay; Trim-MC-token={self.token}"
        else:
            headers["Cookie"] = "mode=relay"
        return headers

    def _request(self, method: str, path: str, body: Any = None) -> Any:
        """带签名、重定向、签名重试、登录态重试的请求入口。返回响应 data。"""
        sign_retried = False
        auth_retried = False
        ssl_retried = False
        while True:
            try:
                if path != LOGIN_PATH:
                    self._ensure_token()
                return self._request_once(method, path, body)
            except requests.exceptions.SSLError as exc:
                if ssl_retried or not self._ssl_verified:
                    raise FeiniuError(f"飞牛影视 HTTPS 证书校验失败：{exc}") from exc
                ssl_retried = True
                self._ssl_verified = False
                try:
                    import urllib3
                    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
                except Exception:
                    pass
                logger.warning("飞牛影视 HTTPS 证书校验失败，已降级为不校验证书（仅当前进程）")
            except FeiniuSignError:
                if sign_retried:
                    raise
                # invalid sign 多为 nonce/时序偶发冲突，重签一次通常即可
                sign_retried = True
            except FeiniuAuthExpired:
                if auth_retried:
                    raise
                auth_retried = True
                self._invalidate_token()
                self._ensure_token()

    def _request_once(self, method: str, path: str, body: Any = None) -> Any:
        data_bytes = self._encode_body(body)
        base = self.url
        current_path = path
        for _ in range(MAX_REDIRECTS + 1):
            headers = self._request_headers(current_path, data_bytes)
            url = base + current_path
            try:
                response = self.session.request(
                    method.upper(), url,
                    data=data_bytes if data_bytes else None,
                    headers=headers,
                    timeout=REQUEST_TIMEOUT,
                    allow_redirects=False,
                    verify=self._ssl_verified,
                )
            except requests.exceptions.SSLError:
                raise
            except requests.exceptions.RequestException as exc:
                raise FeiniuError(f"无法连接飞牛影视：{exc}") from exc

            if response.status_code in _REDIRECT_CODES:
                location = response.headers.get("Location", "")
                if location:
                    target = urljoin(url, location)
                    parsed = urlparse(target)
                    if parsed.scheme and parsed.netloc:
                        base = f"{parsed.scheme}://{parsed.netloc}"
                        self.url = base
                    current_path = parsed.path or "/"
                    continue

            return self._decode_response(response, current_path)

        raise FeiniuError("飞牛影视接口重定向次数过多，请检查服务器地址")

    def _decode_response(self, response: requests.Response, path: str) -> Any:
        status = response.status_code
        if status == 401:
            raise FeiniuAuthExpired("飞牛影视登录已失效（HTTP 401）")
        if status >= 400:
            raise FeiniuError(f"飞牛影视接口请求失败 HTTP {status}（{path}）")

        text = (response.text or "").strip()
        content_type = (response.headers.get("Content-Type", "") or "").lower()
        if not text:
            raise FeiniuError(f"飞牛影视接口无响应内容（{path}）")
        if text.startswith("<") or "text/html" in content_type:
            raise FeiniuError(
                "飞牛影视接口返回网页而非 JSON：地址/端口可能填错，"
                "或被 fnOS「应用访问码」网关拦截（请使用局域网直连地址）"
            )
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise FeiniuError(f"飞牛影视接口返回非 JSON 数据（HTTP {status}）") from exc
        if not isinstance(payload, dict) or "code" not in payload:
            return payload

        try:
            code = int(payload.get("code"))
        except (TypeError, ValueError):
            return payload
        message = str(payload.get("msg") or payload.get("message") or "").strip()
        if code == 0:
            return payload.get("data")
        lowered = message.lower()
        if code == 5000 or "invalid sign" in lowered:
            raise FeiniuSignError(f"飞牛影视签名校验失败 code={code} {message}".strip())
        if code == -2 or any(key in lowered for key in _AUTH_EXPIRED_KEYWORDS):
            raise FeiniuAuthExpired(f"飞牛影视登录已失效 code={code} {message}".strip())
        if code == -15:
            raise FeiniuError(
                "飞牛影视登录失败：账号或密码错误（连续失败可能触发临时封禁），请核对后稍后重试"
            )
        raise FeiniuError(f"飞牛影视接口错误 code={code} {message}".strip())

    # ==================== 登录态 ====================

    def _token_cache_key(self) -> Tuple[str, str, str]:
        password_hash = hashlib.sha256(self.password.encode("utf-8")).hexdigest()
        return (self.url, self.username, password_hash)

    def _invalidate_token(self):
        self.token = ""
        try:
            with _token_cache_lock:
                _token_cache.pop(self._token_cache_key(), None)
        except Exception:
            pass

    def _ensure_token(self) -> str:
        if self.token:
            return self.token
        key = self._token_cache_key()
        now = time.time()
        with _token_cache_lock:
            cached = _token_cache.get(key)
            if cached and cached[1] > now:
                self.token = cached[0]
                return self.token
            if cached:
                _token_cache.pop(key, None)
        token = self._login()
        self.token = token
        with _token_cache_lock:
            # 登录过程中若跟随过 302，self.url 可能已变成最终基址，按新基址重新取 key
            _token_cache[self._token_cache_key()] = (token, time.time() + TOKEN_TTL)
        return token

    def _login(self) -> str:
        body = {
            "app_name": APP_NAME,
            "username": self.username,
            "password": self.password,
        }
        data = self._request_once("POST", LOGIN_PATH, body)
        token = ""
        if isinstance(data, dict):
            token = str(data.get("token") or data.get("access_token") or "").strip()
        if not token:
            raise FeiniuError("飞牛影视登录失败：响应缺少 token，请确认账号与服务器版本")
        return token

    # ==================== 数据拉取 ====================

    def fetch_libraries(self) -> List[dict]:
        """拉取媒体库列表"""
        data = self._request("GET", "/v/api/v1/mediadb/list")
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            for key in ("list", "items", "libraries"):
                value = data.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
        return []

    def _fetch_items_page(self, library_guid: str, item_types: List[str],
                          page: int) -> Tuple[List[dict], int]:
        body = {
            "tags": {"type": list(item_types)},
            "sort_type": "DESC",
            "sort_column": "create_time",
            "exclude_grouped_video": 1,
            "page": int(page),
            "page_size": PAGE_SIZE,
            "ancestor_guid": library_guid,
        }
        data = self._request("POST", "/v/api/v1/item/list", body)
        items: List[dict] = []
        total = 0
        if isinstance(data, list):
            items = [item for item in data if isinstance(item, dict)]
            total = len(items)
        elif isinstance(data, dict):
            raw_list = data.get("list") or data.get("items") or []
            if isinstance(raw_list, list):
                items = [item for item in raw_list if isinstance(item, dict)]
            try:
                total = int(data.get("total") or 0)
            except (TypeError, ValueError):
                total = 0
        return items, total

    def _list_items(self, library_guid: str, item_types: List[str]) -> List[dict]:
        """按库分页拉取指定类型条目"""
        collected: List[dict] = []
        for page in range(1, MAX_PAGES + 1):
            items, total = self._fetch_items_page(library_guid, item_types, page)
            if not items:
                break
            collected.extend(items)
            if total and len(collected) >= total:
                break
            if len(collected) >= MAX_ITEMS:
                break
        return collected[:MAX_ITEMS]

    def _list_seasons(self, tv_guid: str) -> List[dict]:
        """拉取某部剧的季列表（回退接口）"""
        data = self._request("GET", f"/v/api/v1/season/list/{tv_guid}")
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            raw_list = data.get("list") or data.get("items") or []
            if isinstance(raw_list, list):
                return [item for item in raw_list if isinstance(item, dict)]
        return []

    # ==================== 归一化 ====================

    @staticmethod
    def _map_item_type(value: Any) -> str:
        text = str(value or "").strip().lower()
        if text == "movie":
            return "Movie"
        if text in ("tv", "series", "show"):
            return "Series"
        return ""

    @staticmethod
    def _normalize_tmdb(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, bool):
            return ""
        if isinstance(value, (list, tuple)):
            value = value[0] if value else ""
        if isinstance(value, (int, float)):
            number = int(value)
            return str(number) if number > 0 else ""
        text = str(value).strip()
        if not text or text in ("0", "None", "null"):
            return ""
        match = re.search(r"\d+", text)
        return str(int(match.group(0))) if match else ""

    @staticmethod
    def _parse_year(raw: dict) -> str:
        for key in ("release_date", "first_air_date", "air_date", "year", "premiere_date"):
            value = raw.get(key)
            if not value:
                continue
            match = re.search(r"(1[89]\d{2}|20\d{2})", str(value))
            if match:
                return match.group(1)
        return ""

    @staticmethod
    def _parse_seasons_text(value: Any) -> List[int]:
        numbers = []
        for part in str(value or "").split(","):
            part = part.strip()
            if part.isdigit():
                number = int(part)
                if number > 0 and number not in numbers:
                    numbers.append(number)
        return sorted(numbers)

    @classmethod
    def _season_numbers_from_entries(cls, entries: List[dict]) -> List[int]:
        numbers = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            value = entry.get("season_number")
            if value is None:
                value = entry.get("index_number")
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            if number > 0 and number not in numbers:
                numbers.append(number)
        return sorted(numbers)

    @classmethod
    def _group_seasons_by_tv(cls, entries: List[dict]) -> Dict[str, List[int]]:
        grouped: Dict[str, List[int]] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            parent = str(entry.get("parent_guid") or "").strip()
            if not parent:
                continue
            try:
                number = int(entry.get("season_number"))
            except (TypeError, ValueError):
                continue
            if number <= 0:
                continue
            grouped.setdefault(parent, [])
            if number not in grouped[parent]:
                grouped[parent].append(number)
        for numbers in grouped.values():
            numbers.sort()
        return grouped

    def _normalize_items(self, raw_items: List[dict], season_map: Dict[str, List[int]],
                         previous: Dict[str, dict], now: int) -> List[dict]:
        """把飞牛条目归一化成媒体库缓存行（字段与 Emby 缓存一致）"""
        normalized: Dict[str, dict] = {}
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            guid = str(raw.get("guid") or "").strip()
            if not guid:
                continue
            item_type = self._map_item_type(raw.get("type"))
            if not item_type:
                continue
            title = str(raw.get("title") or raw.get("tv_title") or "").strip()
            original_title = str(raw.get("tv_title") or "").strip()
            if original_title == title:
                original_title = ""

            seasons = list(season_map.get(guid) or [])
            prev = previous.get(guid) or {}
            if seasons:
                season_checked_at = now
            else:
                seasons = self._parse_seasons_text(prev.get("season_numbers"))
                try:
                    season_checked_at = int(prev.get("season_checked_at") or 0)
                except (TypeError, ValueError):
                    season_checked_at = 0

            normalized[guid] = {
                "feiniu_id": guid,
                "name": title,
                "original_title": original_title,
                "year": self._parse_year(raw),
                "item_type": item_type,
                "provider_tmdb": self._normalize_tmdb(raw.get("trim_id")),
                "provider_imdb": self._normalize_imdb_id(raw.get("imdb_id")),
                "provider_tvdb": "",
                "season_numbers": ",".join(str(number) for number in seasons),
                "season_checked_at": season_checked_at,
                "last_updated": now,
            }
        return list(normalized.values())

    def _fill_seasons(self, rows: List[dict], now: int) -> int:
        """为季信息缺失或过期的剧集补全季列表（限量并发，失败保留旧值）"""
        pending = []
        for row in rows:
            if row.get("item_type") != "Series":
                continue
            checked_at = int(row.get("season_checked_at") or 0)
            # 校验过且未过期就跳过：即使结果为空（剧没有季）也缓存 7 天，避免每轮重复请求
            if now - checked_at <= SEASON_CACHE_TTL:
                continue
            pending.append(row)
        if not pending:
            return 0
        targets = pending[:max(0, int(SEASON_FETCH_BUDGET))]
        if not targets:
            return 0

        from concurrent.futures import ThreadPoolExecutor
        results: Dict[str, List[int]] = {}
        try:
            with ThreadPoolExecutor(max_workers=max(1, min(SEASON_WORKERS, len(targets)))) as pool:
                futures = {
                    pool.submit(self._list_seasons, row["feiniu_id"]): row
                    for row in targets
                }
                for future, row in futures.items():
                    try:
                        entries = future.result()
                    except Exception as exc:
                        logger.debug(f"飞牛影视补全季失败 {row.get('name')}: {exc}")
                        continue
                    results[row["feiniu_id"]] = self._season_numbers_from_entries(entries)
        except Exception as exc:
            logger.warning(f"飞牛影视季补全并发不可用，跳过本轮: {exc}")
            return 0

        filled = 0
        for row in targets:
            guid = row["feiniu_id"]
            if guid not in results:
                continue
            numbers = results[guid]
            row["season_numbers"] = ",".join(str(number) for number in numbers)
            row["season_checked_at"] = now
            if numbers:
                filled += 1
        return filled

    # ==================== 缓存刷新 ====================

    def refresh_local_cache(self, cal_db) -> dict:
        """全量拉取飞牛影视媒体库并写入本地缓存。"""
        if not self.is_configured():
            return {"success": False, "count": 0,
                    "message": "飞牛影视未配置，请先在插件设置中填写地址、用户名和密码"}
        started = time.time()
        try:
            self._ensure_token()
            libraries = self.fetch_libraries()
            if not libraries:
                return {"success": False, "count": 0,
                        "message": "飞牛影视未返回媒体库，请确认账号有媒体库访问权限"}

            raw_items: List[dict] = []
            season_entries: List[dict] = []
            failed_libraries: List[str] = []
            for library in libraries:
                guid = str(library.get("guid") or "").strip()
                if not guid:
                    continue
                category = str(library.get("category") or "").strip().lower()
                if category == "live":
                    continue
                title = str(library.get("title") or guid)
                try:
                    raw_items.extend(self._list_items(guid, ["Movie", "TV"]))
                except Exception as exc:
                    failed_libraries.append(f"{title}: {exc}")
                    logger.warning(f"飞牛影视媒体库「{title}」拉取失败: {exc}")
                try:
                    season_entries.extend(self._list_items(guid, ["Season"]))
                except Exception as exc:
                    logger.debug(f"飞牛影视媒体库「{title}」季条目拉取失败: {exc}")

            if not raw_items:
                detail = "；".join(failed_libraries) if failed_libraries else "媒体库为空或拉取失败"
                return {"success": False, "count": 0,
                        "message": f"飞牛影视未获取到任何影视条目（{detail}）"}

            previous = {}
            try:
                previous = cal_db.get_feiniu_season_cache() or {}
            except Exception as exc:
                logger.debug(f"读取飞牛影视季缓存失败: {exc}")

            now = int(time.time())
            season_map = self._group_seasons_by_tv(season_entries)
            rows = self._normalize_items(raw_items, season_map, previous, now)
            filled = self._fill_seasons(rows, now)

            cal_db.clear_feiniu_items()
            cal_db.upsert_feiniu_items_batch(rows)

            message = f"已缓存 {len(rows)} 条"
            if filled:
                message += f"，补全 {filled} 部剧的季信息"
            if failed_libraries:
                message += f"（{len(failed_libraries)} 个媒体库拉取失败）"
            elapsed = int((time.time() - started) * 1000)
            logger.info(f"飞牛影视媒体库缓存已更新：{message}，耗时 {elapsed}ms")
            self.last_error = None
            return {"success": True, "count": len(rows), "message": message}
        except Exception as exc:
            self.last_error = str(exc)
            logger.error(f"刷新飞牛影视媒体库缓存失败: {exc}")
            return {"success": False, "count": 0, "message": f"刷新失败: {exc}"}


__all__ = ["FeiniuService", "FeiniuError"]
