"""登记端点的 HTTP 传输、认证、响应上限与网络错误映射。"""
import json
import os
import time
from urllib.parse import urlsplit

import httpx

from providers.errors import ProviderError


def validate_endpoint(base):
    """离线检查和运行时共用的端点校验，不发起请求或读取凭据。"""
    if not isinstance(base, str):
        raise ProviderError('ENDPOINT_INVALID')
    try:
        parsed = urlsplit(base)
        parsed.port
    except (ValueError, TypeError):
        raise ProviderError('ENDPOINT_INVALID') from None
    if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in {'', '/'}):
        raise ProviderError('ENDPOINT_INVALID')
    if parsed.scheme == 'http' and parsed.hostname not in {'localhost', '127.0.0.1', '::1'}:
        raise ProviderError('ENDPOINT_TLS_REQUIRED')


def _http_client(transport):
    return httpx.Client(timeout=5, follow_redirects=False, trust_env=False, transport=transport)


def _read_json(response, started, *, max_bytes=1_000_000):
    chunks, size = [], 0
    for chunk in response.iter_bytes():
        if time.monotonic() - started > 10:
            raise ProviderError('TIMEOUT', True)
        size += len(chunk)
        if size > max_bytes:
            raise ProviderError('PROVIDER_RESPONSE_TOO_LARGE')
        chunks.append(chunk)
    return json.loads(b''.join(chunks)) if size else {}


def request_json(base, method, path, *, params=None, authorization_env=None, transport=None, json_body=None,
                 bearer_env=None, error_codes=None):
    validate_endpoint(base)
    headers = {}
    if authorization_env:
        token = os.getenv(authorization_env)
        if not token:
            raise ProviderError('PROVIDER_AUTH_MISSING')
        headers['Authorization'] = token
    if bearer_env:
        token = os.getenv(bearer_env)
        if not token:
            raise ProviderError('PROVIDER_AUTH_MISSING')
        headers['Authorization'] = 'Bearer ' + token
    try:
        started = time.monotonic()
        with _http_client(transport) as client:
            with client.stream(method, base.rstrip('/') + path, params=params, headers=headers, json=json_body) as response:
                if error_codes and response.status_code in error_codes:
                    raise ProviderError(error_codes[response.status_code])
                if response.status_code == 429:
                    raise ProviderError('RATE_LIMIT', True)
                if not 200 <= response.status_code < 300:
                    raise ProviderError('PROVIDER_HTTP_ERROR')
                return _read_json(response, started)
    except httpx.TimeoutException:
        raise ProviderError('TIMEOUT', True) from None
    except httpx.HTTPError:
        raise ProviderError('NETWORK_ERROR', True) from None
    except (ValueError, TypeError):
        raise ProviderError('PROVIDER_FORMAT_INVALID') from None


def read_probe(base, path, transport):
    """就绪探针需要读取非 2xx 响应体，由观测适配器解释状态。"""
    validate_endpoint(base)
    http_status, body, error = None, {}, None
    try:
        started = time.monotonic()
        with _http_client(transport) as client:
            with client.stream('GET', base.rstrip('/') + path) as response:
                http_status = response.status_code
                body = _read_json(response, started, max_bytes=16_384)
    except httpx.TimeoutException:
        error = 'TIMEOUT'
    except httpx.HTTPError:
        error = 'NETWORK_ERROR'
    except ProviderError as exc:
        error = exc.code
    except (ValueError, TypeError, RecursionError):
        error = 'PROVIDER_FORMAT_INVALID'

    if not isinstance(body, dict):
        body = {}
        error = 'PROVIDER_FORMAT_INVALID'
    return http_status, body, error
