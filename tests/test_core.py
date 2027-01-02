from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

from sqlalchemy import func, select

from krypton import db, worker


def test_US01_US02_US03_upload_and_index(client, source, upload, pdf):
    notes = "Section 1\r\nstart\r\nSection 2\r\nsliding window"
    txt = upload("notes.txt", notes.encode())
    document = upload("final2.pdf", pdf(["", "alpha-marker", "beta-marker", "", "", "", "sliding window"]))
    assert txt["job_id"] != document["job_id"]
    assert {r["name"] for r in client.get(f"/sources/{source}/jobs").json()} == {"notes.txt", "final2.pdf"}
    bad = client.put(f"/sources/{source}/files?name=unsupported.example", content=b"bad")
    assert bad.status_code == 422
    assert len(client.get(f"/sources/{source}/jobs").json()) == 2
    assert client.get("/units").json() == []
    ticket = worker.claim()
    assert client.get(f"/jobs/{ticket[0]}").json()["state"] == "processing"
    assert not client.get("/units?exact=sliding%20window").json()
    worker.process(*ticket)
    assert worker.run_once()
    assert not worker.run_once()
    hits = client.get("/units?exact=sliding%20window").json()
    assert len(hits) == 2
    by_type = {hit["type"]: hit for hit in hits}
    loc = by_type["txt"]["location"]
    assert loc["section"] == "Section 2"
    assert notes[loc["start"]:loc["end"]] == "sliding window"
    assert by_type["pdf"]["location"]["page"] == 7
    for marker, page in [("alpha-marker", 2), ("beta-marker", 3)]:
        assert client.get("/units", params={"exact": marker}).json()[0]["location"]["page"] == page
    for item in (txt, document):
        status = client.get("/jobs/" + item["job_id"]).json()
        assert status["state"] == "ready"
        assert status["job_id"] == item["job_id"]
        hit = by_type[item["name"].split(".")[1]]
        assert hit["version_id"] == status["version_id"]
        assert hit["file_id"] == status["file_id"] == item["file_id"]
        assert hit["source_id"] == source and hit["source"] == "Course A"
    assert by_type["pdf"]["source_id"] == source
    print("Real TXT/PDF ingestion", [(h["filename"], h["location"]) for h in hits])


def test_US07_retry(client, upload, pdf):
    upload("notes.txt", b"safety net")
    worker.run_once()
    item = upload("trial.pdf", pdf(["trial passage", "recovery-marker"]))
    key = item["job_id"]
    ticket = worker.claim()
    worker.finish(*ticket, [{"content": "trial passage", "location": {"page": 1}}], "Temporary error")
    assert client.get("/jobs/" + key).json()["error"] == "Temporary error"
    assert [h["content"] for h in client.get("/units").json()] == ["safety net"]
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: client.post(f"/jobs/{key}/retry").json(), range(2)))
    assert all(r["state"] == "queued" for r in results)
    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(lambda _: worker.run_once(), range(2))) == 1
    assert len(client.get("/units?exact=recovery-marker").json()) == 1
    with db.Session() as session:
        assert session.scalar(select(func.count()).select_from(db.Attempt).where(
            db.Attempt.job_id == UUID(key))) == 2


def test_US08_source_scope(client, upload):
    first = upload("notes.txt", b"protocol")
    worker.run_once()
    copy = upload("duplicate.txt", b"protocol")
    assert copy["status"] == "duplicate" and copy["job_id"] == first["job_id"]
    second = client.post("/sources", json={"name": "Course B"}).json()["id"]
    upload("notes.txt", b"protocol B", second)
    worker.run_once()
    hits = client.get("/units?exact=protocol").json()
    assert len(hits) == 2 and len({h["file_id"] for h in hits}) == 2
    assert {h["source"] for h in hits} == {"Course A", "Course B"}


def test_expired_worker_cannot_publish(client, upload):
    upload("notes.txt", b"retained")
    old = worker.claim()
    with db.Session.begin() as session:
        session.get(db.Job, old[0]).lease = session.scalar(select(func.now()))
    new = worker.claim()
    assert old[0] == new[0] and old[1] != new[1]
    assert not worker.finish(*old, [{"content": "stale", "location": {}}])
    worker.process(*new)
    assert [h["content"] for h in client.get("/units").json()] == ["retained"]


def test_access_and_integrity(client, source, upload, monkeypatch):
    assert client.get("/units", headers={"Authorization": "Bearer wrong"}).status_code == 401
    for name in ["../unsafe.txt", "evil.pdf", "x\\path.txt", "data.exe"]:
        assert client.put(f"/sources/{source}/files", params={"name": name}, content=b"bad").status_code == 422
    item = upload("safe.txt", b"private")
    worker.run_once()
    monkeypatch.setattr(db, "WORKSPACE", uuid4())
    assert client.get("/units").json() == []
    assert client.get("/jobs/" + item["job_id"]).status_code == 404
    assert client.get(f"/sources/{source}/jobs").status_code == 404


def test_concurrent_duplicate_and_pagination(client, upload):
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda name: upload(name, b"one\ntwo"), ["a.txt", "b.txt"]))
    assert {row["status"] for row in results} == {"accepted", "duplicate"}
    assert len({row["job_id"] for row in results}) == 1
    worker.run_once()
    assert client.get("/units?limit=1").json()[0]["content"] == "one"
    assert client.get("/units?limit=1&offset=1").json()[0]["content"] == "two"


def test_abandoned_process(client, upload):
    import subprocess
    import sys
    item = upload("interrupted.txt", b"durable")
    child = subprocess.run([sys.executable, "-c",
                            "from krypton.worker import claim; assert claim(); raise SystemExit(9)"])
    assert child.returncode == 9
    assert client.get("/jobs/" + item["job_id"]).json()["state"] == "processing"
    with db.Session.begin() as session:
        job = session.get(db.Job, UUID(item["job_id"]))
        job.lease = session.scalar(select(func.now()))
    assert worker.run_once()
    assert client.get("/units").json()[0]["content"] == "durable"
