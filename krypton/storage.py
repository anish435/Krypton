"""Local storage uses generated keys, never client paths."""
from hashlib import sha256
from pathlib import PureWindowsPath
from uuid import UUID

from . import db


class InvalidFile(ValueError):
    pass


def path(key: UUID):
    return db.STORAGE / key.hex


def save(key: UUID, data: bytes) -> None:
    db.STORAGE.mkdir(parents=True, exist_ok=True)
    destination = path(key)
    with destination.open("xb") as target:
        try:
            target.write(data)
        except OSError:
            target.close()
            destination.unlink(missing_ok=True)
            raise


def read(version: db.Version) -> bytes:
    data = path(version.id).read_bytes()
    if sha256(data).hexdigest() != version.digest:
        raise InvalidFile("Stored file failed integrity check")
    return data


def validate(name: str, data: bytes) -> str:
    if (not name.strip() or len(name) > 255 or PureWindowsPath(name).name != name
            or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name)
            or name.endswith((" ", ".")) or name in (".", "..")):
        raise InvalidFile("Invalid filename")
    if len(data) > db.LIMIT:
        raise InvalidFile(f"File exceeds {db.LIMIT} bytes")
    kind = PureWindowsPath(name).suffix.lower()[1:]
    if kind == "docx" and data.startswith(b"PK\x03\x04"):
        return kind
    if kind in ("jpg", "jpeg") and data.startswith(b"\xff\xd8\xff"):
        return kind
    if kind == "png" and data.startswith(b"\x89PNG\r\n\x1a\n"):
        return kind
    if kind in ("mp4", "mov") and data[4:8] == b"ftyp":
        return kind
    if kind == "pdf" and data.startswith(b"%PDF-"):
        return kind
    if (kind == "txt" and b"\0" not in data
            and not data.startswith((b"%PDF-", b"PK\x03\x04", b"\xff\xd8\xff", b"\x89PNG"))):
        return kind
    raise InvalidFile("Unsupported format or invalid file signature")
