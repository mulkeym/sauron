"""What a chat sends is compressed, and its files are fetched once. Some people have a slow connection."""
import gzip
import json
import re
import zlib

import pytest

from src.widgets.packed import packed

pytestmark = pytest.mark.asyncio


async def sent(headers, *bodies, accept=b"gzip, deflate, br", method="GET", status=200):
    """What a browser gets from an app that sends these bodies."""
    came = []

    async def app(scope, receive, send):
        assert "http.response.pathsend" not in scope["extensions"]  # Then files would pass by uncompressed.
        await send({"type": "http.response.start", "status": status, "headers": headers})
        for i, body in enumerate(bodies, 1):
            await send({"type": "http.response.body", "body": body, "more_body": i < len(bodies)})

    async def send(message):
        came.append(message)
    await packed(app, {"type": "http", "method": method, "headers": [(b"accept-encoding", accept)] if accept else [], "extensions": {"http.response.pathsend": {}}}, None, send)
    sent.headers = came[0]["headers"]
    return dict(came[0]["headers"]), [m["body"] for m in came[1:]], [m["more_body"] for m in came[1:]]


TEXT = b"Port 1 is the uplink. " * 200


async def test_text_is_compressed():
    headers, bodies, _ = await sent([(b"content-type", b"text/css; charset=utf-8"), (b"content-length", b"4400"), (b"etag", b'"abc"'), (b"accept-ranges", b"bytes"), (b"vary", b"Origin")], TEXT)
    assert headers == {b"content-type": b"text/css; charset=utf-8", b"content-encoding": b"gzip", b"etag": b'W/"abc"', b"vary": b"Origin, Accept-Encoding"}
    assert gzip.decompress(b"".join(bodies)) == TEXT and len(bodies[0]) < 200


async def test_every_cookie_is_still_there():
    await sent([(b"set-cookie", b"a=1"), (b"content-type", b"text/html"), (b"set-cookie", b"b=2")], TEXT)
    assert [value for name, value in sent.headers if name == b"set-cookie"] == [b"a=1", b"b=2"]


async def test_each_step_of_an_answer_arrives_at_once():
    events = [b"data: {\"step\": %d}\n\n" % i for i in range(5)] + [b""]
    headers, bodies, more = await sent([(b"content-type", b"text/event-stream; charset=utf-8")], *events)
    assert headers[b"content-encoding"] == b"gzip" and more == [True] * 5 + [False]
    reader = zlib.decompressobj(wbits=31)
    assert [reader.decompress(body) for body in bodies] == events and reader.eof


@pytest.mark.parametrize("headers,options", [
    ([(b"content-type", b"text/css"), (b"content-length", b"4400")], {"accept": b""}),
    ([(b"content-type", b"text/css"), (b"content-length", b"4400")], {"accept": b"br, gzip;q=0"}),
    ([(b"content-type", b"text/css"), (b"content-length", b"4400")], {"method": "HEAD"}),
    ([(b"content-type", b"text/css"), (b"content-length", b"4400")], {"status": 206}),
    ([(b"content-type", b"image/webp"), (b"content-length", b"4400")], {}),
    ([(b"content-type", b"text/css"), (b"content-length", b"4400"), (b"content-encoding", b"br")], {}),
    ([(b"content-type", b"application/json"), (b"content-length", b"60")], {}),
])
async def test_what_stays_as_it_is(headers, options):
    came, bodies, _ = await sent(headers, TEXT, **options)
    assert bodies == [TEXT] and came.get(b"content-length") == dict(headers)[b"content-length"] and came.get(b"content-encoding") == dict(headers).get(b"content-encoding")


async def test_the_whole_chat_is_small(desk):
    await desk.widget()
    page = await desk.client.get("field-help")
    files = re.findall(r'(?:src|href)="/sauron/widgets/(static/[^"]+)"', page.text)
    assert len(files) >= 8 and page.headers["content-encoding"] == "gzip"
    total = 0
    for file in dict.fromkeys(f for f in files if "eye.png" not in f):
        async with desk.client.stream("GET", file) as said:
            assert said.status_code == 200 and said.headers["content-encoding"] == "gzip", file
            total += sum([len(part) async for part in said.aiter_raw()])
    assert total < 45_000


async def test_browsers_keep_a_file_until_it_changes(desk, monkeypatch):
    from src.widgets import pages
    await desk.widget()
    files = re.findall(r'"/sauron/widgets/(static/[^"]+)"', (await desk.client.get("field-help")).text)
    for file in files:
        assert re.fullmatch(r"static/[\w.]+\?v=[0-9a-f]{12}", file)
        assert (await desk.client.get(file)).headers["cache-control"] == "public, max-age=31536000, immutable"
    for other in ("static/page.js", "static/page.js?v=000000000000"):  # from a page of another version
        assert (await desk.client.get(other)).headers["cache-control"] == "no-cache"


async def test_an_answer_is_compressed_and_complete(desk):
    from src.generation.rag_chain import RAGResponse
    from tests.test_widgets.test_answers import cite
    await desk.widget()
    desk.query.result = RAGResponse(answer="Up [E7].", citations=[cite("E7", snippet="Port 1: WAN, port 5: LAN. " * 4_000)], query_type="retrieval")
    async with desk.client.stream("POST", "field-help/ask", data={"question": "Which port?"}, headers=await desk.session()) as said:
        raw = b"".join([part async for part in said.aiter_raw()])
    assert said.headers["content-encoding"] == "gzip" and len(raw) < 5_000
    last = json.loads(gzip.decompress(raw).decode().strip().split("\n\n")[-1][6:])
    assert last["type"] == "answer" and len(last["sources"][0]["text"]) == 104_000
