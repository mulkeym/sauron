"""Model HTTP calls with a cancellable whole-response deadline."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json as jsonlib
import os
import ssl

import aiohttp
import requests


def _tls_context(verify):
    if not verify:
        return False
    bundle = (verify if isinstance(verify, str) else
              os.environ.get('REQUESTS_CA_BUNDLE') or os.environ.get('CURL_CA_BUNDLE') or os.environ.get('SSL_CERT_FILE'))
    return ssl.create_default_context(cafile=bundle or None)


async def _read_stream(response, on_delta) -> bytes:
    """Pass on each piece as it arrives, then return the reply as if it had come whole."""
    text, finish_reason, usage, finished, buffer = [], None, None, False, b''
    async for received in response.content.iter_any():
        buffer += received
        *lines, buffer = buffer.split(b'\n')
        for line in lines:
            if not line.startswith(b'data:'):
                continue
            data = line[5:].strip()
            if data == b'[DONE]':
                finished = True
                continue
            try:
                event = jsonlib.loads(data)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get('error'):
                return jsonlib.dumps({'error': event['error']}).encode()
            usage = event.get('usage') or usage
            choice = (event.get('choices') or [{}])[0]
            finish_reason = choice.get('finish_reason') or finish_reason
            delta = choice.get('delta') or {}
            if isinstance(delta.get('content'), str):
                text.append(delta['content'])
            on_delta(delta)
    if not finished and not finish_reason:
        raise aiohttp.ClientPayloadError('The stream ended before the reply did')
    return jsonlib.dumps({'choices': [{'message': {'content': ''.join(text)}, 'finish_reason': finish_reason}],
                          'usage': usage}).encode()


async def _post(url, *, json, headers, timeout, verify, on_delta=None):
    # Unlike requests' read timeout, total cancels even when the provider keeps
    # sending whitespace/heartbeats without ever completing its JSON body.
    limits = aiohttp.ClientTimeout(total=timeout, ceil_threshold=float('inf'))
    try:
        async with aiohttp.ClientSession(timeout=limits, trust_env=True) as session:
            async with session.post(url, json=json, headers=headers, ssl=_tls_context(verify)) as response:
                streamed = on_delta and response.status == 200 and response.content_type == 'text/event-stream'
                body = await (_read_stream(response, on_delta) if streamed else response.read())
                result = requests.Response()
                result.status_code = response.status
                result.headers.update(response.headers)
                result._content = body
                result.encoding = response.charset or 'utf-8'
                result.url = str(response.url)
                result.reason = response.reason
                return result
    except asyncio.TimeoutError as exc:
        raise requests.Timeout('Whole-response model deadline exceeded') from exc
    except aiohttp.ClientPayloadError as exc:
        raise requests.exceptions.ChunkedEncodingError('Incomplete provider response') from exc
    except aiohttp.ClientError as exc:
        raise requests.ConnectionError('Model endpoint connection failed') from exc


def post_json(url, *, json, headers, timeout, verify, on_delta=None):
    """Keep the sync generation interface; cancellation closes the HTTP socket.

    ``on_delta`` receives each piece of a streamed reply, and can raise to end the
    request. The whole reply is returned either way.

    Most callers already run in worker threads. Legacy synchronous callers that
    have an active event loop need a separate loop for the bounded request.
    """
    args = dict(json=json, headers=headers, timeout=timeout, verify=verify, on_delta=on_delta)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_post(url, **args))
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='model-http') as executor:
        return executor.submit(lambda: asyncio.run(_post(url, **args))).result()
