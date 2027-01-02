"""Extract locations in the original document, one physical page at a time."""
import re
from itertools import batched
from io import BytesIO
from pathlib import Path
import os
import shutil
from zipfile import ZipFile
from uuid import uuid4
from collections.abc import Iterator

import pymupdf
import pytesseract
from docx import Document
from PIL import Image, ImageOps

from . import db, storage
from .storage import InvalidFile


def passages(text: str, location: dict, base: int = 0) -> Iterator[dict]:
    for paragraph in re.finditer(r"[^\r\n]+", text):
        words = re.finditer(r"\S+", paragraph.group())
        for group in batched(words, db.WORDS):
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
        if not doc.is_pdf or doc.is_repaired or doc.page_count > 1000:
            raise InvalidFile("Corrupt PDF or page limit exceeded")
        for number, page in enumerate(doc, 1):
            text = page.get_text()
            if not text.strip() and page.get_images():
                text = recognize(page)
            yield from passages(text, {"page": number})


def ensure_tesseract():
    if not shutil.which("tesseract") and os.name == "nt":
        pytesseract.pytesseract.tesseract_cmd = str(
            Path(os.environ["ProgramFiles"]) / "Tesseract-OCR" / "tesseract.exe"
        )


def recognize(page: pymupdf.Page) -> str:
    if page.rect.width * page.rect.height > 4_000_000:
        raise InvalidFile("Page too large for OCR")
    ensure_tesseract()
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(3, 3), colorspace=pymupdf.csRGB)
    image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
    return pytesseract.image_to_string(image, lang="eng", timeout=25)


def docx(data: bytes) -> Iterator[dict]:
    try:
        with ZipFile(BytesIO(data)) as archive:
            if len(archive.infolist()) > 2000 or sum(i.file_size for i in archive.infolist()) > 64 * 1024**2:
                raise InvalidFile("DOCX expansion limit exceeded")
        document = Document(BytesIO(data))
    except InvalidFile:
        raise
    except Exception:
        raise InvalidFile("Corrupt DOCX") from None
    headings = {}
    offset = 0
    for paragraph in document.paragraphs:
        text = paragraph.text
        match = re.fullmatch(r"Heading (\d+)", paragraph.style.name)
        if match:
            level = int(match[1])
            headings = {k: v for k, v in headings.items() if k < level}
            headings[level] = text
        yield from passages(text, {"heading_path": list(headings.values())}, offset)
        offset += len(text) + 1


def thumbnail(data: bytes, kind: str) -> bytes:
    with Image.open(BytesIO(data)) as image:
        expected = "PNG" if kind == "png" else "JPEG"
        if image.format != expected or image.width * image.height > 32_000_000:
            raise InvalidFile("Invalid or oversized image")
        rotated = ImageOps.exif_transpose(image)
        rotated.thumbnail((768, 768))
        output = BytesIO()
        rotated.convert("RGB").save(output, "PNG")
        return output.getvalue()


def image_label(data: bytes) -> str:
    ensure_tesseract()
    with Image.open(BytesIO(data)) as image:
        return pytesseract.image_to_string(image, lang="eng", timeout=25).strip()


def image(data: bytes, kind: str) -> dict:
    artifact = uuid4()
    png = thumbnail(data, kind)
    text = image_label(png)
    storage.save(artifact, png)
    return {"content": text, "location": {"image": True},
            "representation": "thumbnail-png-v1+ocr-eng-v1", "artifact": artifact}


def extract(version: db.Version) -> list[dict]:
    data = storage.read(version)
    if version.kind in ("png", "jpeg", "jpg"):
        return [image(data, version.kind)]
    reader = {"txt": notes, "pdf": pdf, "docx": docx}[version.kind]
    units = []
    for unit in reader(data):
        if len(units) >= 50000:
            raise InvalidFile("Passage limit exceeded")
        units.append(unit)
    if not units:
        raise InvalidFile("No content")
    return units
