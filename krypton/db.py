"""Shared PostgreSQL metadata and local configuration."""
import os
from pathlib import Path
from uuid import UUID, uuid4
from datetime import datetime

from sqlalchemy import (
    JSON, URL, DateTime, ForeignKey, Index, UniqueConstraint, create_engine, func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


def setting(name: str, default: str = "") -> str:
    if name in os.environ:
        return os.environ[name]
    path = Path(".env")
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == name:
                return value.strip()
    return default


url = URL.create(
    "postgresql+psycopg", username="krypton", password=setting("POSTGRES_PASSWORD"),
    host="127.0.0.1", port=55432, database="krypton",
)
engine = create_engine(url, pool_pre_ping=True)
Session = sessionmaker(engine, expire_on_commit=False)
WORKSPACE = UUID(setting("KRYPTON_WORKSPACE", "00000000-0000-0000-0000-000000000001"))
STORAGE = Path(setting("KRYPTON_STORAGE", "storage")).resolve()
LIMIT = int(setting("KRYPTON_LIMIT_BYTES", str(10 * 1024 * 1024)))
WORDS = int(setting("KRYPTON_CHUNK_WORDS", "100"))
if LIMIT < 1 or WORDS < 1:
    raise ValueError("Upload and passage limits must be positive")


class Base(DeclarativeBase):
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Source(Base):
    __tablename__ = "sources"
    __table_args__ = (UniqueConstraint("workspace", "name"),)
    workspace: Mapped[UUID] = mapped_column(index=True)
    name: Mapped[str]
    folder: Mapped[str | None]
    exclusions: Mapped[list] = mapped_column(JSON, default=list)
    paused: Mapped[bool] = mapped_column(default=False)
    connected: Mapped[bool] = mapped_column(default=True)


class GlossaryEntry(Base):
    __tablename__ = "glossary"
    __table_args__ = (UniqueConstraint("source_id", "term"),)
    source_id: Mapped[UUID] = mapped_column(ForeignKey("sources.id"))
    term: Mapped[str]
    expansion: Mapped[str]


class File(Base):
    __tablename__ = "files"
    source_id: Mapped[UUID] = mapped_column(ForeignKey("sources.id"), index=True)
    current: Mapped[UUID] = mapped_column(ForeignKey("versions.id", use_alter=True, name="fk_current"))
    name: Mapped[str]
    identity: Mapped[str | None]
    removed: Mapped[bool] = mapped_column(default=False)


class Version(Base):
    __tablename__ = "versions"
    file_id: Mapped[UUID] = mapped_column(ForeignKey("files.id", deferrable=True, initially="DEFERRED"), index=True)
    name: Mapped[str]
    digest: Mapped[str] = mapped_column(index=True)
    size: Mapped[int]
    kind: Mapped[str]


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (Index("queue_order", "state", "urgent", "created"),)
    version_id: Mapped[UUID] = mapped_column(ForeignKey("versions.id"), unique=True)
    state: Mapped[str] = mapped_column(default="queued")
    urgent: Mapped[bool] = mapped_column(default=False)
    error: Mapped[str | None]
    lease: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_id: Mapped[UUID | None]


class Attempt(Base):
    __tablename__ = "attempts"
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id"), index=True)
    state: Mapped[str]
    error: Mapped[str | None]


class Unit(Base):
    __tablename__ = "units"
    __table_args__ = (UniqueConstraint("version_id", "ordinal"),)
    version_id: Mapped[UUID] = mapped_column(ForeignKey("versions.id"))
    ordinal: Mapped[int]
    content: Mapped[str]
    location: Mapped[dict] = mapped_column(JSON)
    representation: Mapped[str] = mapped_column(default="text-v1")
    artifact: Mapped[UUID | None]


class Batch(Base):
    __tablename__ = "batches"
    source_id: Mapped[UUID] = mapped_column(ForeignKey("sources.id"), index=True)


class Receipt(Base):
    __tablename__ = "receipts"
    batch_id: Mapped[UUID] = mapped_column(ForeignKey("batches.id"), index=True)
    name: Mapped[str]
    state: Mapped[str] = mapped_column(default="pending")
    error: Mapped[str | None]
    job_id: Mapped[UUID | None] = mapped_column(ForeignKey("jobs.id"))


class Scan(Base):
    __tablename__ = "scans"
    source_id: Mapped[UUID] = mapped_column(ForeignKey("sources.id"), index=True)
    state: Mapped[str]
    error: Mapped[str | None]
    jobs: Mapped[list] = mapped_column(JSON, default=list)


class Segment(Base):
    """A completed interval is also its durable checkpoint."""
    __tablename__ = "segments"
    __table_args__ = (UniqueConstraint("version_id", "ordinal"),)
    version_id: Mapped[UUID] = mapped_column(ForeignKey("versions.id"))
    ordinal: Mapped[int]
    start: Mapped[float]
    end: Mapped[float]
    transcript: Mapped[str]
    thumbnail: Mapped[UUID]
