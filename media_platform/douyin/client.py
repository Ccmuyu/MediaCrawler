# -*- coding: utf-8 -*-
# Copyright (c) 2025 relakkes@gmail.com
#
# This file is part of MediaCrawler project.
# Repository: https://github.com/NanmiCoder/MediaCrawler/blob/main/media_platform/douyin/client.py
# GitHub: https://github.com/NanmiCoder
# Licensed under NON-COMMERCIAL LEARNING LICENSE 1.1
#

# 声明：本代码仅供学习和研究目的使用。使用者应遵守以下原则：
# 1. 不得用于任何商业用途。
# 2. 使用时应遵守目标平台的使用条款和robots.txt规则。
# 3. 不得进行大规模爬取或对平台造成运营干扰。
# 4. 应合理控制请求频率，避免给目标平台带来不必要的负担。
# 5. 不得用于任何非法或不当的用途。
#
# 详细许可条款请参阅项目根目录下的LICENSE文件。
# 使用本代码即表示您同意遵守上述原则和LICENSE中的所有条款。

import asyncio
import copy
import json
import urllib.parse
from typing import TYPE_CHECKING, Any, Callable, Dict, Union, Optional

import httpx
from playwright.async_api import BrowserContext

from base.base_crawler import AbstractApiClient
from proxy.proxy_mixin import ProxyRefreshMixin
from tools import utils
from tools.httpx_util import make_async_client
from var import request_keyword_var

if TYPE_CHECKING:
    from proxy.proxy_ip_pool import ProxyIpPool

from .exception import *
from .field import *
from .help import *
from .web_sign import encode_query, sign_query

# 抖音边缘网关 ArgusSecurityPlugin 要求的请求头。网关目前不校验取值，
# 传固定字符串即可；将来若开始真校验，会重新出现 "Signature Not Found"。
DOUYIN_ARGUS_HEADER_VALUE = "1"

# 从当前页面读取浏览器环境和会话字段。列表请求的公共参数要和真实页面一致。
_PAGE_ENV_JS = """() => {
  const ua = navigator.userAgent || "";
  const chrome = ua.match(/Chrome\\/([\\d.]+)/);
  let osName = "Windows";
  let osVersion = "10";
  if (/Mac OS X/.test(ua)) {
    osName = "Mac OS";
    const matched = ua.match(/Mac OS X (\\d+)[._](\\d+)(?:[._](\\d+))?/);
    osVersion = matched ? [matched[1], matched[2], matched[3] || "0"].join(".") : "10.15.7";
  }
  const findWebId = () => {
    try {
      const tea = JSON.parse(localStorage.getItem("__tea_cache_tokens_6383") || "{}");
      const teaId = String(tea.web_id || tea.user_unique_id || "");
      if (/^\\d{15,}$/.test(teaId)) return teaId;
    } catch (e) {}
    try {
      for (const key of ["webid", "web_id", "user_unique_id"]) {
        const value = localStorage.getItem(key) || "";
        if (/^\\d{15,}$/.test(value)) return value;
      }
    } catch (e) {}
    return "";
  };
  let msToken = "";
  try { msToken = localStorage.getItem("xmst") || ""; } catch (e) {}
  return {
    language: navigator.language || "zh-CN",
    platform: navigator.platform || "Win32",
    hardwareConcurrency: navigator.hardwareConcurrency || 8,
    deviceMemory: navigator.deviceMemory || 8,
    cookieEnabled: navigator.cookieEnabled !== false,
    onLine: navigator.onLine !== false,
    screenWidth: (window.screen && screen.width) || 1920,
    screenHeight: (window.screen && screen.height) || 1080,
    browserVersion: chrome ? chrome[1] : "",
    osName,
    osVersion,
    msToken,
    webid: findWebId(),
  };
}"""

# 页面脚本会挂钩 fetch 并补 a_bogus / timestamp / 网页签名。这里只拿回状态和正文。
# verifyFp / fp 必须留给页面脚本补，预先写进 query 会被网关判 Sign Invalid。
_PAGE_FETCH_JS = """async ({ url, uifid }) => {
  try {
    const headers = { "Accept": "application/json, text/plain, */*" };
    if (uifid) headers["uifid"] = uifid;
    const resp = await fetch(url, {
      method: "GET",
      credentials: "include",
      headers,
    });
    return { status: resp.status, text: await resp.text() };
  } catch (err) {
    return { status: 0, text: "", error: String((err && err.message) || err) };
  }
}"""

_PAGE_READY_JS = """() => ({
  host: location.host || "",
  ready: document.readyState === "interactive" || document.readyState === "complete",
  hasFetch: typeof window.fetch === "function",
  hasBdms: Boolean(window.bdms),
})"""


class DouYinClient(AbstractApiClient, ProxyRefreshMixin):

    def __init__(
        self,
        timeout=60,  # If the crawl media option is turned on, Douyin’s short videos will require a longer timeout.
        proxy=None,
        *,
        headers: Dict,
        playwright_page: Optional[Page],
        cookie_dict: Dict,
        proxy_ip_pool: Optional["ProxyIpPool"] = None,
    ):
        self.proxy = proxy
        self.timeout = timeout
        self.headers = headers
        # 抖音边缘网关的 ArgusSecurityPlugin 会对这批接口做业务前置校验，缺少
        # x-tt-argus 头时直接 403，响应体为
        # "Blocked by ArgusSecurityPlugin Uifid Not Found"（补了 uifid 但没这个头则是
        # "... Signature Not Found"）。当前网关尚未校验该头的值，可传任意字符串；
        # 一旦升级到真校验，需要改为 WebView 内注入 JS 让页面自带 SDK 补齐。
        self.headers.setdefault("x-tt-argus", DOUYIN_ARGUS_HEADER_VALUE)
        uifid = cookie_dict.get("UIFID") or cookie_dict.get("UIFID_TEMP", "")
        if uifid:
            self.headers.setdefault("uifid", uifid)
        self._host = "https://www.douyin.com"
        self.cookie_urls = [
            "https://douyin.com",
            self._host,
            "https://creator.douyin.com",
            "https://douhot.douyin.com",
            "https://live.douyin.com",
        ]
        self.playwright_page = playwright_page
        self.cookie_dict = cookie_dict
        self._page_env: Optional[Dict] = None
        self._webid = ""
        self._opened_creator_id = ""
        # Initialize proxy pool (from ProxyRefreshMixin)
        self.init_proxy_pool(proxy_ip_pool)

    def _uifid(self) -> str:
        return self.cookie_dict.get("UIFID") or self.cookie_dict.get("UIFID_TEMP", "")

    def _verify_fp(self) -> str:
        return self.cookie_dict.get("s_v_web_id", "")

    def _is_navigation_error(self, exc: Exception) -> bool:
        text = str(exc).lower()
        return "destroyed" in text or "navigation" in text or "target closed" in text

    def _request_path(self, url: Any) -> str:
        try:
            parsed = urllib.parse.urlparse(str(url))
            return parsed.path or str(url).split("?", 1)[0]
        except Exception:
            return "<url>"

    async def _evaluate_with_retry(self, expression: str, arg: Any = None, retries: int = 4) -> Any:
        """页面跳转会拆掉执行上下文，等文档稳定后重试。"""
        last_error: Optional[Exception] = None
        for attempt in range(retries):
            try:
                if arg is None:
                    return await self.playwright_page.evaluate(expression)
                return await self.playwright_page.evaluate(expression, arg)
            except Exception as exc:
                last_error = exc
                if not self._is_navigation_error(exc) or attempt == retries - 1:
                    raise
                utils.logger.warning("[DouYinClient] 页面导航导致执行上下文失效，等待后重试")
                try:
                    await self.playwright_page.wait_for_load_state("domcontentloaded")
                except Exception:
                    pass
                await asyncio.sleep(0.6)
        raise last_error

    async def _read_page_env(self) -> Dict:
        if self._page_env is not None:
            return self._page_env
        env: Dict = {}
        if self.playwright_page is not None:
            try:
                env = await self._evaluate_with_retry(_PAGE_ENV_JS) or {}
            except Exception as exc:
                utils.logger.warning("[DouYinClient] 读取页面环境失败，改用请求头回退: %s", exc)
                env = {}
        if not isinstance(env, dict):
            env = {}
        self._page_env = env
        return env

    def _browser_version(self, env: Dict, user_agent: str) -> str:
        version = str(env.get("browserVersion") or "")
        if version:
            return version
        marker = "Chrome/"
        if marker in user_agent:
            return user_agent.split(marker, 1)[1].split(" ", 1)[0]
        return "131.0.0.0"

    async def _common_params(self, headers: Dict) -> Dict:
        env = await self._read_page_env()
        user_agent = headers.get("User-Agent", "")
        browser_version = self._browser_version(env, user_agent)
        if not self._webid:
            self._webid = str(env.get("webid") or "") or get_web_id()
        platform = str(env.get("platform") or "")
        if not platform:
            platform = "Win32" if "Windows" in user_agent else "MacIntel"
        os_name = str(env.get("osName") or ("Windows" if "Windows" in user_agent else "Mac OS"))
        os_version = str(env.get("osVersion") or ("10" if os_name == "Windows" else "10.15.7"))
        return {
            "device_platform": "webapp",
            "aid": "6383",
            "channel": "channel_pc_web",
            "update_version_code": "170400",
            "pc_client_type": "1",
            "pc_libra_divert": os_name,
            "support_h265": "1",
            "support_dash": "1",
            "cpu_core_num": str(env.get("hardwareConcurrency") or 8),
            "version_code": "290100",
            "version_name": "29.1.0",
            "cookie_enabled": "true" if env.get("cookieEnabled", True) else "false",
            "screen_width": str(env.get("screenWidth") or 1920),
            "screen_height": str(env.get("screenHeight") or 1080),
            "browser_language": str(env.get("language") or "zh-CN"),
            "browser_platform": platform,
            "browser_name": "Chrome",
            "browser_version": browser_version,
            "browser_online": "true" if env.get("onLine", True) else "false",
            "engine_name": "Blink",
            "engine_version": browser_version,
            "os_name": os_name,
            "os_version": os_version,
            "device_memory": str(env.get("deviceMemory") or 8),
            "platform": "PC",
            "downlink": "10",
            "effective_type": "4g",
            "round_trip_time": "50",
            "webid": self._webid,
            "msToken": str(env.get("msToken") or ""),
        }

    async def _fill_unsigned_params(self, params: Dict, headers: Dict) -> Dict:
        prepared = dict(params)
        # 页面脚本会自己补 verifyFp / fp；预先带上会被 Argus 判 Sign Invalid。
        for stale_key in ("a_bogus", "timestamp", "x-secsdk-web-signature", "verifyFp", "fp"):
            prepared.pop(stale_key, None)
        prepared.update(await self._common_params(headers))
        uifid = self._uifid()
        if uifid and not prepared.get("uifid"):
            prepared["uifid"] = uifid
        return prepared

    async def _wait_douyin_page_ready(self) -> None:
        """确认当前页是抖音，并等到签名脚本可用。"""
        last_state: Dict = {}
        for _ in range(20):
            try:
                await self.playwright_page.wait_for_load_state("domcontentloaded")
            except Exception:
                pass
            try:
                last_state = await self._evaluate_with_retry(_PAGE_READY_JS) or {}
            except Exception as exc:
                if not self._is_navigation_error(exc):
                    raise
                await asyncio.sleep(0.4)
                continue
            host = str(last_state.get("host") or "")
            if host and host != "www.douyin.com":
                raise DataFetchError(f"current page is not www.douyin.com, host={host}")
            if last_state.get("ready") and last_state.get("hasFetch") and last_state.get("hasBdms"):
                return
            await asyncio.sleep(0.4)
        host = str(last_state.get("host") or "")
        if host != "www.douyin.com":
            raise DataFetchError(f"current page is not www.douyin.com, host={host or 'unknown'}")
        if not last_state.get("hasFetch"):
            raise DataFetchError("douyin page fetch is not ready")
        utils.logger.warning("[DouYinClient] 未检测到 bdms，继续用当前页发请求")

    async def _ensure_douyin_origin(self) -> None:
        current = str(getattr(self.playwright_page, "url", "") or "")
        host = urllib.parse.urlparse(current).hostname or ""
        if host != "www.douyin.com":
            await self.playwright_page.goto(self._host, wait_until="domcontentloaded")
            self._page_env = None
            self._opened_creator_id = ""
        await self._wait_douyin_page_ready()

    async def open_creator_homepage(self, sec_user_id: str) -> None:
        """打开创作者主页，让后续接口在该页现场签名。同一人翻页不重复打开。"""
        if not sec_user_id or self.playwright_page is None:
            return
        target = f"{self._host}/user/{sec_user_id}"
        current = str(getattr(self.playwright_page, "url", "") or "")
        already_open = (
            self._opened_creator_id == sec_user_id
            and urllib.parse.urlparse(current).hostname == "www.douyin.com"
        )
        if not already_open:
            if f"/user/{sec_user_id}" not in current:
                utils.logger.info("[DouYinClient] 打开创作者主页 sec_user_id:%s", sec_user_id)
                await self.playwright_page.goto(target, wait_until="domcontentloaded")
            self._page_env = None
            self._opened_creator_id = sec_user_id
        await self._wait_douyin_page_ready()
        current = str(getattr(self.playwright_page, "url", "") or "")
        host = urllib.parse.urlparse(current).hostname or ""
        if host != "www.douyin.com":
            raise DataFetchError(f"creator homepage is not www.douyin.com, host={host or 'unknown'}")

    async def _parse_page_fetch_result(self, uri: str, result: Any) -> Dict:
        if not isinstance(result, dict):
            utils.logger.error("[DouYinClient] 页面请求返回异常 uri=%s", uri)
            raise DataFetchError("page fetch returned invalid result")
        status = result.get("status")
        text = result.get("text") or ""
        error = result.get("error")
        if error:
            utils.logger.error("[DouYinClient] 页面请求失败 uri=%s", uri)
            raise DataFetchError(f"page fetch failed, uri={uri}")
        if text == "blocked":
            utils.logger.error("[DouYinClient] 页面请求被拦截 uri=%s status=%s", uri, status)
            raise DataFetchError("account blocked")
        if not text:
            utils.logger.error("[DouYinClient] 页面响应为空 uri=%s status=%s", uri, status)
            raise DataFetchError(f"empty response, status={status}")
        try:
            payload = json.loads(text)
        except Exception as exc:
            utils.logger.error("[DouYinClient] 页面响应不是 JSON uri=%s status=%s", uri, status)
            raise DataFetchError(f"{exc}, {text[:500]}")
        if not isinstance(payload, dict):
            utils.logger.error("[DouYinClient] 页面响应 JSON 不是对象 uri=%s status=%s", uri, status)
            raise DataFetchError("page response json is not an object")
        return payload

    async def _get_via_page(self, uri: str, params: Optional[Dict], headers: Dict) -> Dict:
        """在当前抖音页里发 GET。每次都重新请求，不复用页面已经加载过的签名 URL。"""
        last_error: Optional[Exception] = None
        for attempt in range(2):
            await self._ensure_douyin_origin()
            query = ""
            if params:
                query = encode_query(await self._fill_unsigned_params(params, headers))
            # 相对路径留在当前 www.douyin.com 页，由页面脚本补签名。
            url = uri if uri.startswith("http") or uri.startswith("/") else f"/{uri}"
            if query:
                url = f"{url}?{query}"
            try:
                result = await self._evaluate_with_retry(
                    _PAGE_FETCH_JS,
                    {"url": url, "uifid": self._uifid()},
                )
                return await self._parse_page_fetch_result(uri, result)
            except DataFetchError as exc:
                last_error = exc
                if "empty response" not in str(exc) or attempt == 1:
                    raise
                utils.logger.warning("[DouYinClient.get] 页面响应为空，重新请求一次: %s", uri)
                await asyncio.sleep(1)
            except Exception as exc:
                utils.logger.error("[DouYinClient] 页面请求异常 uri=%s", uri)
                raise DataFetchError(f"page fetch failed, uri={uri}") from exc
        raise last_error

    async def __process_req_params(
        self,
        uri: str,
        params: Optional[Dict] = None,
        headers: Optional[Dict] = None,
        request_method="GET",
    ):

        if not params:
            return ""
        headers = headers or self.headers
        for stale_key in ("a_bogus", "timestamp", "x-secsdk-web-signature"):
            params.pop(stale_key, None)

        params.update(await self._common_params(headers))
        uifid = self._uifid()
        verify_fp = self._verify_fp()
        if uifid and not params.get("uifid"):
            params["uifid"] = uifid
        if verify_fp:
            params.setdefault("verifyFp", verify_fp)
            params.setdefault("fp", verify_fp)

        query_string = encode_query(params)

        # 20240927 a-bogus update (JS version)
        post_data = {}
        if request_method == "POST":
            post_data = params

        # 搜索接口走另一套校验，带上网页签名会被拒绝。
        if "/v1/web/general/search" not in uri:
            a_bogus = await get_a_bogus(uri, query_string, post_data, headers["User-Agent"], self.playwright_page)
            params["a_bogus"] = a_bogus
            query_string = encode_query(params)
            query_string = sign_query(query_string, params.get("uifid") or uifid)
        return query_string

    async def request(self, method, url, **kwargs):
        # Check whether the proxy has expired before each request
        await self._refresh_proxy_if_expired()

        async with make_async_client(proxy=self.proxy) as client:
            response = await client.request(method, url, timeout=self.timeout, **kwargs)
        request_path = self._request_path(url)
        if response.text == "blocked":
            utils.logger.error("[DouYinClient.request] status=%s path=%s body=blocked", response.status_code, request_path)
            raise DataFetchError("account blocked")
        if not response.text:
            utils.logger.error(
                "[DouYinClient.request] 响应为空 status=%s path=%s",
                response.status_code,
                request_path,
            )
            raise DataFetchError(f"empty response, status={response.status_code}")
        try:
            return response.json()
        except Exception as e:
            raise DataFetchError(f"{e}, {response.text[:500]}")

    async def get(self, uri: str, params: Optional[Dict] = None, headers: Optional[Dict] = None):
        """有页面时走当前页 fetch，让页面脚本现场签名；没有页面时保留 httpx。"""
        headers = headers or self.headers
        req_params = dict(params) if params else None
        if self.playwright_page is not None:
            return await self._get_via_page(uri, req_params, headers)

        last_error: Optional[Exception] = None
        for attempt in range(2):
            query = await self.__process_req_params(uri, req_params, headers) if req_params else ""
            url = f"{self._host}{uri}"
            if query:
                url = f"{url}?{query}"
            try:
                # 签名覆盖的是这份 query 原文，交给 httpx 再编码会改字节，校验失败。
                return await self.request(method="GET", url=url, headers=headers)
            except DataFetchError as exc:
                last_error = exc
                if "empty response" not in str(exc) or attempt == 1:
                    raise
                utils.logger.warning("[DouYinClient.get] 响应为空，重新签名后再请求一次: %s", uri)
                await asyncio.sleep(1)
        raise last_error

    async def post(self, uri: str, data: dict, headers: Optional[Dict] = None):
        await self.__process_req_params(uri, data, headers, request_method="POST")
        headers = headers or self.headers
        return await self.request(method="POST", url=f"{self._host}{uri}", data=data, headers=headers)

    async def pong(self, browser_context: BrowserContext) -> bool:
        local_storage = await self.playwright_page.evaluate("() => window.localStorage")
        if local_storage.get("HasUserLogin", "") == "1":
            return True

        _, cookie_dict = await utils.convert_browser_context_cookies(
            browser_context,
            urls=self.cookie_urls,
        )
        return cookie_dict.get("LOGIN_STATUS") == "1"

    async def update_cookies(self, browser_context: BrowserContext, urls: Optional[list[str]] = None):
        cookie_str, cookie_dict = await utils.convert_browser_context_cookies(
            browser_context,
            urls=urls or self.cookie_urls,
        )
        self.headers["Cookie"] = cookie_str
        self.cookie_dict = cookie_dict
        uifid = self._uifid()
        if uifid:
            self.headers["uifid"] = uifid
        self._page_env = None
        self._opened_creator_id = ""

    async def search_info_by_keyword(
        self,
        keyword: str,
        offset: int = 0,
        search_channel: SearchChannelType = SearchChannelType.GENERAL,
        sort_type: SearchSortType = SearchSortType.GENERAL,
        publish_time: PublishTimeType = PublishTimeType.UNLIMITED,
        search_id: str = "",
    ):
        """
        DouYin Web Search API
        :param keyword:
        :param offset:
        :param search_channel:
        :param sort_type:
        :param publish_time: ·
        :param search_id: ·
        :return:
        """
        query_params = {
            'search_channel': search_channel.value,
            'enable_history': '1',
            'keyword': keyword,
            'search_source': 'tab_search',
            'query_correct_type': '1',
            'is_filter_search': '0',
            'from_group_id': '7378810571505847586',
            'offset': offset,
            'count': '15',
            'need_filter_settings': '1',
            'list_type': 'multi',
            'search_id': search_id,
        }
        if sort_type.value != SearchSortType.GENERAL.value or publish_time.value != PublishTimeType.UNLIMITED.value:
            query_params["filter_selected"] = json.dumps({"sort_type": str(sort_type.value), "publish_time": str(publish_time.value)})
            query_params["is_filter_search"] = 1
            query_params["search_source"] = "tab_search"
        referer_url = f"https://www.douyin.com/search/{keyword}?aid=f594bbd9-a0e2-4651-9319-ebe3cb6298c1&type=general"
        headers = copy.copy(self.headers)
        headers["Referer"] = urllib.parse.quote(referer_url, safe=':/')
        return await self.get("/aweme/v1/web/general/search/single/", query_params, headers=headers)

    async def get_video_by_id(self, aweme_id: str) -> Any:
        """
        DouYin Video Detail API
        :param aweme_id:
        :return:
        """
        # 抖音 detail 接口的 Argus 风控要求这两个参数成套出现，缺一则直接 403
        # （响应体为 "Blocked by ArgusSecurityPlugin Uifid Not Found"）：
        #   uifid         = UIFID cookie，没有时退到 UIFID_TEMP
        #   verifyFp / fp = s_v_web_id cookie
        # 必须用 cookie 里的 s_v_web_id：实测 uifid 搭配自生成的 verifyFp 会被判成
        # "Signature Not Found"，两者同源才能通过。
        s_v_web_id = self.cookie_dict.get("s_v_web_id", "")
        params = {
            "aweme_id": aweme_id,
            "uifid": self.cookie_dict.get("UIFID") or self.cookie_dict.get("UIFID_TEMP", ""),
            "verifyFp": s_v_web_id,
            "fp": s_v_web_id,
        }
        headers = copy.copy(self.headers)
        del headers["Origin"]
        res = await self.get("/aweme/v1/web/aweme/detail/", params, headers)
        return res.get("aweme_detail", {})

    async def get_aweme_comments(self, aweme_id: str, cursor: int = 0):
        """get note comments

        """
        uri = "/aweme/v1/web/comment/list/"
        params = {"aweme_id": aweme_id, "cursor": cursor, "count": 20, "item_type": 0}
        keywords = request_keyword_var.get()
        referer_url = "https://www.douyin.com/search/" + keywords + '?aid=3a3cec5a-9e27-4040-b6aa-ef548c2c1138&publish_time=0&sort_type=0&source=search_history&type=general'
        headers = copy.copy(self.headers)
        headers["Referer"] = urllib.parse.quote(referer_url, safe=':/')
        return await self.get(uri, params)

    async def get_sub_comments(self, aweme_id: str, comment_id: str, cursor: int = 0):
        """
            获取子评论
        """
        uri = "/aweme/v1/web/comment/list/reply/"
        params = {
            'comment_id': comment_id,
            "cursor": cursor,
            "count": 20,
            "item_type": 0,
            "item_id": aweme_id,
        }
        keywords = request_keyword_var.get()
        referer_url = "https://www.douyin.com/search/" + keywords + '?aid=3a3cec5a-9e27-4040-b6aa-ef548c2c1138&publish_time=0&sort_type=0&source=search_history&type=general'
        headers = copy.copy(self.headers)
        headers["Referer"] = urllib.parse.quote(referer_url, safe=':/')
        return await self.get(uri, params)

    async def get_aweme_all_comments(
        self,
        aweme_id: str,
        crawl_interval: float = 1.0,
        is_fetch_sub_comments=False,
        callback: Optional[Callable] = None,
        max_count: int = 10,
    ):
        """
        获取帖子的所有评论，包括子评论
        :param aweme_id: 帖子ID
        :param crawl_interval: 抓取间隔
        :param is_fetch_sub_comments: 是否抓取子评论
        :param callback: 回调函数，用于处理抓取到的评论
        :param max_count: 一次帖子爬取的最大评论数量
        :return: 评论列表
        """
        result = []
        comments_has_more = 1
        comments_cursor = 0
        while comments_has_more and len(result) < max_count:
            comments_res = await self.get_aweme_comments(aweme_id, comments_cursor)
            comments_has_more = comments_res.get("has_more", 0)
            comments_cursor = comments_res.get("cursor", 0)
            comments = comments_res.get("comments", [])
            if not comments:
                continue
            if len(result) + len(comments) > max_count:
                comments = comments[:max_count - len(result)]
            result.extend(comments)
            if callback:  # If there is a callback function, execute the callback function
                await callback(aweme_id, comments)

            await asyncio.sleep(crawl_interval)
            if not is_fetch_sub_comments:
                continue
            # Get secondary reviews
            for comment in comments:
                reply_comment_total = comment.get("reply_comment_total")

                if reply_comment_total > 0:
                    comment_id = comment.get("cid")
                    sub_comments_has_more = 1
                    sub_comments_cursor = 0

                    while sub_comments_has_more:
                        sub_comments_res = await self.get_sub_comments(aweme_id, comment_id, sub_comments_cursor)
                        sub_comments_has_more = sub_comments_res.get("has_more", 0)
                        sub_comments_cursor = sub_comments_res.get("cursor", 0)
                        sub_comments = sub_comments_res.get("comments", [])

                        if not sub_comments:
                            continue
                        result.extend(sub_comments)
                        if callback:  # If there is a callback function, execute the callback function
                            await callback(aweme_id, sub_comments)
                        await asyncio.sleep(crawl_interval)
        return result

    async def get_user_info(self, sec_user_id: str):
        uri = "/aweme/v1/web/user/profile/other/"
        params = {
            "sec_user_id": sec_user_id,
            "publish_video_strategy_type": 2,
            "personal_center_strategy": 1,
        }
        await self.open_creator_homepage(sec_user_id)
        return await self.get(uri, params)

    async def get_user_aweme_posts(self, sec_user_id: str, max_cursor: str = "") -> Dict:
        uri = "/aweme/v1/web/aweme/post/"
        params = {
            "sec_user_id": sec_user_id,
            "max_cursor": max_cursor or "0",
            "locate_query": "false",
            "show_live_replay_strategy": 1,
            "need_time_list": 1,
            "time_list_query": 0,
            "whale_cut_token": "",
            "cut_version": 1,
            "count": 18,
            "publish_video_strategy_type": 2,
            "from_user_page": 1,
        }
        headers = copy.copy(self.headers)
        headers["Referer"] = f"https://www.douyin.com/user/{sec_user_id}"
        await self.open_creator_homepage(sec_user_id)
        return await self.get(uri, params, headers=headers)

    async def get_all_user_aweme_posts(self, sec_user_id: str, callback: Optional[Callable] = None):
        """按 max_cursor 翻完创作者的作品列表。每页先交给 callback，再请求下一页。

        callback 被 await，所以这一页的详情和下载没结束就不会发下一页请求。
        第二个参数是从 1 开始的页码，方便调用方打进度。
        返回值仍是全部列表项，供翻完后抓评论；它不包含下载结果。
        """
        posts_has_more = 1
        max_cursor = "0"
        result = []
        page_no = 0
        while posts_has_more == 1:
            aweme_post_res = await self.get_user_aweme_posts(sec_user_id, max_cursor)
            posts_has_more = aweme_post_res.get("has_more", 0)
            max_cursor = aweme_post_res.get("max_cursor")
            aweme_list = aweme_post_res.get("aweme_list") if aweme_post_res.get("aweme_list") else []
            page_no += 1
            # 有 callback 时由调用方打带累计下载数的进度，这里不再重复一行页码
            if callback:
                await callback(aweme_list, page_no)
            else:
                utils.logger.info(
                    "[DouYinClient.get_all_user_aweme_posts] 第 %s 页，本页 %s 条 sec_user_id:%s",
                    page_no,
                    len(aweme_list),
                    sec_user_id,
                )
            result.extend(aweme_list)
        return result

    async def resolve_short_url(self, short_url: str) -> str:
        """
        解析抖音短链接,获取重定向后的真实URL
        Args:
            short_url: 短链接,如 https://v.douyin.com/iF12345ABC/
        Returns:
            重定向后的完整URL
        """
        async with make_async_client(proxy=self.proxy, follow_redirects=False) as client:
            try:
                utils.logger.info(f"[DouYinClient.resolve_short_url] Resolving short URL: {short_url}")
                response = await client.get(short_url, timeout=10)

                # Short links usually return a 302 redirect
                if response.status_code in [301, 302, 303, 307, 308]:
                    redirect_url = response.headers.get("Location", "")
                    utils.logger.info(f"[DouYinClient.resolve_short_url] Resolved to: {redirect_url}")
                    return redirect_url
                else:
                    utils.logger.warning(f"[DouYinClient.resolve_short_url] Unexpected status code: {response.status_code}")
                    return ""
            except Exception as e:
                utils.logger.error(f"[DouYinClient.resolve_short_url] Failed to resolve short URL: {e}")
                return ""
