import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import update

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


async def reap_orphaned_downloads() -> list[int]:
    """Fail rows that say queued/downloading but have no task behind them.

    That happens when a task dies without managing to record it (e.g. the
    database was down when it tried). Failed rows can be retried from the UI.
    """
    cutoff = datetime.now(timezone.utc) - ORPHAN_GRACE
    stmt = update(Download).where(
        Download.status.in_([DownloadStatus.queued, DownloadStatus.downloading]),
        Download.updated_at < cutoff,
    )
    live = dl_service.active_download_ids()
    if live:
        stmt = stmt.where(Download.id.not_in(live))
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            stmt.values(
                status=DownloadStatus.failed,
                speed_bps=0,
                error_message="Download stopped unexpectedly (no running task) — retry it",
            ).returning(Download.id)
        )
        ids = [row[0] for row in result.fetchall()]
        await session.commit()
    if ids:
        logger.warning(f"Marked {len(ids)} orphaned download(s) as failed: {ids}")
    return ids
