"""Search acceptance fixtures. Each test uses the disposable schema and local storage."""
from time import perf_counter

import pytest

from krypton import worker


def index(upload, files):
    for name, text in files.items():
        upload(name, text.encode())
        worker.process(*worker.claim())


def hits(client, **params):
    start = perf_counter()
    response = client.get("/units", params=params)
    assert response.status_code == 200, response.text
    print("search", params.get("mode", "exact"), round((perf_counter() - start) * 1000, 1), "ms")
    return response.json()


def test_US55_case(client, upload):
    index(upload, {"first.txt": "RAM", "second.txt": "ram"})
    assert [r["content"] for r in hits(client, exact="RAM", case_sensitive=True)] == ["RAM"]
    assert {r["content"] for r in hits(client, exact="ram", case_sensitive=False)} == {"RAM", "ram"}
    assert [r["content"] for r in hits(client, exact="ram")] == ["ram"]


def test_US58_literal(client, upload):
    values = ["C", "C++", "C#", "CS-101", "CS101", "100%", "100x", "a_b", "axb", "café", "தமிழ்"]
    index(upload, {f"{i}.txt": word for i, word in enumerate(values)})
    for word in ("C++", "C#", "CS-101", "100%", "a_b", "café", "தமிழ்"):
        assert [row["content"] for row in hits(client, mode="exact", q=word)] == [word]
    assert client.get("/units?exact=C%2B%2B").json()[0]["content"] == "C++"


@pytest.mark.parametrize("params", [
    {"mode": "invalid", "q": "x"}, {"mode": "exact"}, {"q": "   "}, {"exact": "a" * 501},
    {"exact": "one", "semantic": "two"}, {"mode": "semantic", "q": "query", "case_sensitive": True},
    {"offset": -1}, {"limit": 0}, {"case_sensitive": "invalid", "exact": "test"},
])
def test_invalid_search(client, params):
    assert client.get("/units", params=params).status_code == 422


def test_US56_US62_words(client, upload):
    index(upload, {"one.txt": "flow with five other words between control",
                   "two.txt": "flow\ncontrol", "three.txt": "packet, one two three loss",
                   "four.txt": "packet one two three four loss", "five.txt": "packet\nloss",
                   "six.txt": "packet packet loss", "seven.txt": "loss packet"})
    assert [r["filename"] for r in hits(client, mode="keywords", q="flow control")] == ["one.txt"]
    assert {r["filename"] for r in hits(client, mode="proximity", q="packet loss", gap=3)} == {
        "three.txt", "six.txt", "seven.txt"
    }
    assert [r["filename"] for r in hits(client, mode="proximity", q="packet packet", gap=0)] == ["six.txt"]
    for query in ("packet", "packet loss rate", "!!!"):
        assert client.get("/units", params={"mode": "proximity", "q": query, "gap": 3}).status_code == 422


def test_US59_filename(client, upload):
    index(upload, {"lab-seven.txt": "unrelated notes\nother passage"})
    hit, = hits(client, mode="filename", q="lab-seven")
    assert hit["filename"] == "lab-seven.txt" and hit["match"] == "filename"
    assert not hits(client, exact="lab-seven")


def test_US60_glossary(client, upload, source):
    other = client.post("/sources", json={"name": "Course B"}).json()["id"]
    for owner in (source, other):
        upload("notes.txt", b"round trip time\nreal time transfer", owner)
        worker.process(*worker.claim())
    path = f"/sources/{source}/glossary/RTT"
    assert client.put(path, json={"expansion": "round trip time"}).is_success
    assert not hits(client, exact="RTT")
    match, = hits(client, exact="RTT", glossary=True)
    assert match["source_id"] == source and match["match"] == "glossary"
    assert match["expansion"] == match["content"] == "round trip time"
    assert not hits(client, exact="RTT", glossary=True, source_id=other)
    assert client.put(f"/sources/{other}/glossary/rtt", json={"expansion": "real time transfer"}).is_success
    assert {r["source"]: r["content"] for r in hits(client, exact="RTT", glossary=True)} == {
        "Course A": "round trip time", "Course B": "real time transfer",
    }
    assert client.put(path, json={"expansion": "  "}).status_code == 422
    assert client.put(path, json={"expansion": "other"}, headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_US15_fuzzy(client, upload):
    passages = ["synchronization", "small mammals", "optical cable", "packet loss", "chromosome",
                "symphony", "sunflowers", "humid air", "acoustic waves", "written notes", "flags",
                "window size", "dynamic memory", "acknowledgement", "traffic lights", "data flow",
                "pencils", "spectrum", "circuits", "wind power"]
    index(upload, {"terms.txt": "\n".join(passages)})
    for query in ("syncronization", "synchro"):
        matches = hits(client, mode="fuzzy", q=query, limit=5)
        assert matches[0]["content"] == "synchronization"
    index(upload, {"variant.txt": "syncronization"})
    found = hits(client, mode="fuzzy", q="synchronization")
    assert [r["content"] for r in found[:2]] == ["synchronization", "syncronization"]
    assert found[0]["score"] > found[1]["score"]
    assert not hits(client, mode="fuzzy", q="watermelon")


def test_US15_unrelated(client, upload):
    index(upload, {"one.txt": "synchronization"})
    assert not hits(client, mode="fuzzy", q="watermelon")
    assert not hits(client, mode="fuzzy", q="sy")
    assert client.get("/units?mode=fuzzy&q=...").status_code == 422


def test_US61_label(client, upload):
    from io import BytesIO
    from PIL import Image, ImageDraw, ImageFont
    from hashlib import sha256
    from uuid import UUID
    from krypton import db, storage

    for name, text in [("001.png", "Link Layer"), ("002.png", "")]:
        image = Image.new("RGB", (768, 300), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle((40, 40, 725, 260), outline="black", width=3)
        draw.text((110, 101), text, font=ImageFont.truetype("arial.ttf", 62), fill="black")
        output = BytesIO()
        image.save(output, "PNG")
        data = output.getvalue()
        item = upload(name, data)
        assert worker.run_once()
        job = client.get("/jobs/" + item["job_id"]).json()
        assert job["state"] == "ready"
        original = storage.path(UUID(job["version_id"])).read_bytes()
        assert sha256(original).digest() == sha256(data).digest()
    match, = hits(client, mode="image_text", q="Link Layer")
    assert match["filename"] == "001.png" and "Link Layer" in match["content"]
    assert match["artifact"] and match["match"] == "image_text"
    assert not hits(client, exact="Link Layer")
    with db.Session.begin() as session:
        unit = session.get(db.Unit, UUID(match["unit_id"]))
        unit.content = ""
        unit.representation = "thumbnail-png-v1"
    assert not hits(client, mode="image_text", q="Link Layer")
    path = f"/units/{match['unit_id']}/ocr?version_id={match['version_id']}"
    assert client.post(path).is_success
    assert client.post(path).is_success
    restored, = hits(client, mode="image_text", q="Link Layer")
    assert restored == match


def test_US64_speech(client, upload, tmp_path):
    from PIL import Image, ImageDraw, ImageFont
    import subprocess
    from krypton import video

    for spoken in (False, True):
        image = Image.new("RGB", (640, 360), "#eeefee")
        draw = ImageDraw.Draw(image)
        draw.rectangle((125, 140, 510, 241), fill="black")
        for x in (135, 490):
            draw.line((x, 140, x, 40), fill="black", width=7)
        for x in range(160, 475, 40):
            draw.rectangle((x, 180, x+24, 200), fill="green")
        if not spoken:
            draw.text((90, 275), "default gateway", font=ImageFont.truetype("arial.ttf", 38), fill="black")
        frame = tmp_path / "router.png"
        image.save(frame)
        name = "speech.mp4" if spoken else "silent.mp4"
        path = tmp_path / name
        args = [video.binary("ffmpeg"), "-v", "error", "-loop", "1", "-framerate", "4", "-i", str(frame)]
        if spoken:
            subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                            "Add-Type -AssemblyName System.Speech; "
                            "$voice = [System.Speech.Synthesis.SpeechSynthesizer]::new(); "
                            "$voice.SelectVoice('Microsoft David Desktop'); "
                            "$voice.SetOutputToWaveFile('gateway.wav'); "
                            "$voice.Speak('Default gateway.'); $voice.Dispose()"],
                           cwd=tmp_path, check=True, timeout=20)
            args += ["-i", str(tmp_path / "gateway.wav"), "-af", "adelay=2000,apad", "-c:a", "aac"]
        subprocess.run(args + ["-t", "10", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
                       check=True, timeout=30)
        upload(name, path.read_bytes())
        assert worker.run_once()
    units = client.get("/units").json()
    assert len(units) == 2
    silent = next(row for row in units if row["filename"] == "silent.mp4")
    assert silent["artifact"] and not silent["content"]
    match, = hits(client, mode="speech", q="default gateway")
    assert match["filename"] == "speech.mp4" and match["location"]["start"] <= 2 < match["location"]["end"]
    assert match["match"] == "speech" and not hits(client, mode="speech", q="default gateway", kind="txt")


def test_US63_unreadable(client, tmp_path, monkeypatch):
    from io import BytesIO
    from PIL import Image
    from krypton import db

    monkeypatch.setenv("KRYPTON_CLIP", "")
    bad = client.post("/units/reference", content=b"broken")
    assert bad.status_code == 422 and "Unreadable" in bad.json()["detail"]
    image = BytesIO()
    Image.new("RGB", (64, 64), "red").save(image, "PNG")
    assert client.post("/units/reference", content=image.getvalue()).status_code == 503
    assert client.get("/units?mode=visual&q=red").status_code == 503
    assert not list(db.STORAGE.glob("*"))
    with db.Session() as session:
        assert session.query(db.File).count() == session.query(db.Job).count() == 0
    assert client.post("/units/reference", content=b"x", headers={"Authorization": "Bearer bad"}).status_code == 401


def test_US19_merge(client, upload, pdf):
    upload("pages.pdf", pdf([""] * 6 + ["red bicycle", "red bicycle"]))
    worker.process(*worker.claim())
    data = [client.get("/units?mode=hybrid&q=red%20bicycle").json() for _ in range(3)]
    rows = data[0]["hits"]
    assert {r["location"]["page"] for r in rows} == {7, 8}
    assert len(rows) == 2 and len({r["unit_id"] for r in rows}) == 2
    assert len({r["version_id"] for r in rows}) == 1
    assert all(set(r["evidence"]) == {"exact", "semantic", "fuzzy"} for r in rows)
    expected = sorted(r["unit_id"] for r in rows)
    assert all([r["unit_id"] for r in result["hits"]] == expected for result in data)
    assert [r["score"] for r in rows] == pytest.approx([2.4 / 61, 2.4 / 61])


def test_US19_ties(client, upload, monkeypatch):
    monkeypatch.setenv("KRYPTON_CLIP", "")
    index(upload, {"first.txt": "red bicycle\nred bicycle"})
    params = {"mode": "hybrid", "q": "red bicycle"}
    result = client.get("/units", params=params).json()
    assert all(client.get("/units", params=params).json() == result for _ in range(2))
    assert result["notices"] == ["Visual search unavailable"]
    assert len(result["hits"]) == 2
    assert result["hits"][0]["score"] == result["hits"][1]["score"]
    for offset, row in enumerate(result["hits"]):
        part = client.get("/units", params={**params, "offset": offset, "limit": 1}).json()
        assert part["hits"] == [row]


def test_US65_context(client, upload, monkeypatch):
    from krypton import ranking
    from threading import Event

    index(upload, {"lighting.txt": "The light switch controls lamps in a room.",
                   "network.txt": "Switch hardware forwards Ethernet frames between network ports."})
    params = {"mode": "hybrid", "q": "switch forwarding frames", "kind": "txt"}
    original = client.get("/units", params=params).json()
    assert {h["filename"] for h in original["hits"]} == {"network.txt", "lighting.txt"}
    result = client.get("/units", params={**params, "contextual": True}).json()
    assert [h["filename"] for h in result["hits"]] == ["network.txt", "lighting.txt"]
    assert result["hits"][0]["score"] != original["hits"][0]["score"]
    waiting, release = Event(), Event()
    original_context = ranking.contextual

    def slow(*args):
        waiting.set()
        assert release.wait(5)
        return original_context(*args)

    monkeypatch.setattr(ranking, "contextual", slow)
    try:
        fallback = client.get("/units", params={**params, "contextual": True}).json()
        assert waiting.is_set()
        assert fallback["hits"] == original["hits"]
        assert "Original ranking retained" in fallback["notices"][0]
    finally:
        release.set()
