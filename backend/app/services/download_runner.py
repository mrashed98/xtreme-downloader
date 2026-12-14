import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from app.database import AsyncSessionLocal
from app.models.download import Download, DownloadStatus
from app.services import downloader as dl_service

logger = logging.getLogger(__name__)

# A status change (downloading/completed/failed) must outlive a short database
# outage such as a Postgres crash-recovery (~5s), or the row is left claiming a
# state no task is in. Progress writes are best-effort and not retried.
STATUS_WRITE_ATTEMPTS = 5
# A row is only an orphan once it has had time to get its task: rows are committed
# as `queued` a moment before the task is scheduled.
ORPHAN_GRACE = timedelta(minutes=2)


async def update_download(download_id: int, **fields) -> None:
    attempts = STATUS_WRITE_ATTEMPTS if "status" in fields else 1
    for attempt in range(1, attempts + 1):
        try:
            async with AsyncSessionLocal() as session:
                await session.execute(
                    update(Download).where(Download.id == download_id).values(**fields)
                )
                await session.commit()
            return
        except Exception as e:
            if attempt == attempts:
                raise
            backoff = min(2**attempt, 15)
            logger.warning(
                f"[DL #{download_id}] DB write failed ({e}); retrying in {backoff}s "
                f"({attempt}/{attempts - 1})"
            )
            await asyncio.sleep(backoff)


def log_task_result(task: asyncio.Task, download_id: int, label: str) -> None:
    """Done callback: surface any exception that slipped past the try/except."""
    if task.cancelled():
        logger.warning(f"[{label} #{download_id}] Task was cancelled unexpectedly")
    elif task.exception() is not None:
        logger.error(
            f"[{label} #{download_id}] Task raised unhandled exception",
            exc_info=task.exception(),
        )


async def run_download(download_id: int, url: str, file_path: str, label: str = "DL") -> None:
    logger.info(f"[{label} #{download_id}] Background task started → {file_path}")
    logger.info(f"[{label} #{download_id}] URL: {url}")
    try:
        await dl_service.download_file(download_id, url, file_path, db_updater=update_download)
        logger.info(f"[{label} #{download_id}] Download finished")
    except Exception as e:
        logger.error(f"[{label} #{download_id}] Download failed: {e}", exc_info=True)
        await update_download(
            download_id, status=DownloadStatus.failed, error_message=str(e), speed_bps=0
        )
    finally:
        dl_service.unregister_task(download_id)
        logger.info(f"[{label} #{download_id}] Background task finished")


def schedule_download(download_id: int, url: str, file_path: str, label: str = "DL") -> asyncio.Task:
    """Create the asyncio task, register it with the service, and attach the done callback."""
    task = asyncio.create_task(run_download(download_id, url, file_path, label))
    task.add_done_callback(lambda t: log_task_result(t, download_id, label))
    dl_service.register_task(download_id, task)
    return task


def _finished_on_disk(file_path: str | None) -> bool:
    # The .parts dir is removed only after the file is moved into place.
    return bool(file_path) and os.path.exists(file_path) and not os.path.exists(f"{file_path}.parts")


async def reap_orphaned_downloads() -> list[int]:
    """Settle rows that say queued/downloading but have no task behind them.

    That happens when a task dies without managing to record it (e.g. the
    database was down when it tried). A row whose file is already complete on
    disk becomes completed; the rest become failed, which the UI can retry.
    Assumes a single backend process, like the startup reset in main.py.
    """
    cutoff = datetime.now(timezone.utc) - ORPHAN_GRACE
    query = select(Download.id, Download.file_path).where(
        Download.status.in_([DownloadStatus.queued, DownloadStatus.downloading]),
        Download.updated_at < cutoff,
    )
    live = dl_service.active_download_ids()
    if live:
        query = query.where(Download.id.not_in(live))
    async with AsyncSessionLocal() as session:
        orphans = (await session.execute(query)).all()
        if not orphans:
            return []
        finished = await asyncio.to_thread(
            lambda: {row.id for row in orphans if _finished_on_disk(row.file_path)}
        )
        failed = [row.id for row in orphans if row.id not in finished]
        if finished:
            await session.execute(
                update(Download).where(Download.id.in_(finished)).values(
                    status=DownloadStatus.completed,
                    progress_pct=100.0,
                    speed_bps=0,
                    completed_at=datetime.now(timezone.utc),
                )
            )
        if failed:
            await session.execute(
                update(Download).where(Download.id.in_(failed)).values(
                    status=DownloadStatus.failed,
                    speed_bps=0,
                    error_message="Download stopped unexpectedly (no running task) — retry it",
                )
            )
        await session.commit()
    logger.warning(
        f"Settled orphaned downloads: completed={sorted(finished)} failed={sorted(failed)}"
    )
    return sorted(finished) + sorted(failed)
