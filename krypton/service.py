from hashlib import sha256
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import db, storage
from .db import File, Job, Source, Unit, Version


def source(session: Session, key: UUID, lock: bool = False) -> Source:
    query = select(Source).where(Source.id == key, Source.workspace == db.WORKSPACE, Source.connected)
    item = session.scalar(query.with_for_update() if lock else query)
    if item is None:
        raise HTTPException(404, "Source unavailable")
    return item


def label(name: str) -> str:
    if not name.strip() or len(name) > 120 or not name.isprintable():
        raise HTTPException(422, "Invalid source name")
    return name.strip()


def create_source(name: str, folder: str | None = None,
                  exclusions: list[str] | None = None) -> Source:
    try:
        with db.Session.begin() as session:
            item = Source(name=label(name), workspace=db.WORKSPACE, folder=folder,
                          exclusions=exclusions or [])
            session.add(item)
        return item
    except IntegrityError:
        raise HTTPException(409, "Source name already exists") from None


def snapshot(session: Session, item: File, name: str, data: bytes, kind: str) -> Job:
    version = Version(id=uuid4(), file_id=item.id, name=name, size=len(data),
                      digest=sha256(data).hexdigest(), kind=kind)
    session.add(version)
    session.flush()
    item.current = version.id
    item.name = name
    job = Job(version_id=version.id)
    session.add(job)
    session.flush()
    storage.save(version.id, data)
    # Track only files this transaction created. A rolled-back scan or upload
    # must discard snapshots even if a previous write in the same scan succeeded.
    session.info.setdefault("snapshots", []).append(storage.path(version.id))
    return job


@event.listens_for(Session, "after_rollback")
def discard_snapshots(session):
    for path in session.info.pop("snapshots", []):
        path.unlink(missing_ok=True)


@event.listens_for(Session, "after_commit")
def release_snapshots(session):
    if not session.in_nested_transaction():
        session.info.pop("snapshots", None)


def submit(session: Session, owner: Source, name: str, data: bytes) -> dict:
    kind = storage.validate(name, data)
    digest = sha256(data).hexdigest()
    match = session.execute(
        select(File, Job).join(Version, File.current == Version.id)
        .join(Job, Job.version_id == Version.id)
        .where(File.source_id == owner.id, ~File.removed, Version.digest == digest,
               Job.state.in_(["queued", "processing", "ready"]))
    ).first()
    if match:
        item, job = match
        status = "duplicate"
    else:
        item = File(id=uuid4(), source_id=owner.id)
        job = snapshot(session, item, name, data, kind)
        session.add(item)
        status = "accepted"
    return {"name": name, "status": status, "job_id": job.id, "file_id": item.id}


def jobs():
    return (select(Job, File, Version, Source)
            .join(Version, Job.version_id == Version.id)
            .join(File, File.id == Version.file_id)
            .join(Source, Source.id == File.source_id)
            .where(Source.workspace == db.WORKSPACE, Source.connected, ~File.removed,
                   File.current == Version.id))


def job_status(row) -> dict:
    job, item, version, owner = row
    return {"job_id": job.id, "file_id": item.id, "version_id": version.id,
            "source_id": owner.id, "name": item.name, "state": job.state,
            "error": job.error, "urgent": job.urgent}


def control(key: UUID, action: str) -> dict:
    with db.Session.begin() as session:
        row = session.execute(jobs().where(Job.id == key).with_for_update(of=Job)).first()
        if not row:
            raise HTTPException(404, "Job unavailable")
        job = row[0]
        if action == "retry" and job.state == "failed":
            job.state = "queued"
            job.error = None
        elif action == "cancel" and job.state == "queued":
            job.state = "cancelled"
        elif action == "urgent" and job.state == "queued":
            job.urgent = True
        result = job_status(row)
        if action == "cancel" and job.state in ("ready", "failed"):
            result["message"] = "Job already finished"
        return result


def published():
    return (jobs().add_columns(Unit).join(Unit, Unit.version_id == Version.id)
            .where(Job.state == "ready"))


def passage(row) -> dict:
    _, item, version, owner, unit = row
    return {"workspace_id": owner.workspace, "source_id": owner.id, "source": owner.name,
            "file_id": item.id, "version_id": version.id, "unit_id": unit.id,
            "filename": item.name, "original_filename": version.name, "type": version.kind,
            "content": unit.content, "location": unit.location, "state": "ready",
            "representation": unit.representation, "artifact": unit.artifact}


def rename(key: UUID, name: str) -> dict:
    try:
        with db.Session.begin() as session:
            item = source(session, key, lock=True)
            item.name = label(name)
        return {"id": item.id, "name": item.name}
    except IntegrityError:
        raise HTTPException(409, "Source name already exists") from None


def replace_failed(key: UUID, data: bytes) -> dict:
    with db.Session.begin() as session:
        row = session.execute(jobs().where(Job.id == key).with_for_update(of=Job)).first()
        if not row:
            raise HTTPException(404, "Job unavailable")
        job, item, _, owner = row
        if job.state != "failed" or owner.folder:
            raise HTTPException(409, "Only failed manual uploads can be replaced")
        kind = storage.validate(item.name, data)
        replacement = snapshot(session, item, item.name, data, kind)
        return job_status((replacement, item, session.get(Version, item.current), owner))
