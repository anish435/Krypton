"""Pure boundary checks for extraction and storage."""
from types import SimpleNamespace
from uuid import uuid4

import pytest

from krypton import db, extract, storage


def test_chunk_offsets(monkeypatch):
    monkeypatch.setattr(db, "WORDS", 2)
    text = "  café  தமிழ்\tend\nsecond paragraph"
    chunks = list(extract.passages(text, {"page": 2}, base=10))
    assert [u["content"] for u in chunks] == ["café  தமிழ்", "end", "second paragraph"]
    for unit in chunks:
        loc = unit["location"]
        assert loc["page"] == 2
        assert text[loc["start"] - 10:loc["end"] - 10] == unit["content"]


@pytest.mark.parametrize("name", ["../a.txt", "C:notes.txt", "a/b.txt", "a\\b.txt", "\0.txt"])
def test_reject_unsafe_names(name):
    with pytest.raises(storage.InvalidFile, match="filename"):
        storage.validate(name, b"notes")


def test_reject_wrong_signature():
    with pytest.raises(storage.InvalidFile, match="signature"):
        storage.validate("notes.txt", b"%PDF-1.7")
    with pytest.raises(storage.InvalidFile, match="signature"):
        storage.validate("notes.pdf", b"plain text")


def test_integrity_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "STORAGE", tmp_path)
    version = SimpleNamespace(id=uuid4(), digest="wrong")
    storage.save(version.id, b"data")
    with pytest.raises(storage.InvalidFile, match="integrity"):
        storage.read(version)


def test_document_bounds(monkeypatch):
    from io import BytesIO
    from zipfile import ZipFile
    import pymupdf

    with pymupdf.open() as doc:
        doc.new_page(width=2500, height=2000)
        with pytest.raises(storage.InvalidFile, match="too large"):
            extract.recognize(doc[0])
    archive = BytesIO()
    with ZipFile(archive, "w") as doc:
        for i in range(2001):
            doc.writestr(str(i), b"")
    with pytest.raises(storage.InvalidFile, match="expansion limit"):
        list(extract.docx(archive.getvalue()))
    monkeypatch.setattr(db, "WORDS", 1)
    monkeypatch.setattr(storage, "read", lambda version: b"word " * 50_001)
    with pytest.raises(storage.InvalidFile, match="Passage limit"):
        extract.extract(SimpleNamespace(kind="txt", id=uuid4(), digest="unused"))
