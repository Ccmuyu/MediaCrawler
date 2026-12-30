# -*- coding: utf-8 -*-
# Copyright (c) 2025 relakkes@gmail.com
#
# This file is part of MediaCrawler project.
# Repository: https://github.com/NanmiCoder/MediaCrawler/blob/main/media_platform/douyin/web_sign.py
# GitHub: https://github.com/NanmiCoder
# Licensed under NON-COMMERCIAL LEARNING LICENSE 1.1
#

"""抖音网页接口的 x-secsdk-web-signature。

页面安全 SDK 会在请求发出前改写 URL：先追加秒级 timestamp，再对规范化后的
query 计算 32 位 MD5。签名覆盖的字节必须和实际发出的 query 一致。
"""

from __future__ import annotations

import hashlib
import time
import urllib.parse
from typing import Any, Mapping, Optional

# SDK 常量池里的固定盐，与账号和会话无关。SDK 包更新后这个值可能变化。
WEBSIGN_SALT = "A96D855A08C0A9707F8BEF0D9A527E4E"
SIGNATURE_PARAM = "x-secsdk-web-signature"
TIMESTAMP_PARAM = "timestamp"
UIFID_PARAM = "uifid"

# encodeURIComponent 不编码的字符。quote 默认保留 A-Za-z0-9_.-~，这里补上 !*'()。
_ENCODE_SAFE = "!*'()"


def encode_component(value: Any) -> str:
    """按 JS encodeURIComponent 编码单个 query 值。"""
    if value is None:
        value = ""
    return urllib.parse.quote(str(value), safe=_ENCODE_SAFE, encoding="utf-8")


def encode_query(params: Mapping[str, Any]) -> str:
    """把参数字典编成保持插入顺序的 query。"""
    parts = []
    for key, value in params.items():
        parts.append(f"{key}={encode_component(value)}")
    return "&".join(parts)


def _query_pairs(query: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for part in query.split("&"):
        if not part:
            continue
        name, _, value = part.partition("=")
        pairs.append((urllib.parse.unquote_plus(name), urllib.parse.unquote_plus(value)))
    return pairs


def canonical_query(query: str) -> str:
    """规范化已有 query：顺序不变，值按 encodeURIComponent 重编码。"""
    return "&".join(f"{name}={encode_component(value)}" for name, value in _query_pairs(query))


def sign_query(
    query: str,
    uifid: str,
    timestamp: Optional[int] = None,
) -> str:
    """给 query 追加 timestamp 和 x-secsdk-web-signature，返回应当原样发送的 query。

    已有的 timestamp / 签名字段会先去掉，避免重试时重复追加。
    query 里没有 uifid 时，用传入的访客 ID 补到签名覆盖范围末尾。
    """
    stamp = str(int(time.time() if timestamp is None else timestamp))
    pairs = [
        (name, value)
        for name, value in _query_pairs(query)
        if name not in (TIMESTAMP_PARAM, SIGNATURE_PARAM)
    ]
    if uifid and not any(name == UIFID_PARAM for name, _ in pairs):
        pairs.append((UIFID_PARAM, uifid))
    pairs.append((TIMESTAMP_PARAM, stamp))
    covered = "&".join(f"{name}={encode_component(value)}" for name, value in pairs)
    sign_uifid = uifid
    for name, value in pairs:
        if name == UIFID_PARAM and value:
            sign_uifid = value
            break
    signature = hashlib.md5(
        f"{sign_uifid}_{stamp}_{WEBSIGN_SALT}_{covered}".encode("utf-8")
    ).hexdigest()
    return f"{covered}&{SIGNATURE_PARAM}={signature}"
