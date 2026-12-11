#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Codo OpenAPI AK/SK Tornado 客户端。

复用 SDK 已有实现，不修改 ``websdk2/openapi_client.py`` 与 ``openapi_sign.py``：

- 同步请求与公开 API：``websdk2.openapi_client.OpenAPIClient``
- CODO1 签名：``websdk2.openapi_sign.build_auth_headers``

本文件只补三件事：

1. Tornado 异步 ``do_action_with_async``；
2. 网关协议边角处理：DELETE 不签 body、query 规范化后原样发送、不自动跟重定向；
3. ``get_codo_client()`` 工厂：配了 AK/SK 走 OpenAPI，否则回落 AcsClient。

协议对齐 codo-gateway 的 ``openapi_auth.lua`` / ``openapi_sign.lua``。

用法::

    from websdk2.openapi_tornado import get_codo_client

    client = get_codo_client()
    resp = client.do_action_v2(method="GET", url="/api/p/v4/biz/")
    body = await client.do_action_with_async(method="GET", url="/api/agent/v1/agent/info")

配置（settings 字典或环境变量）::

    openapi_access_key / CODO_OPENAPI_AK
    openapi_secret_key / CODO_OPENAPI_SK
    openapi_enabled    / CODO_OPENAPI_ENABLED   auto|on|off

``auto`` 配了 AK/SK 就走 OpenAPI，否则回落 AcsClient；``on`` 缺凭证直接报错；
``off`` 强制走 AcsClient，便于不改代码回滚。
"""

import json
import logging
import os
from typing import Any, Mapping, Optional
from urllib.parse import parse_qs, urlparse

import requests
from tornado.httpclient import AsyncHTTPClient

from .client import AcsClient
from .configs import configs
from .consts import const
from .openapi_client import OpenAPIClient
from .openapi_sign import build_auth_headers, canonical_query

logger = logging.getLogger(__name__)

SDK_METHOD = "zQtY4sw7sqYspVLrqV"
OPENAPI_AK_KEY = "openapi_access_key"
OPENAPI_SK_KEY = "openapi_secret_key"
OPENAPI_ENABLED_KEY = "openapi_enabled"
OPENAPI_AK_ENV = "CODO_OPENAPI_AK"
OPENAPI_SK_ENV = "CODO_OPENAPI_SK"
OPENAPI_ENABLED_ENV = "CODO_OPENAPI_ENABLED"
DEFAULT_ENDPOINT = "http://gw.opendevops.cn"
SIGNED_METHOD_WITHOUT_BODY = ("GET", "HEAD", "DELETE")


class OpenAPIConfigError(RuntimeError):
    """OpenAPI 已强制启用，但 AK/SK 未配置。"""


def _header_value(headers: Mapping[str, str], name: str) -> str:
    name = name.lower()
    for key, value in (headers or {}).items():
        if str(key).lower() == name:
            return str(value)
    return ""


def _without_header(headers: Mapping[str, str], name: str) -> dict:
    name = name.lower()
    return {k: v for k, v in (headers or {}).items() if str(k).lower() != name}


def _split_url(url: str, endpoint: str):
    if url.startswith("http://") or url.startswith("https://"):
        parsed = urlparse(url)
        query = {k: (v[0] if len(v) == 1 else v) for k, v in
                 parse_qs(parsed.query, keep_blank_values=True).items()}
        return "%s://%s" % (parsed.scheme, parsed.netloc), parsed.path or "/", query
    path = url if url.startswith("/") else "/" + url
    return (endpoint or "").rstrip("/"), path, {}


def _body_bytes(body: Any) -> bytes:
    if body is None:
        return b""
    if isinstance(body, bytes):
        return body
    if isinstance(body, bytearray):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _encode_body(data: Any, json_body: Any):
    if json_body is not None:
        return (json.dumps(json_body, ensure_ascii=False,
                           separators=(",", ":")).encode("utf-8"),
                "application/json")
    if data is None:
        return None, None
    if isinstance(data, (dict, list)):
        return (json.dumps(data, ensure_ascii=False,
                           separators=(",", ":")).encode("utf-8"),
                "application/json")
    if isinstance(data, str):
        return data.encode("utf-8"), None
    if isinstance(data, (bytes, bytearray)):
        return bytes(data), None
    return _body_bytes(data), None


class TornadoOpenAPIClient(OpenAPIClient):
    """在官方同步客户端之上补充 Tornado 异步与网关协议边角处理。"""

    def _prepare(self, method: Optional[str], url: str,
                 params: Optional[Mapping] = None, data: Any = None,
                 json_body: Any = None, headers: Optional[Mapping] = None):
        method = (method or "GET").upper()
        base, path, query = _split_url(url or "/", self.endpoint)
        if params:
            query.update(params)

        body, default_content_type = _encode_body(data, json_body)
        caller_content_type = _header_value(headers or {}, "content-type")
        content_type = caller_content_type or default_content_type
        if body is not None and method not in ("GET", "HEAD") and not content_type:
            content_type = "application/json"

        # 网关不读取 GET/HEAD/DELETE 的 body，签名时按空 body 处理
        sign_body = None if method in SIGNED_METHOD_WITHOUT_BODY else body
        auth_headers = build_auth_headers(
            self.access_key, self.secret_key, method, path,
            query=query or None,
            body=sign_body,
            content_type=content_type if sign_body else None,
        )

        send_headers = _without_header(headers or {}, "content-type")
        send_headers.update(auth_headers)
        if content_type and not _header_value(send_headers, "content-type"):
            send_headers["Content-Type"] = content_type
        send_headers["Sdk-Method"] = SDK_METHOD

        query_string = canonical_query(query or None)
        full_url = base + path + (("?" + query_string) if query_string else "")
        send_body = None if method in ("GET", "HEAD") else body
        return method, full_url, send_body, send_headers

    def request(self, method: Optional[str], url: str,
                params: Optional[Mapping] = None, data: Any = None,
                json_body: Any = None,
                headers: Optional[Mapping] = None) -> requests.Response:
        """与官方 OpenAPIClient.request 签名一致。"""
        method, url, body, headers = self._prepare(
            method, url, params=params, data=data,
            json_body=json_body, headers=headers)
        return requests.request(
            method, url, headers=headers, data=body,
            timeout=self.request_timeout, allow_redirects=False,
        )

    async def do_action_with_async(self, **kwargs) -> bytes:
        method, url, body, headers = self._prepare(
            kwargs.get("method"), kwargs.get("url") or "/",
            params=kwargs.get("params"),
            data=kwargs.get("body"),
            json_body=kwargs.get("json"),
            headers=kwargs.get("headers"),
        )
        response = await AsyncHTTPClient().fetch(
            url, method=method, headers=headers, body=body,
            request_timeout=self.request_timeout,
            raise_error=False, follow_redirects=False,
        )
        return response.body


def _config_or_env(key: str, env_key: str, default: str = "") -> str:
    value = configs.get(key)
    if value:
        return value
    return os.getenv(env_key, default)


def _acs_client(endpoint: Optional[str] = None, request_timeout: int = 10,
                request=None, headers: Optional[Mapping] = None) -> AcsClient:
    kwargs = {"request_timeout": request_timeout}
    if endpoint:
        kwargs["endpoint"] = endpoint
    if request is not None:
        kwargs["request"] = request
    if headers is not None:
        kwargs["headers"] = headers
    return AcsClient(**kwargs)


def get_codo_client(endpoint: Optional[str] = None, request_timeout: int = 10,
                    request=None, headers: Optional[Mapping] = None,
                    access_key: Optional[str] = None,
                    secret_key: Optional[str] = None,
                    enabled: Optional[str] = None):
    """返回 TornadoOpenAPIClient 或 AcsClient，调用方无需关心凭证形态。

    转发用户身份（传 ``request`` 或 ``headers``）时始终返回 AcsClient，
    避免把用户 JWT 换成一类机器身份。
    """
    if request is not None or headers is not None:
        return _acs_client(endpoint, request_timeout, request=request, headers=headers)

    mode = (enabled or _config_or_env(
        OPENAPI_ENABLED_KEY, OPENAPI_ENABLED_ENV, "auto") or "auto").strip().lower()
    ak = access_key if access_key is not None else _config_or_env(
        OPENAPI_AK_KEY, OPENAPI_AK_ENV)
    sk = secret_key if secret_key is not None else _config_or_env(
        OPENAPI_SK_KEY, OPENAPI_SK_ENV)

    if mode == "off":
        return _acs_client(endpoint, request_timeout)
    if ak and sk:
        return TornadoOpenAPIClient(
            ak, sk, endpoint=endpoint, request_timeout=request_timeout)
    if mode == "on":
        raise OpenAPIConfigError(
            "openapi_enabled=on but openapi_access_key/openapi_secret_key "
            "(CODO_OPENAPI_AK/CODO_OPENAPI_SK) is missing")
    return _acs_client(endpoint, request_timeout)
