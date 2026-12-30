# -*- coding: utf-8 -*-
"""抖音 x-secsdk-web-signature 的离线回归。不访问网络。"""

from __future__ import annotations

import hashlib
import urllib.parse

from media_platform.douyin.web_sign import (
    SIGNATURE_PARAM,
    TIMESTAMP_PARAM,
    WEBSIGN_SALT,
    encode_component,
    encode_query,
    sign_query,
)


def test_encode_component_matches_encode_uri_component():
    assert encode_component("a=b") == "a%3Db"
    assert encode_component("a b") == "a%20b"
    assert encode_component("a+b") == "a%2Bb"
    assert encode_component("!*'()") == "!*'()"


def test_sign_query_appends_timestamp_and_signature():
    uifid = "visitor-id"
    query = encode_query({"aid": "6383", "uifid": uifid, "msToken": "token="})
    signed = sign_query(query, uifid, timestamp=1798131483)
    pairs = urllib.parse.parse_qsl(signed, keep_blank_values=True)
    names = [name for name, _ in pairs]

    assert names[-2:] == [TIMESTAMP_PARAM, SIGNATURE_PARAM]
    covered = signed.rsplit(f"&{SIGNATURE_PARAM}=", 1)[0]
    expected = hashlib.md5(
        f"{uifid}_1798131483_{WEBSIGN_SALT}_{covered}".encode("utf-8")
    ).hexdigest()
    assert pairs[-1][1] == expected
    assert "msToken=token%3D" in covered
    assert signed.startswith(covered)


def test_sign_query_is_idempotent_on_retry():
    query = "aid=6383&uifid=visitor-id"
    first = sign_query(query, "visitor-id", timestamp=100)
    second = sign_query(first, "visitor-id", timestamp=100)
    assert first == second


def test_sign_query_appends_missing_uifid():
    signed = sign_query("aid=6383", "visitor-id", timestamp=100)
    assert "uifid=visitor-id" in signed
    assert signed.index("uifid=visitor-id") < signed.index("timestamp=100")
