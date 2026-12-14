"""Single-stream download engine with resume, retries and a concurrency limit."""
from __future__ import annotations
import asyncio
import aiohttp
import os
import time
import logging
from collections import deque
from datetime import datetime, timezone

from app.services import xtream

logger = logging.getLogger(__name__)

# Global state
_download_semaphore: asyncio.Semaphore | None = None
_active_downloads: dict[int, asyncio.Task] = {}
_cancel_flags: dict[int, bool] = {}
_pause_flags: dict[int, bool] = {}
_slot_active: set[int] = set()  # downloads currently holding a semaphore slot
# Each download captures the semaphore object it acquired so that a later
# apply_settings() call (which replaces _download_semaphore) cannot cause it
# to release to the wrong object and corrupt the new semaphore's count.
_slot_semaphore: dict[int, asyncio.Semaphore] = {}
_ws_manager: "WSManager | None" = None

_runtime = {
    "max_concurrent_downloads": 1,
    "download_chunks": 16,
    "speed_limit_bps": 0,
    "max_retries": 6,
}


class IncompleteDownloadError(RuntimeError):
    pass


def init_downloader(max_concurrent: int = 1):
    global _download_semaphore
    _runtime["max_concurrent_downloads"] = max_concurrent
    _download_semaphore = asyncio.Semaphore(max_concurrent)


def apply_settings(
    max_concurrent: int,
    download_chunks: int,
    speed_limit_bps: int,
    max_retries: int,
):
    global _download_semaphore
    old_max = _runtime["max_concurrent_downloads"]
    _runtime["max_concurrent_downloads"] = max_concurrent
    _runtime["download_chunks"] = download_chunks
    _runtime["speed_limit_bps"] = speed_limit_bps
    _runtime["max_retries"] = max_retries

    # Always replace the semaphore so the new limit takes effect immediately for
    # any tasks that haven't acquired a slot yet.  Tasks that already hold a slot
    # track their own semaphore reference in _slot_semaphore and will release to
    # the correct (old) object, so the new semaphore's count is never corrupted.
    _download_semaphore = asyncio.Semaphore(max_concurrent)
    if old_max != max_concurrent:
        logger.info(
            f"Semaphore replaced: max_concurrent {old_max} → {max_concurrent} "
            f"(active_slots={len(_slot_active)}, queued_waiters will use new semaphore)"
        )
    else:
        logger.info(f"Settings applied (semaphore unchanged): max_concurrent={max_concurrent}")


def get_download_settings() -> dict:
    return _runtime.copy()


def set_ws_manager(manager):
    global _ws_manager
    _ws_manager = manager


async def _broadcast(download_id: int, data: dict):
    if _ws_manager:
        await _ws_manager.broadcast({"download_id": download_id, **data})


# Progress goes to WebSocket clients every second but to the database only every
# few seconds: writing a row per 64 KB chunk (~14 commits/s per download) is what
# pushed the shared Postgres over its memory limit and took every download down.
BROADCAST_INTERVAL_S = 1.0
PERSIST_INTERVAL_S = 5.0
SPEED_WINDOW_S = 5.0
MIN_SPEED_WINDOW_S = 0.5
READ_CHUNK = 65536
RETRY_BACKOFF_STEP_S = 2.0
# 463 is what this provider answers when the account's single connection is still
# held (e.g. by a dropped attempt the server hasn't noticed yet); it clears on its own.
_RETRYABLE_STATUSES = {429, 463}
_STREAM_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=30, sock_read=120)


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, (IncompleteDownloadError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, aiohttp.ClientResponseError):
        return exc.status >= 500 or exc.status in _RETRYABLE_STATUSES
    return isinstance(exc, aiohttp.ClientError)


def _file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except FileNotFoundError:
        return 0


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _range_start(resp: aiohttp.ClientResponse) -> int | None:
    """First byte of a 206 body, from `Content-Range: bytes <start>-<end>/<total>`."""
    start = resp.headers.get("Content-Range", "").partition(" ")[2].partition("-")[0]
    return int(start) if start.isdigit() else None


def _expected_total(resp: aiohttp.ClientResponse) -> int:
    """Full file size from the response, or 0 when the server doesn't say."""
    if resp.status == 206:
        total = resp.headers.get("Content-Range", "").rpartition("/")[2]
        return int(total) if total.isdigit() else 0
    length = resp.headers.get("Content-Length", "")
    return int(length) if length.isdigit() else 0


class _Meter:
    """Current speed over a short window, plus the pacing for the speed limit.

    Both start from the bytes already on disk, so resuming a half-finished file
    doesn't show those bytes as if they arrived in the first second.
    """

    def __init__(self, current_bytes: int):
        self.restart(current_bytes)

    def restart(self, current_bytes: int) -> None:
        now = time.monotonic()
        self._window: deque[tuple[float, int]] = deque([(now, current_bytes)])
        self._pace_start = now
        self._pace_bytes = current_bytes
        self._last_speed = 0

    def speed(self, current_bytes: int) -> int:
        now = time.monotonic()
        self._window.append((now, current_bytes))
        while len(self._window) > 2 and now - self._window[0][0] > SPEED_WINDOW_S:
            self._window.popleft()
        start_t, start_bytes = self._window[0]
        elapsed = now - start_t
        # Right after a restart (resume from pause) the window is milliseconds
        # wide and one chunk would read as a huge speed.
        if elapsed >= MIN_SPEED_WINDOW_S:
            self._last_speed = int((current_bytes - start_bytes) / elapsed)
        return self._last_speed

    def throttle_delay(self, current_bytes: int, limit_bps: int) -> float:
        if limit_bps <= 0:
            return 0.0
        due = (current_bytes - self._pace_bytes) / limit_bps
        return max(0.0, due - (time.monotonic() - self._pace_start))


async def _save_progress(db_updater, download_id: int, **fields) -> None:
    """A missed progress write is harmless; it must never kill the download."""
    if not db_updater:
        return
    try:
        await db_updater(download_id, **fields)
    except Exception as e:
        logger.warning(f"[Download #{download_id}] Progress not saved ({e}); continuing")


async def download_file(
    download_id: int,
    url: str,
    output_path: str,
    db_updater=None,
) -> bool:
    """Download url to output_path, resuming from the .parts file when the server allows. Returns True on success."""
    global _download_semaphore
    if _download_semaphore is None:
        logger.warning(
            f"[Download #{download_id}] Semaphore was None — initializing fallback "
            f"(max_concurrent={_runtime['max_concurrent_downloads']}). "
            "This means init_downloader() was not called before the first download."
        )
        _download_semaphore = asyncio.Semaphore(_runtime["max_concurrent_downloads"])

    logger.info(
        f"[Download #{download_id}] download_file called — "
        f"semaphore_value={_download_semaphore._value}, "
        f"active_slots={len(_slot_active)}/{_runtime['max_concurrent_downloads']}, "
        f"output={output_path}"
    )

    _cancel_flags[download_id] = False
    _pause_flags[download_id] = False

    tmp_dir = f"{output_path}.parts"
    await asyncio.to_thread(os.makedirs, tmp_dir, exist_ok=True)

    # Capture the semaphore reference NOW (before any await).  apply_settings()
    # may replace _download_semaphore later; this task must release the same
    # object it acquires so the replacement semaphore's count stays correct.
    sem = _download_semaphore
    slot_wait_start = time.time()
    if sem._value == 0:
        logger.info(
            f"[Download #{download_id}] Waiting for a free slot "
            f"(active_slots={len(_slot_active)}/{_runtime['max_concurrent_downloads']})"
        )
    await sem.acquire()
    _slot_active.add(download_id)
    _slot_semaphore[download_id] = sem
    logger.info(
        f"[Download #{download_id}] Slot acquired after {time.time() - slot_wait_start:.1f}s wait "
        f"(active_slots={len(_slot_active)}/{_runtime['max_concurrent_downloads']})"
    )

    try:
        connector = aiohttp.TCPConnector(ssl=False, limit=2)
        # ponytail: same 466 anti-bot block as xtream.py — media URLs need a real UA too
        async with aiohttp.ClientSession(
            connector=connector, headers={"User-Agent": xtream.USER_AGENT}
        ) as session:
            attempts = max(0, int(_runtime.get("max_retries", 0))) + 1
            for attempt in range(1, attempts + 1):
                try:
                    return await _stream_download(
                        session, download_id, url, output_path, tmp_dir, db_updater
                    )
                except Exception as e:
                    if attempt >= attempts or not _is_retryable(e):
                        raise
                    backoff = min(RETRY_BACKOFF_STEP_S * attempt, 10.0)
                    logger.warning(
                        f"[Download #{download_id}] Attempt {attempt} failed "
                        f"({type(e).__name__}: {e}); retrying in {backoff}s "
                        f"({attempt}/{attempts - 1})"
                    )
                    await asyncio.sleep(backoff)
            raise IncompleteDownloadError("Download failed after retries")

    finally:
        # Release the semaphore slot if we still hold it (not already released by pause).
        # Use _slot_semaphore so we release the exact object we acquired.
        if download_id in _slot_active:
            _slot_active.discard(download_id)
            held = _slot_semaphore.pop(download_id, _download_semaphore)
            held.release()


async def _stream_download(
    session: aiohttp.ClientSession,
    download_id: int,
    url: str,
    output_path: str,
    tmp_dir: str,
    db_updater,
) -> bool:
    """One attempt: stream into tmp_dir/stream, resuming from its size via Range when possible.

    The size and resumability come from the GET itself: this provider answers HEAD
    with 463 and allows one connection, so a separate probe tells us nothing.
    """
    tmp_file = os.path.join(tmp_dir, "stream")
    offset = await asyncio.to_thread(_file_size, tmp_file)
    headers = {"Range": f"bytes={offset}-"} if offset else {}

    async with session.get(url, headers=headers, timeout=_STREAM_TIMEOUT) as resp:
        if resp.status == 416:
            await asyncio.to_thread(_remove, tmp_file)
            raise IncompleteDownloadError(
                f"server rejected resume at byte {offset}; starting over"
            )
        resp.raise_for_status()
        if offset and resp.status != 206:
            # Appending a full body to the partial file would corrupt it.
            logger.info(f"[Download #{download_id}] Server ignored Range; restarting from zero")
            offset = 0
        if offset and _range_start(resp) != offset:
            await asyncio.to_thread(_remove, tmp_file)
            raise IncompleteDownloadError(
                f"server answered with a range not starting at byte {offset}; starting over"
            )
        total = _expected_total(resp)
        logger.info(
            f"[Download #{download_id}] Streaming from byte {offset} "
            f"(HTTP {resp.status}, total {total / 1024 / 1024:.1f} MB)"
        )

        if db_updater:
            await db_updater(download_id, status="downloading", total_bytes=total, downloaded_bytes=offset)
        await _broadcast(download_id, {"status": "downloading", "total_bytes": total, "downloaded_bytes": offset})

        downloaded = offset
        meter = _Meter(offset)
        last_broadcast = last_persist = time.monotonic()
        with open(tmp_file, "ab" if offset else "wb") as f:
            try:
                async for chunk in resp.content.iter_chunked(READ_CHUNK):
                    if _cancel_flags.get(download_id):
                        return False
                    if _pause_flags.get(download_id):
                        while _pause_flags.get(download_id):
                            await asyncio.sleep(0.5)
                        meter.restart(downloaded)
                    await asyncio.to_thread(f.write, chunk)
                    downloaded += len(chunk)

                    now = time.monotonic()
                    if now - last_broadcast >= BROADCAST_INTERVAL_S:
                        last_broadcast = now
                        progress = {
                            "progress_pct": round(downloaded / total * 100, 2) if total else 0,
                            "speed_bps": meter.speed(downloaded),
                            "downloaded_bytes": downloaded,
                            "total_bytes": total,
                        }
                        await _broadcast(download_id, {
                            "progress": progress["progress_pct"],
                            "speed_bps": progress["speed_bps"],
                            "downloaded_bytes": downloaded,
                            "total_bytes": total,
                        })
                        if now - last_persist >= PERSIST_INTERVAL_S:
                            last_persist = now
                            await _save_progress(db_updater, download_id, **progress)

                    delay = meter.throttle_delay(downloaded, _runtime["speed_limit_bps"])
                    if delay > 0:
                        await asyncio.sleep(delay)
            except aiohttp.ClientPayloadError as e:
                raise IncompleteDownloadError(
                    f"server closed the stream at {downloaded} of {total or 'unknown'} bytes"
                ) from e

    await _save_progress(db_updater, download_id, downloaded_bytes=downloaded, speed_bps=0)
    if total and downloaded != total:
        if downloaded > total:
            await asyncio.to_thread(_remove, tmp_file)
        raise IncompleteDownloadError(f"expected {total} bytes, got {downloaded}")

    await asyncio.to_thread(os.replace, tmp_file, output_path)
    try:
        await asyncio.to_thread(os.rmdir, tmp_dir)
    except OSError:
        pass

    if db_updater:
        try:
            await db_updater(
                download_id,
                status="completed",
                progress_pct=100.0,
                total_bytes=downloaded,
                downloaded_bytes=downloaded,
                speed_bps=0,
                completed_at=datetime.now(timezone.utc),
            )
        except Exception as e:
            # The file is complete; failing the download now would be a lie.
            # The orphan reaper marks it completed once the database is back.
            logger.error(f"[Download #{download_id}] File done but status not saved ({e})")
    await _broadcast(download_id, {"status": "completed", "progress": 100.0, "speed_bps": 0})
    logger.info(f"[Download #{download_id}] Completed: {downloaded} bytes")
    return True


def pause_download(download_id: int):
    _pause_flags[download_id] = True
    # Release the semaphore slot while paused so another queued download can start.
    # Release to the same semaphore object that was acquired (not the current global).
    if download_id in _slot_active:
        _slot_active.discard(download_id)
        held = _slot_semaphore.pop(download_id, _download_semaphore)
        held.release()
        logger.info(f"[Download #{download_id}] Slot released (paused)")


async def _do_resume(download_id: int):
    """Re-acquire a semaphore slot, then clear the pause flag to wake the download."""
    if _cancel_flags.get(download_id):
        return
    # Use the current semaphore (user may have changed settings since the download
    # was paused — use whatever limit is now active).
    sem = _download_semaphore
    logger.info(f"[Download #{download_id}] Waiting to re-acquire slot after resume...")
    await sem.acquire()
    if _cancel_flags.get(download_id):
        # Cancelled while waiting — give the slot back immediately
        sem.release()
        return
    _slot_active.add(download_id)
    _slot_semaphore[download_id] = sem
    logger.info(f"[Download #{download_id}] Slot re-acquired, clearing pause flag")
    _pause_flags[download_id] = False


def resume_download(download_id: int):
    asyncio.create_task(_do_resume(download_id))


def cancel_download(download_id: int):
    _cancel_flags[download_id] = True
    _pause_flags[download_id] = False
    task = _active_downloads.get(download_id)
    if task:
        task.cancel()


def register_task(download_id: int, task: asyncio.Task):
    _active_downloads[download_id] = task


def unregister_task(download_id: int):
    _active_downloads.pop(download_id, None)
    _cancel_flags.pop(download_id, None)
    _pause_flags.pop(download_id, None)
    _slot_active.discard(download_id)
    _slot_semaphore.pop(download_id, None)


def active_download_ids() -> set[int]:
    return set(_active_downloads)
