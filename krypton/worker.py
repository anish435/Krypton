"""Durable indexing worker. Run with python -m krypton.worker."""
import argparse
import logging
import subprocess
import sys
import time
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select

from . import db, extract, service, storage, sync, video
from .db import Attempt, File, Job, Unit, Version

logger = logging.getLogger("krypton")
TIMEOUT = 300


def claim() -> tuple[UUID, UUID] | None:
    with db.Session.begin() as session:
        row = session.execute(
            service.jobs().where(or_(Job.state == "queued",
                and_(Job.state == "processing", Job.lease < func.now())))
            .order_by(Job.urgent.desc(), Job.created, Job.id)
            .limit(1).with_for_update(of=Job, skip_locked=True)
        ).first()
        if not row:
            return None
        job = row[0]
        if job.state == "processing":
            session.get(Attempt, job.attempt_id).state = "expired"
        job.state = "processing"
        job.lease = session.scalar(select(func.now())) + timedelta(seconds=TIMEOUT + 15)
        job.attempt_id = uuid4()
        session.add(Attempt(id=job.attempt_id, job_id=job.id, state="processing"))
        return job.id, job.attempt_id


def finish(key: UUID, token: UUID, units: list[dict], error: str | None = None) -> bool:
    with db.Session.begin() as session:
        job = session.scalar(select(Job).where(
            Job.id == key, Job.attempt_id == token, Job.lease > func.now(),
            Job.state == "processing",
        ).with_for_update())
        if not job:
            return False
        version = session.get(Version, job.version_id)
        item = session.get(File, version.file_id, with_for_update=True)
        if item.removed or item.current != version.id or not session.get(db.Source, item.source_id).connected:
            error = "Source or version superseded"
        if error is None:
            session.add_all(Unit(version_id=version.id, ordinal=i, **unit)
                            for i, unit in enumerate(units))
        attempt = session.get(Attempt, token)
        job.state = attempt.state = "failed" if error else "ready"
        job.error = attempt.error = error
        job.lease = None
        logger.info("job=%s attempt=%s state=%s", key, token, job.state)
        return not error


def process(key: UUID, token: UUID) -> None:
    try:
        with db.Session() as session:
            row = session.execute(service.jobs().where(
                Job.id == key, Job.attempt_id == token, Job.state == "processing",
                Job.lease > func.now()
            )).first()
            if not row:
                return
            version = row[2]
        if version.kind in ("mp4", "mov"):
            units = video.extract(version, token)
        else:
            units = extract.extract(version)
        finish(key, token, units)
    except storage.InvalidFile as exc:
        finish(key, token, [], str(exc))
    except Exception as exc:
        logger.error("job=%s extraction_error=%s", key, type(exc).__name__)
        finish(key, token, [], "Could not extract file. Check the format and retry.")


def run_once() -> bool:
    ticket = claim()
    if not ticket:
        return False
    try:
        subprocess.run([sys.executable, "-m", "krypton.worker", "--process",
                        *map(str, ticket)], timeout=TIMEOUT, check=True)
    except subprocess.TimeoutExpired:
        finish(*ticket, [], "Processing time limit exceeded")
    except (OSError, subprocess.CalledProcessError):
        finish(*ticket, [], "Extractor stopped unexpectedly")
    return True


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("faster_whisper").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--process", nargs=2, type=UUID)
    args = parser.parse_args()
    if args.process:
        process(*args.process)
    elif args.once:
        run_once()
    else:
        next_scan = 0.0
        interval = max(5, int(db.setting("KRYPTON_SCAN_SECONDS", "60")))
        while True:
            if time.monotonic() >= next_scan:
                sync.scheduled()
                next_scan = time.monotonic() + interval
            if not run_once():
                time.sleep(1)


if __name__ == "__main__":
    main()
