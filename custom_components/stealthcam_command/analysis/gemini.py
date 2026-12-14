"""Two fixed HTTPS operations. Credentials never enter URLs or request records."""

import asyncio
import json

import aiohttp
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .observation import MODEL

MODEL_URL = f"https://generativelanguage.googleapis.com/v1beta/{MODEL}"
MAX_RESPONSE = 1_000_000


class GeminiError(Exception):
    """Safe diagnostic code only. Never propagate provider error bodies or headers."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


async def _request(hass, key, body=None):
    # A cookie-free, detached session shares HA's TLS connector, never camera state.
    generate = body is not None
    headers = {"x-goog-api-key": key, "Accept": "application/json"}
    if generate:
        headers["Content-Type"] = "application/json"
    session = async_create_clientsession(
        hass, auto_cleanup=False, cookie_jar=aiohttp.DummyCookieJar(), trust_env=False
    )
    try:
        async with session.request(
            "POST" if generate else "GET",
            MODEL_URL + (":generateContent" if generate else ""),
            headers=headers,
            data=body,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=150 if generate else 15, connect=10),
        ) as response:
            if response.status != 200:
                if response.status in (401, 403) or (not generate and response.status == 400):
                    raise GeminiError("invalid_key")
                if response.status == 404:
                    raise GeminiError("model_unavailable")
                if response.status == 429:
                    raise GeminiError("rate_limited")
                if response.status == 400:
                    raise GeminiError("request_rejected")
                raise GeminiError("provider_error")
            if response.content_type != "application/json":
                raise GeminiError("invalid_response")
            buffer = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                if len(buffer) + len(chunk) > MAX_RESPONSE:
                    raise GeminiError("invalid_response")
                buffer.extend(chunk)
            # Do not persist an unexpected echo, even in a 200 response.
            result = json.loads(buffer)
            encoded = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
            if not isinstance(result, dict) or "error" in result or key.encode() in encoded:
                raise GeminiError("invalid_response")
            return result
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        raise GeminiError("cannot_connect") from None
    except (TypeError, ValueError, RecursionError):
        raise GeminiError("invalid_response") from None
    finally:
        session.detach()


async def validate_key(hass, key):
    """Check the model catalog without calling generateContent or sending captures."""
    result = await _request(hass, key)
    methods = result.get("supportedGenerationMethods")
    if (
        result.get("name") != MODEL
        or not isinstance(methods, list)
        or "generateContent" not in methods
    ):
        raise GeminiError("model_unavailable")


async def generate(hass, key, body):
    """One POST per reservation. Disable redirects and never retry a generation."""
    if not body or not key:
        raise GeminiError("invalid_request")
    return await _request(hass, key, body)
