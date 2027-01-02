import subprocess
import sys
from hashlib import sha256
from io import BytesIO
from uuid import UUID

import pymupdf
import pytest
from docx import Document
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import func, select

from krypton import db, storage, video, worker


def test_US14_US52_docx(client, upload, pdf):
    doc = Document()
    doc.add_paragraph("Introduction")
    for lab in ("Lab A", "Lab B"):
        doc.add_heading(lab, 1)
        doc.add_heading("Results", 2)
        doc.add_paragraph("token rotation" if lab == "Lab B" else "other")
    data = BytesIO()
    doc.save(data)
    upload("labs.docx", data.getvalue())
    upload("notes.txt", b"window size")
    upload("notes.pdf", pdf(["window size"]))
    while worker.run_once():
        pass
    hit = client.get("/units?exact=token%20rotation").json()[0]
    ref = f"/units/{hit['unit_id']}?version_id={hit['version_id']}"
    opened = client.get(ref).json()
    assert opened["location"]["heading_path"] == ["Lab B", "Results"]
    text = "\n".join(p.text for p in doc.paragraphs)
    loc = opened["location"]
    assert text[loc["start"]:loc["end"]] == "token rotation"
    intro = client.get("/units?exact=Introduction").json()[0]
    assert intro["location"] == {"heading_path": [], "start": 0, "end": 12}
    before = client.get("/units?exact=window%20size").json()
    assert {h["filename"] for h in before} == {"notes.txt", "notes.pdf"}
    damaged = upload("bad.docx", b"PK\x03\x04broken")
    assert worker.run_once()
    failure = client.get("/jobs/" + damaged["job_id"]).json()
    assert client.get("/units?exact=window%20size").json() == before
    assert failure["state"] == "failed" and "Corrupt DOCX" in failure["error"]
    with db.Session() as session:
        assert session.query(db.Unit).filter_by(version_id=failure["version_id"]).count() == 0
    assert {r["filename"] for r in client.get("/units?exact=window%20size").json()} == {"notes.txt", "notes.pdf"}
    assert len(client.get("/units?exact=window%20size").json()) == 2


def test_US51_ocr(client, upload):
    image = Image.new("RGB", (1200, 220), "white")
    ImageDraw.Draw(image).text((40, 40), "token bucket", fill="black",
                               font=ImageFont.truetype("arial.ttf", 96))
    png = BytesIO()
    image.save(png, "PNG")
    with pymupdf.open() as doc:
        doc.new_page()
        doc.new_page()
        page = doc.new_page(width=600, height=110)
        page.insert_image(page.rect, stream=png.getvalue())
        upload("scan.pdf", doc.tobytes())
        page.insert_text((20, 50), "token bucket")
        upload("mixed.pdf", doc.tobytes())
    worker.run_once()
    worker.run_once()
    hits = client.get("/units?exact=token%20bucket").json()
    assert sorted(h["filename"] for h in hits) == ["mixed.pdf", "scan.pdf"]
    assert all(h["location"]["page"] == 3 for h in hits)
    assert len(client.get("/units").json()) == 2


def thumbnail(client, hit):
    url = f"/units/{hit['unit_id']}/thumbnail?version_id={hit['version_id']}"
    result = client.get(url)
    assert result.status_code == 200
    return Image.open(BytesIO(result.content))


def test_US53_orientation(client, upload):
    for name, orientation in [("portrait.jpg", 6), ("upright.jpg", None)]:
        image = Image.new("RGB", (200, 100) if orientation else (100, 200), "blue")
        ImageDraw.Draw(image).rectangle((0, 0, 50, 50), fill="red")
        exif = image.getexif()
        if orientation:
            exif[274] = orientation
        data = BytesIO()
        image.save(data, "JPEG", exif=exif)
        upload(name, data.getvalue())
        worker.run_once()
        hit = next(r for r in client.get("/units").json() if r["filename"] == name)
        original = storage.path(UUID(hit["version_id"])).read_bytes()
        assert sha256(original).digest() == sha256(data.getvalue()).digest()
        thumb = thumbnail(client, hit)
        assert thumb.size == (100, 200)
        assert thumb.getpixel((90 if orientation else 10, 10))[0] > 200
        assert thumb.getpixel((10 if orientation else 90, 10))[2] > 200
        assert thumb.getpixel((10, 190))[2] > 200
        assert not thumb.getexif().get(274)


def make_video(tmp_path, duration, audio=False):
    path = tmp_path / ("speech.mp4" if audio else "silent.mp4")
    args = [video.binary("ffmpeg"), "-v", "error", "-y", "-f", "lavfi", "-i",
            f"color=blue:s=320x240:r=4:d={duration}"]
    if audio:
        subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                        "Add-Type -AssemblyName System.Speech; "
                        "$voice = [System.Speech.Synthesis.SpeechSynthesizer]::new(); "
                        "$voice.SelectVoice('Microsoft David Desktop'); "
                        "$voice.SetOutputToWaveFile('speech.wav'); "
                        "$voice.Speak('Selective acknowledgement.'); $voice.Dispose()"],
                       cwd=tmp_path, check=True)
        args += ["-i", str(tmp_path / "speech.wav"), "-af", "adelay=42000,apad",
                 "-t", str(duration), "-c:a", "aac"]
    args += ["-vf", "drawbox=x=0:y=0:w=120:h=120:color=red:t=fill:enable='between(t,70,79)'",
             "-c:v", "libx264", str(path)]
    subprocess.run(args, check=True)
    return path.read_bytes()


def test_US17_video(client, upload, tmp_path, monkeypatch):
    root = tmp_path / "approved"
    root.mkdir()
    monkeypatch.setenv("KRYPTON_FOLDER_ROOT", str(root))
    recording = root / "silent.mp4"
    recording.write_bytes(make_video(tmp_path, 1))
    owner = client.post("/folders", json={"name": "Video", "folder": "."}).json()["id"]
    versions = []
    for duration in (1, 2, 120):
        if duration != 1:
            recording.write_bytes(make_video(tmp_path, duration))
            assert len(client.post(f"/sources/{owner}/sync").json()["jobs"]) == 1
        assert worker.run_once()
        original, = client.get(f"/sources/{owner}/jobs").json()
        versions.append(original["version_id"])
    assert len(set(versions)) == 3
    with db.Session() as session:
        assert session.query(db.Version).filter_by(file_id=original["file_id"]).count() == 3
    upload("speech.mp4", make_video(tmp_path, 50, audio=True))
    while worker.run_once():
        pass
    hits = client.get("/units").json()
    silent = [r for r in hits if r["filename"] == "silent.mp4"]
    assert len(silent) == 12
    assert all(h["file_id"] == original["file_id"] for h in silent)
    assert len({r["location"]["segment_id"] for r in silent}) == 12
    status = client.get("/jobs/" + original["job_id"]).json()
    assert status["state"] == "ready"
    assert {r["version_id"] for r in silent} == {status["version_id"]}
    assert video.probe(storage.path(UUID(status["version_id"]))) == (120, False)
    assert all(0 <= r["location"]["start"] < r["location"]["end"] <= 120 for r in silent)
    assert thumbnail(client, silent[7]).getpixel((30, 30))[0] > 200
    assert thumbnail(client, silent[6]).getpixel((30, 30))[2] > 200
    speech = [r for r in hits if r["filename"] == "speech.mp4"]
    print("Speech", [(r["location"]["start"], r["content"]) for r in speech])
    assert all(not r["content"] for r in speech if r["location"]["start"] < 40)
    hit = next(r for r in speech if "selective" in r["content"].lower())
    assert "acknowledg" in hit["content"].lower()
    assert hit["location"]["start"] <= 42 < hit["location"]["end"]
    matches = client.get("/units", params={"exact": "selective acknowledgement"}).json()
    assert matches == [hit]
    assert client.get("/units?exact=SELECTIVE%20ACKNOWLEDGEMENT").json() == [hit]
    assert client.get("/units?exact=selective%20acknowledgements").json() == []


def test_US54_resume(client, upload, tmp_path, monkeypatch):
    upload("silent.mp4", make_video(tmp_path, 100))
    ticket = worker.claim()
    decode = video.decode
    calls = []
    def interrupt(*args):
        if len(calls) == 4:
            raise SystemExit
        calls.append(args[1])
        return decode(*args)
    monkeypatch.setattr(video, "decode", interrupt)
    with pytest.raises(SystemExit):
        worker.process(*ticket)
    assert client.get("/units").json() == []
    with db.Session.begin() as session:
        assert session.scalar(select(func.count()).select_from(db.Segment)) == 4
        session.get(db.Job, ticket[0]).lease = session.scalar(select(func.now()))
    monkeypatch.setattr(video, "decode", lambda *args: calls.append(args[1]) or decode(*args))
    worker.process(*worker.claim())
    assert calls == list(range(0, 100, 10))
    assert len(client.get("/units").json()) == 10


def test_US54_changed(client, tmp_path, monkeypatch):
    root = tmp_path / "approved"
    root.mkdir()
    monkeypatch.setenv("KRYPTON_FOLDER_ROOT", str(root))
    path = root / "recording.mp4"
    path.write_bytes(make_video(tmp_path, 20))
    owner = client.post("/folders", json={"name": "Video", "folder": "."}).json()["id"]
    ticket = worker.claim()
    decode = video.decode
    def interrupt(*args):
        if args[1]:
            raise SystemExit
        return decode(*args)
    monkeypatch.setattr(video, "decode", interrupt)
    with pytest.raises(SystemExit):
        worker.process(*ticket)
    path.write_bytes(make_video(tmp_path, 5))
    client.post(f"/sources/{owner}/sync")
    worker.process(*ticket)
    with db.Session() as session:
        assert session.scalar(select(func.count()).select_from(db.Segment)) == 0
    assert not client.get("/units").json()
    worker.run_once()
    hits = client.get("/units").json()
    assert len(hits) == 1 and hits[0]["location"]["end"] == 5


def video_worker(stop_after=0, ticket=None):
    """Observe actual FFmpeg seeks and interrupt only after a committed checkpoint."""
    code = """
import os, sys, shlex
from uuid import UUID
from sqlalchemy import event
from sqlalchemy.orm import Session
from krypton import worker
seeks = []
def audit(name, args):
    if name == "subprocess.Popen" and "-frames:v" in args[1]:
        command = shlex.split(args[1], posix=False) if isinstance(args[1], str) else args[1]
        seeks.append(float(command[command.index("-ss") + 1]))
        print(seeks[-1], flush=True)
sys.addaudithook(audit)
@event.listens_for(Session, "after_commit")
def interrupt(session):
    if len(seeks) == int(sys.argv[1]) and seeks:
        os._exit(19)
ticket = tuple(map(UUID, sys.argv[2:])) or worker.claim()
assert ticket
worker.process(*ticket)
"""
    result = subprocess.run([sys.executable, "-c", code, str(stop_after), *map(str, ticket or ())],
                            capture_output=True, text=True, timeout=45)
    assert result.returncode == (19 if stop_after else 0), result.stderr
    return [float(s) for s in result.stdout.splitlines()]


def test_US54_process_restart(client, upload, tmp_path):
    job = upload("silent.mp4", make_video(tmp_path, 100))
    assert video_worker(4) == [5, 15, 25, 35]
    assert client.get("/units").json() == []
    with db.Session.begin() as session:
        current = session.get(db.Job, UUID(job["job_id"]))
        assert current.state == "processing"
        staged = session.query(db.Segment).filter_by(version_id=current.version_id).all()
        assert len(staged) == 4 and all(storage.path(s.thumbnail).is_file() for s in staged)
        current.lease = session.scalar(select(func.now()))
    assert video_worker() == [45, 55, 65, 75, 85, 95]
    hits = client.get("/units").json()
    assert len(hits) == len({h["location"]["segment_id"] for h in hits}) == 10
    assert {h["version_id"] for h in hits} == {str(current.version_id)}
    assert {str(s.id) for s in staged} == {h["location"]["segment_id"] for h in hits[:4]}
    with db.Session() as session:
        assert sorted(a.state for a in session.query(db.Attempt)) == ["expired", "ready"]


def test_US54_process_replaced(client, tmp_path, monkeypatch):
    root = tmp_path / "approved"
    root.mkdir()
    monkeypatch.setenv("KRYPTON_FOLDER_ROOT", str(root))
    recording = root / "recording.mp4"
    recording.write_bytes(make_video(tmp_path, 100))
    owner = client.post("/folders", json={"name": "Video", "folder": "."}).json()["id"]
    assert video_worker(4) == [5, 15, 25, 35]
    with db.Session() as session:
        job = session.query(db.Job).one()
        ticket = job.id, job.attempt_id
        old = {str(s.id) for s in session.query(db.Segment)}
        assert len(old) == 4
    recording.write_bytes(make_video(tmp_path, 20))
    assert len(client.post(f"/sources/{owner}/sync").json()["jobs"]) == 1
    assert video_worker(ticket=ticket) == []
    assert not worker.finish(*ticket, [{"content": "stale", "location": {}}])
    assert not client.get("/units").json()
    with db.Session() as session:
        assert session.query(db.Segment).count() == 0
    assert video_worker() == [5, 15]
    current = client.get("/units").json()
    assert len(current) == 2
    assert all(h["version_id"] != str(job.version_id) for h in current)
    assert old.isdisjoint(h["location"]["segment_id"] for h in current)
