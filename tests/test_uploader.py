"""Tests for upload deduplication and retry."""

import asyncio
import logging
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiosqlite
import pytest
from dateutil.relativedelta import relativedelta
from uiprotect.data.nvr import Event
from uiprotect.data.types import EventType

from unifi_protect_backup import unifi_protect_backup_core as core
from unifi_protect_backup.utils import VideoQueue


class ObservedVideoQueue(VideoQueue):
    """Report when a worker takes a video or waits for work."""

    def __init__(self):
        """Init."""
        super().__init__(1024)
        self.idle = asyncio.Queue()
        self.taken = asyncio.Queue()

    async def get(self):
        """Signal queue activity."""
        if self.empty():
            self.idle.put_nowait(None)
        item = await super().get()
        self.taken.put_nowait(item[1])
        return item


async def receive(queue):
    """Wait for a queue signal."""
    return await asyncio.wait_for(queue.get(), timeout=5)


@pytest.fixture
def event():
    """Build a completed motion event."""
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return Event.model_construct(
        id="test-event",
        type=EventType.MOTION,
        camera_id="test-camera",
        start=start,
        end=start + timedelta(seconds=10),
        smart_detect_types=[],
    )


@pytest.fixture
def destination(event):
    """Format the expected rclone destination for this platform."""
    return str(Path(f"remote:/backup:clips/{event.id}.mp4"))


@pytest.fixture
async def pool(monkeypatch, tmp_path):
    """Run the real uploader pool with local SQLite and stubbed network I/O."""
    queue = ObservedVideoQueue()
    protect = Mock(
        update=AsyncMock(),
        close_session=AsyncMock(),
        bootstrap=SimpleNamespace(cameras={}, nvr=SimpleNamespace(timezone=timezone.utc)),
    )
    rclone = AsyncMock(return_value=(0, "", ""))
    checker = Mock(return_value=Mock(start=AsyncMock()))
    monkeypatch.setattr("unifi_protect_backup.uploader.get_camera_name", AsyncMock(return_value="Camera"))
    monkeypatch.setattr("unifi_protect_backup.uploader.run_command", rclone)
    monkeypatch.setattr(core, "VideoQueue", Mock(return_value=queue))
    monkeypatch.setattr(core, "ProtectApiClient", Mock(return_value=protect))
    monkeypatch.setattr(core, "MissingEventChecker", checker)
    monkeypatch.setattr(core, "setup_logging", Mock())
    monkeypatch.setattr(core.UnifiProtectBackup, "_check_rclone", AsyncMock())
    for service in (core.VideoDownloader, core.EventListener, core.Purge):
        monkeypatch.setattr(service, "start", AsyncMock())
    path = tmp_path / "events.sqlite"
    app = core.UnifiProtectBackup(
        address="localhost",
        username="",
        password="",
        verify_ssl=True,
        rclone_destination="remote:/backup:clips",
        retention=relativedelta(days=7),
        missing_range=relativedelta(days=7),
        rclone_args="",
        rclone_purge_args="",
        detection_types=["motion"],
        ignore_cameras=[],
        cameras=[],
        file_structure_format="{event.id}.mp4",
        verbose=0,
        download_buffer_size=1024,
        purge_interval=relativedelta(days=1),
        apprise_notifiers=[],
        skip_missing=False,
        max_event_length=60,
        sqlite_path=str(path),
        parallel_uploads=3,
    )
    task = asyncio.create_task(app.start())
    try:
        for _ in range(3):
            await receive(queue.idle)
        yield SimpleNamespace(queue=queue, db=app._db, path=path, rclone=rclone, workers=checker.call_args.args[4])
    finally:
        task.cancel()
        try:
            with suppress(asyncio.CancelledError):
                await task
        finally:
            if app._db is not None:
                await app._db.close()


async def record_event(db, event, remote=None):
    """Write an event row and optionally its backup."""
    await db.execute(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?)",
        (event.id, event.type.value, event.camera_id, event.start.timestamp(), event.end.timestamp()),
    )
    if remote:
        await db.execute("INSERT INTO backups VALUES (?, ?, ?)", (event.id, remote, "/original.mp4"))
    await db.commit()


async def process_video(pool, event):
    """Process a video and wait until the uploader is idle again."""
    pool.queue.put_nowait((event, b"clip"))
    await receive(pool.queue.idle)
    assert all(worker.current_event is None for worker in pool.workers)


@pytest.mark.parametrize("remote", ["remote", "old-remote"])
async def test_existing_backup_skips_upload(pool, event, remote):
    """Protect a tracked backup even if the remote was renamed."""
    await record_event(pool.db, event, remote)
    await process_video(pool, event)
    pool.rclone.assert_not_awaited()


async def test_recorded_event_without_backup_is_uploaded(pool, event, destination):
    """Record a valid late clip while preserving the event's existing metadata."""
    recorded_end = event.end - timedelta(seconds=1)
    await record_event(pool.db, event.model_copy(update={"end": recorded_end}))
    await record_event(pool.db, event.model_copy(update={"id": "other-event"}), "remote")
    await process_video(pool, event)
    pool.rclone.assert_awaited_once_with(f'rclone rcat -vv  "{destination}"', b"clip")
    async with aiosqlite.connect(pool.path) as reader:
        assert await reader.execute_fetchall("SELECT end FROM events WHERE id = ?", (event.id,)) == [
            (recorded_end.timestamp(),)
        ]
        assert await reader.execute_fetchall("SELECT remote, path FROM backups WHERE id = ?", (event.id,)) == [
            ("remote", destination.split(":", 1)[1])
        ]


async def test_unexpected_error_leaves_event_retryable(pool, event, monkeypatch):
    """Clear the active event and release its signal when path generation fails."""
    with monkeypatch.context() as patch:
        for worker in pool.workers:
            patch.setattr(worker, "_generate_file_path", AsyncMock(side_effect=ValueError))
        await process_video(pool, event)
    await process_video(pool, event)
    pool.rclone.assert_awaited_once()


async def test_event_recorded_during_upload_warns(pool, event, caplog, monkeypatch):
    """Warn if another writer records the same backup during upload."""

    async def upload(*args):
        await record_event(pool.db, event, "remote")
        return 0, "", ""

    pool.rclone.side_effect = upload
    monkeypatch.setattr(pool.workers[0].base_logger, "propagate", True)
    await process_video(pool, event)
    assert [record.levelno for record in caplog.records if "could not be recorded after upload" in record.message] == [
        logging.WARNING
    ]


@pytest.mark.parametrize("first_status", [0, 1], ids=["first-succeeds", "first-fails"])
async def test_overlapping_uploads(pool, event, first_status, destination):
    """Keep the second copy until the first finishes and record one durable backup."""
    upload_started, finish_upload = asyncio.Event(), asyncio.Event()

    async def upload(command, video):
        assert any(worker.current_event is event for worker in pool.workers)
        if video == b"first":
            upload_started.set()
            await finish_upload.wait()
            return first_status, "", ""
        return 0, "", ""

    pool.rclone.side_effect = upload
    pool.queue.put_nowait((event, b"first"))
    assert await receive(pool.queue.taken) == b"first"
    await asyncio.wait_for(upload_started.wait(), timeout=5)
    for video in (b"second", b"third"):
        pool.queue.put_nowait((event, video))
        assert await receive(pool.queue.taken) == video
    assert [worker.current_event for worker in pool.workers] == [event] * 3
    finish_upload.set()
    for _ in range(3):
        await receive(pool.queue.idle)

    payloads = ([b"first", b"second"], [b"first", b"third"]) if first_status else ([b"first"],)
    assert [upload.args[1] for upload in pool.rclone.await_args_list] in payloads
    assert all(worker.current_event is None for worker in pool.workers)
    async with aiosqlite.connect(pool.path) as reader:
        assert await reader.execute_fetchall("SELECT id FROM events") == [(event.id,)]
        assert await reader.execute_fetchall("SELECT * FROM backups") == [
            (event.id, "remote", destination.split(":", 1)[1])
        ]
