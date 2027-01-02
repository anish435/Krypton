"""Local connector. Only a configured root and its ordinary descendants are eligible."""
import os
import stat
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PureWindowsPath
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import delete, func, select

from . import db, service, storage
from .db import File, Scan, Segment, Source, Version


def relative(value: str) -> Path:
    path = Path(value)
    if (not value.strip() or path.is_absolute() or PureWindowsPath(value).anchor
            or any(part.endswith((" ", ".")) for part in path.parts)
            or ".." in path.parts or ":" in value or "\0" in value):
        raise HTTPException(422, "Use a relative folder within the approved root")
    return path


def folder(value: str) -> Path:
    root = db.setting("KRYPTON_FOLDER_ROOT")
    if not root:
        raise HTTPException(403, "No approved local folder root configured")
    path = Path(root).resolve(strict=True)
    for part in relative(value).parts:
        path = path / part
        if path.is_symlink() or path.is_junction():
            raise HTTPException(403, "Links are not permitted")
    if not path.is_dir() or path.is_relative_to(db.STORAGE) or db.STORAGE.is_relative_to(path):
        raise HTTPException(422, "Folder unavailable or overlaps storage")
    return path


@dataclass(frozen=True)
class Entry:
    path: Path
    name: str
    identity: str | None
    digest: str
    kind: str


def read(path: Path) -> tuple[bytes, str | None]:
    if path.is_symlink() or path.is_junction():
        raise OSError("Link encountered")
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        data = stream.read(db.LIMIT + 1)
        after = os.fstat(stream.fileno())
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise OSError("File changed during scan")
    identity = f"{before.st_dev}:{before.st_ino}" if before.st_ino else None
    return data, identity


def list_entries(root: Path, exclusions: list[str]) -> tuple[list[Entry], list[dict]]:
    entries, skipped = [], []
    excluded = {relative(name) for name in exclusions}
    for parent, dirs, names in root.walk(on_error=raise_error):
        dirs[:] = [d for d in dirs if (parent / d).relative_to(root) not in excluded
                   and not (parent / d).is_symlink() and not (parent / d).is_junction()]
        for name in names:
            path = parent / name
            label = path.relative_to(root).as_posix()
            if path.is_symlink() or path.is_junction():
                skipped.append({"name": label, "reason": "Not a regular file"})
                continue
            if not stat.S_ISREG(path.stat().st_mode):
                raise OSError("Not a regular file")
            data, identity = read(path)
            try:
                kind = storage.validate(name, data)
            except storage.InvalidFile as exc:
                skipped.append({"name": label, "reason": str(exc)})
                continue
            entries.append(Entry(path, label, identity, sha256(data).hexdigest(), kind))
    return entries, skipped


def raise_error(error: OSError) -> None:
    raise error


def preview(value: str, exclusions: list[str] | None = None) -> dict:
    try:
        entries, skipped = list_entries(folder(value), exclusions or [])
    except OSError:
        raise HTTPException(422, "Folder unavailable") from None
    return {"candidates": [entry.name for entry in entries], "skipped": skipped}


def reconcile(session, owner: Source, entries: list[Entry]) -> list[str]:
    rows = session.execute(
        select(File, Version).join(Version, File.current == Version.id)
        .where(File.source_id == owner.id, ~File.removed).with_for_update(of=File)
    ).all()
    by_name = {item.name: (item, version) for item, version in rows}
    identities = Counter(entry.identity for entry in entries)
    previous = Counter(item.identity for item, _ in rows)
    by_id = {item.identity: (item, version) for item, version in rows}
    assigned, used, jobs = {}, set(), []
    # Reserve unambiguous renames before matching reused paths.
    for entry in entries:
        identity = entry.identity
        if identity and identities[identity] == previous[identity] == 1:
            item, version = by_id[identity]
            if entry.name == item.name or entry.digest == version.digest:
                assigned[entry.name] = (item, version)
                used.add(item.id)
    for entry in entries:
        match = assigned.get(entry.name)
        if not match and entry.name in by_name and by_name[entry.name][0].id not in used:
            match = by_name[entry.name]
        if match:
            item, version = match
            used.add(item.id)
            item.name = entry.name
            item.identity = entry.identity
            if version.digest == entry.digest and version.kind == entry.kind:
                continue
            session.execute(delete(Segment).where(Segment.version_id == version.id))
        else:
            item = File(id=uuid4(), source_id=owner.id, identity=entry.identity)
        data, identity = read(entry.path)
        if identity != entry.identity or sha256(data).hexdigest() != entry.digest:
            raise OSError("File changed during scan")
        job = service.snapshot(session, item, entry.name, data, entry.kind)
        session.add(item)
        jobs.append(str(job.id))
    for item, _ in rows:
        if item.id not in used:
            item.removed = True
            session.execute(delete(Segment).where(Segment.version_id == item.current))
    return jobs


def scan(key: UUID) -> dict:
    with db.Session.begin() as session:
        owner = service.source(session, key)
        if not owner.folder:
            raise HTTPException(409, "Manual source")
        acquired = session.scalar(select(func.pg_try_advisory_xact_lock(
            int.from_bytes(key.bytes[:8], "big", signed=True)
        )))
        if not acquired:
            return {"state": "scanning"}
        session.refresh(owner, with_for_update=True)
        if not owner.connected:
            raise HTTPException(404, "Source unavailable")
        if owner.paused:
            return {"state": "paused"}
        record = Scan(source_id=key, state="complete")
        session.add(record)
        try:
            entries, skipped = list_entries(folder(owner.folder), owner.exclusions)
            with session.begin_nested():
                record.jobs = reconcile(session, owner, entries)
        except (OSError, HTTPException):
            record.state = "failed"
            record.error = "Folder unavailable or incomplete. Check access and retry."
            skipped = []
        session.flush()
        return {"id": record.id, "state": record.state, "jobs": record.jobs,
                "skipped": skipped, "error": record.error}


def configure(key: UUID, paused: bool | None, exclusions: list[str] | None, disconnect: bool) -> dict:
    with db.Session.begin() as session:
        owner = service.source(session, key, lock=True)
        if not owner.folder:
            raise HTTPException(409, "Manual source")
        if paused is not None:
            owner.paused = paused
        if exclusions is not None:
            owner.exclusions = [relative(value).as_posix() for value in exclusions]
        if disconnect:
            owner.connected = False
        return {"paused": owner.paused, "connected": owner.connected, "exclusions": owner.exclusions}


def scheduled() -> None:
    with db.Session() as session:
        active = list(session.scalars(select(Source.id).where(
            Source.workspace == db.WORKSPACE, Source.connected, ~Source.paused, Source.folder.is_not(None)
        )))
    for key in active:
        try:
            scan(key)
        except HTTPException:
            # A source can be disconnected after the schedule is read.
            continue
