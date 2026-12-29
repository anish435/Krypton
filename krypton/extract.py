"""Extract locations in the original document, one physical page at a time."""
import re
from collections.abc import Iterator

import pymupdf

from . import db, storage
from .storage import InvalidFile


def passages(text: str, location: dict, base: int = 0) -> Iterator[dict]:
    for paragraph in re.finditer(r"[^\r\n]+", text):
        words = list(re.finditer(r"\S+", paragraph.group()))
        for index in range(0, len(words), db.WORDS):
            group = words[index:index + db.WORDS]
            start = paragraph.start() + group[0].start()
            end = paragraph.start() + group[-1].end()
            yield {"content": text[start:end], "location": {
                **location, "start": base + start, "end": base + end,
            }}


def notes(data: bytes) -> Iterator[dict]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise InvalidFile("Invalid UTF-8 encoding") from None
    section = None
    offset = 0
    for line in text.splitlines(keepends=True):
        header = re.match(r"^\s*(?:#+\s+|Section\s+\d+\b)(.*)", line, re.I)
        if header:
            section = line.strip().lstrip("#").strip()
        yield from passages(line, {"section": section}, offset)
        offset += len(line)


def pdf(data: bytes) -> Iterator[dict]:
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        if doc.needs_pass:
            raise InvalidFile("Locked PDF requires an unlocked replacement")
        if doc.is_repaired or doc.page_count > 1000:
            raise InvalidFile("Corrupt PDF or page limit exceeded")
        for number, page in enumerate(doc, 1):
            yield from passages(page.get_text(), {"page": number})


def extract(version: db.Version) -> list[dict]:
    data = storage.read(version)
    reader = {"txt": notes, "pdf": pdf}[version.kind]
    units = []
    for unit in reader(data):
        if len(units) >= 50000:
            raise InvalidFile("Passage limit exceeded")
        units.append(unit)
    if not units:
        raise InvalidFile("No content")
    return units
