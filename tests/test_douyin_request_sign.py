# -*- coding: utf-8 -*-
"""抖音页面请求、翻页参数和创作者主页切换的回归。不访问网络。"""

from __future__ import annotations

import json
import urllib.parse

import pytest

from media_platform.douyin.client import DouYinClient
from media_platform.douyin.exception import DataFetchError
from media_platform.douyin.web_sign import sign_query

SEC_USER_ID = "MS4wLjABAAAAtest"
OTHER_SEC_USER_ID = "MS4wLjABAAAAother"
AWEME_ID = "7525538910311632128"


class _StubPage:
    def __init__(self, url: str = "https://www.douyin.com/"):
        self.url = url
        self.goto_urls: list[str] = []
        self.fetch_urls: list[str] = []
        self.fetch_credentials: list[str] = []
        self.fetch_uifid_headers: list[str] = []
        self._fetch_payloads: list[dict] = []
        self._fail_evaluate_once = False

    def queue_payload(self, payload: dict) -> None:
        self._fetch_payloads.append(payload)

    async def goto(self, url, wait_until=None):  # noqa: ANN001
        self.goto_urls.append(url)
        self.url = url

    async def wait_for_load_state(self, state):  # noqa: ANN001
        return None

    async def evaluate(self, expression, arg=None):  # noqa: ANN001
        if self._fail_evaluate_once and arg is not None:
            self._fail_evaluate_once = False
            raise Exception("Execution context was destroyed, most likely because of a navigation.")
        if "hasBdms" in expression:
            host = urllib.parse.urlparse(self.url).hostname or ""
            return {
                "host": host,
                "ready": True,
                "hasFetch": True,
                "hasBdms": True,
            }
        if arg is not None and "credentials" in expression:
            fetch_url = arg["url"] if isinstance(arg, dict) else arg
            self.fetch_urls.append(fetch_url)
            if 'credentials: "include"' in expression:
                self.fetch_credentials.append("include")
            if isinstance(arg, dict) and arg.get("uifid"):
                self.fetch_uifid_headers.append(arg.get("uifid"))
            payload = self._fetch_payloads.pop(0) if self._fetch_payloads else {
                "aweme_list": [],
                "has_more": 0,
                "max_cursor": 0,
                "status_code": 0,
            }
            if isinstance(payload, dict) and payload.get("__raw_text") is not None:
                return {"status": 200, "text": payload["__raw_text"]}
            if isinstance(payload, dict) and payload.get("__empty"):
                return {"status": 200, "text": ""}
            return {"status": 200, "text": json.dumps(payload)}
        if "localStorage" in expression and "HasUserLogin" not in expression and "xmst" not in expression:
            return {}
        return {
            "language": "zh-CN",
            "platform": "Win32",
            "hardwareConcurrency": 12,
            "deviceMemory": 32,
            "cookieEnabled": True,
            "onLine": True,
            "screenWidth": 2560,
            "screenHeight": 1440,
            "browserVersion": "158.0.0.0",
            "osName": "Windows",
            "osVersion": "10",
            "msToken": "token=",
            "webid": "7123456789012345678",
        }


def _make_client(page=None) -> DouYinClient:
    return DouYinClient(
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/158.0.0.0 Safari/537.36",
            "Cookie": "a=1",
            "Origin": "https://www.douyin.com/",
        },
        playwright_page=page if page is not None else _StubPage(),
        cookie_dict={"UIFID": "visitor-id", "s_v_web_id": "verify-fp"},
    )


def _query_params(url: str) -> dict:
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query, keep_blank_values=True))


@pytest.mark.asyncio
async def test_post_list_uses_page_fetch_with_credentials():
    page = _StubPage()
    page.queue_payload({"aweme_list": [{"aweme_id": AWEME_ID}], "has_more": 0, "max_cursor": 0})
    client = _make_client(page)

    result = await client.get_user_aweme_posts(SEC_USER_ID)

    assert result["aweme_list"][0]["aweme_id"] == AWEME_ID
    assert page.fetch_credentials == ["include"]
    assert len(page.fetch_urls) == 1
    parsed = urllib.parse.urlparse(page.fetch_urls[0])
    params = _query_params(page.fetch_urls[0])
    assert parsed.path == "/aweme/v1/web/aweme/post/"
    assert params["sec_user_id"] == SEC_USER_ID
    assert params["max_cursor"] == "0"
    assert params["from_user_page"] == "1"
    assert params["browser_platform"] == "Win32"
    assert params["uifid"] == "visitor-id"
    assert "verifyFp" not in params
    assert "fp" not in params
    assert "a_bogus" not in params
    assert "timestamp" not in params
    assert "x-secsdk-web-signature" not in params
    assert page.fetch_uifid_headers == ["visitor-id"]
    assert page.fetch_urls[0].startswith("/aweme/v1/web/aweme/post/")


@pytest.mark.asyncio
async def test_user_info_and_detail_keep_return_shape():
    page = _StubPage()
    page.queue_payload({"user": {"sec_uid": SEC_USER_ID}, "status_code": 0})
    page.queue_payload({"aweme_detail": {"aweme_id": AWEME_ID, "desc": "demo"}, "status_code": 0})
    client = _make_client(page)

    user_info = await client.get_user_info(SEC_USER_ID)
    detail = await client.get_video_by_id(AWEME_ID)

    assert user_info["user"]["sec_uid"] == SEC_USER_ID
    assert detail["aweme_id"] == AWEME_ID
    paths = [urllib.parse.urlparse(url).path for url in page.fetch_urls]
    assert paths == [
        "/aweme/v1/web/user/profile/other/",
        "/aweme/v1/web/aweme/detail/",
    ]
    detail_params = _query_params(page.fetch_urls[1])
    assert "verifyFp" not in detail_params
    assert "fp" not in detail_params


@pytest.mark.asyncio
async def test_pagination_requests_next_cursor_with_new_page_fetch():
    page = _StubPage()
    page.queue_payload({
        "aweme_list": [{"aweme_id": "1"}],
        "has_more": 1,
        "max_cursor": "111",
    })
    page.queue_payload({
        "aweme_list": [{"aweme_id": "2"}],
        "has_more": 0,
        "max_cursor": "222",
    })
    client = _make_client(page)

    posts = await client.get_all_user_aweme_posts(SEC_USER_ID)

    assert [item["aweme_id"] for item in posts] == ["1", "2"]
    assert len(page.fetch_urls) == 2
    first = _query_params(page.fetch_urls[0])
    second = _query_params(page.fetch_urls[1])
    assert first["max_cursor"] == "0"
    assert second["max_cursor"] == "111"
    assert page.fetch_urls[0] != page.fetch_urls[1]
    assert page.goto_urls == [f"https://www.douyin.com/user/{SEC_USER_ID}"]


@pytest.mark.asyncio
async def test_switch_creator_opens_matching_homepage():
    page = _StubPage()
    page.queue_payload({"user": {"sec_uid": SEC_USER_ID}})
    page.queue_payload({"aweme_list": [], "has_more": 0, "max_cursor": 0})
    page.queue_payload({"user": {"sec_uid": OTHER_SEC_USER_ID}})
    client = _make_client(page)

    await client.get_user_info(SEC_USER_ID)
    await client.get_user_aweme_posts(SEC_USER_ID, "0")
    await client.get_user_info(OTHER_SEC_USER_ID)

    assert page.goto_urls == [
        f"https://www.douyin.com/user/{SEC_USER_ID}",
        f"https://www.douyin.com/user/{OTHER_SEC_USER_ID}",
    ]
    assert page.url == f"https://www.douyin.com/user/{OTHER_SEC_USER_ID}"


@pytest.mark.asyncio
async def test_page_fetch_retries_after_navigation_destroyed_context():
    page = _StubPage(url=f"https://www.douyin.com/user/{SEC_USER_ID}")
    page._fail_evaluate_once = True
    page.queue_payload({"aweme_list": [], "has_more": 0})
    client = _make_client(page)
    client._opened_creator_id = SEC_USER_ID

    result = await client.get_user_aweme_posts(SEC_USER_ID)

    assert result["has_more"] == 0
    assert len(page.fetch_urls) == 1


@pytest.mark.asyncio
async def test_page_fetch_empty_or_non_json_raises():
    page = _StubPage(url=f"https://www.douyin.com/user/{SEC_USER_ID}")
    client = _make_client(page)
    client._opened_creator_id = SEC_USER_ID

    page.queue_payload({"__empty": True})
    page.queue_payload({"__empty": True})
    with pytest.raises(DataFetchError, match="empty response"):
        await client.get_user_aweme_posts(SEC_USER_ID)

    page.queue_payload({"__raw_text": "<html>nope</html>"})
    with pytest.raises(DataFetchError):
        await client.get_user_aweme_posts(SEC_USER_ID)


@pytest.mark.asyncio
async def test_search_query_skips_python_side_signature():
    page = _StubPage()
    page.queue_payload({"data": []})
    client = _make_client(page)

    await client.search_info_by_keyword("python")

    query = urllib.parse.urlparse(page.fetch_urls[0]).query
    assert "a_bogus=" not in query
    assert "x-secsdk-web-signature=" not in query
    assert "timestamp=" not in query


@pytest.mark.asyncio
async def test_httpx_path_still_signs_when_page_missing(monkeypatch):
    captured: dict = {}

    async def fake_a_bogus(uri, query_string, post_data, user_agent, page=None):  # noqa: ANN001
        captured["a_bogus_input"] = query_string
        return "bogus-value"

    async def fake_request(method, url, **kwargs):  # noqa: ANN001
        captured["url"] = url
        captured["kwargs"] = kwargs
        return {"aweme_list": [], "has_more": 0}

    client = DouYinClient(
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/158.0.0.0 Safari/537.36",
            "Cookie": "a=1",
            "Origin": "https://www.douyin.com/",
        },
        playwright_page=None,
        cookie_dict={"UIFID": "visitor-id", "s_v_web_id": "verify-fp"},
    )
    monkeypatch.setattr("media_platform.douyin.client.get_a_bogus", fake_a_bogus)
    monkeypatch.setattr(client, "request", fake_request)

    await client.get_user_aweme_posts(SEC_USER_ID)

    parsed = urllib.parse.urlparse(captured["url"])
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    params = dict(pairs)
    names = [name for name, _ in pairs]

    assert parsed.path == "/aweme/v1/web/aweme/post/"
    assert "params" not in captured["kwargs"]
    assert params["max_cursor"] == "0"
    assert params["a_bogus"] == "bogus-value"
    assert names[-2:] == ["timestamp", "x-secsdk-web-signature"]
    unsigned = parsed.query.rsplit("&timestamp=", 1)[0]
    timestamp = int(params["timestamp"])
    assert parsed.query == sign_query(unsigned, "visitor-id", timestamp=timestamp)
