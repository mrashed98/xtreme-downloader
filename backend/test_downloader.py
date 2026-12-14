"""Self-check for the download engine against a local fake provider.

No framework on purpose -- this repo has no test deps. Run it directly:
    cd backend && python test_downloader.py
"""

import asyncio
import os
import tempfile

from aiohttp import web

from app.services import downloader as dl

BODY = os.urandom(2 * 1024 * 1024 + 123)


class FakeProvider:
    """Serves BODY; `mode` picks how badly it behaves."""

    def __init__(self, mode: str):
        self.mode = mode
        self.requests: list[str | None] = []

    async def handle(self, request: web.Request) -> web.StreamResponse:
        rng = request.headers.get("Range")
        self.requests.append(rng)
        first = len(self.requests) == 1

        if self.mode == "busy_first" and first:
            return web.Response(status=463)

        start = int(rng.split("=")[1].rstrip("-")) if rng else 0
        if self.mode == "ignore_range":
            start = 0
        honored = rng is not None and self.mode != "ignore_range"

        if self.mode == "chunked":
            resp = web.StreamResponse()
            resp.enable_chunked_encoding()
            await resp.prepare(request)
            await resp.write(BODY)
            await resp.write_eof()
            return resp

        resp = web.StreamResponse(status=206 if honored else 200)
        resp.content_length = len(BODY) - start
        if honored:
            resp.headers["Content-Range"] = f"bytes {start}-{len(BODY) - 1}/{len(BODY)}"
        await resp.prepare(request)
        if self.mode == "drop_first" and first:
            await resp.write(BODY[start:start + 700_000])
            request.transport.close()
            return resp
        await resp.write(BODY[start:])
        await resp.write_eof()
        return resp


async def _run(mode: str, partial: bytes = b"") -> tuple[bool, bytes, list, FakeProvider]:
    provider = FakeProvider(mode)
    app = web.Application()
    app.router.add_get("/movie.mkv", provider.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    writes: list[dict] = []

    async def updater(_id, **fields):
        writes.append(fields)

    dl.init_downloader(1)
    dl._runtime["max_retries"] = 3
    dl.RETRY_BACKOFF_STEP_S = 0.01
    try:
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "movie.mkv")
            if partial:
                os.makedirs(f"{out}.parts")
                with open(os.path.join(f"{out}.parts", "stream"), "wb") as f:
                    f.write(partial)
            ok = await dl.download_file(1, f"http://127.0.0.1:{port}/movie.mkv", out, db_updater=updater)
            data = open(out, "rb").read() if os.path.exists(out) else b""
            assert not os.path.exists(f"{out}.parts"), "parts dir left behind"
    finally:
        await runner.cleanup()
    return ok, data, writes, provider


def check(mode: str, partial: bytes = b""):
    ok, data, writes, provider = asyncio.run(_run(mode, partial))
    assert ok, mode
    assert data == BODY, f"{mode}: file differs ({len(data)} vs {len(BODY)} bytes)"
    assert writes[-1]["status"] == "completed", writes[-1]
    return writes, provider


def test_plain_download():
    writes, _ = check("ranges")
    # ~33 chunks of 64 KB; the database must not see one write per chunk.
    assert len(writes) <= 4, f"{len(writes)} DB writes"


def test_resumes_from_partial_file():
    _, provider = check("ranges", partial=BODY[:500_000])
    assert provider.requests == ["bytes=500000-"], provider.requests


def test_server_ignoring_range_does_not_duplicate_bytes():
    # A 200 to a Range request is the whole file; appending it corrupted downloads.
    _, provider = check("ignore_range", partial=BODY[:500_000])
    assert len(provider.requests) == 1, f"needed a retry: {provider.requests}"


def test_dropped_connection_resumes_where_it_stopped():
    _, provider = check("drop_first")
    assert provider.requests[0] is None, provider.requests
    assert provider.requests[1].startswith("bytes="), provider.requests


def test_provider_busy_is_retried():
    _, provider = check("busy_first")
    assert len(provider.requests) == 2, provider.requests


def test_unknown_length_completes():
    check("chunked")


def test_speed_ignores_bytes_already_on_disk():
    # Resuming at 900 MB used to report 900 MB / elapsed as the speed.
    import time
    meter = dl._Meter(current_bytes=900_000_000)
    time.sleep(0.05)
    assert meter.speed(900_065_536) < 10_000_000


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"  ok  {name}")
    print("all checks passed")
