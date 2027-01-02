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
    assert client.get("/units?exact=Sliding%20Window").json() == []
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
    from threading import Barrier
    from krypton import storage

    upload("notes.txt", b"safety net")
    worker.process(*worker.claim())
    raw = pdf(["trial passage", "recovery-marker"])
    item = upload("trial.pdf", raw)
    key = item["job_id"]
    ticket = worker.claim()
    with db.Session() as session:
        version = session.get(db.Job, ticket[0]).version_id
    # Simulate a transient failed read of the isolated snapshot.
    path = storage.path(version)
    path.write_bytes(raw[:-1])
    worker.process(*ticket)
    status = client.get("/jobs/" + key).json()
    assert status["state"] == "failed" and "integrity" in status["error"]
    assert [h["content"] for h in client.get("/units").json()] == ["safety net"]
    path.write_bytes(raw)
    barrier = Barrier(2, timeout=5)

    def retry():
        barrier.wait()
        return client.post(f"/jobs/{key}/retry").json()

    with ThreadPoolExecutor(2) as pool:
        results = [future.result(10) for future in [pool.submit(retry) for _ in range(2)]]
    assert all(r["state"] == "queued" for r in results)
    active = worker.claim()
    assert active[0] == ticket[0] and active[1] != ticket[1]
    assert worker.claim() is None
    with db.Session() as session:
        attempts = session.scalars(select(db.Attempt).where(db.Attempt.job_id == ticket[0])).all()
        assert sorted(a.state for a in attempts) == ["failed", "processing"]
        assert session.query(db.Unit).filter_by(version_id=version).count() == 0
    worker.process(*active)
    hit, = client.get("/units?exact=recovery-marker").json()
    assert hit["version_id"] == str(version)
    with db.Session() as session:
        assert session.query(db.Job).filter_by(version_id=version, state="ready").count() == 1
        assert session.query(db.Unit).filter_by(version_id=version).count() == 2
        assert session.query(db.Attempt).filter_by(job_id=ticket[0], state="ready").count() == 1
    assert len(list(db.STORAGE.iterdir())) == 2


def test_US07_mid_extraction(client, upload, pdf, monkeypatch):
    from krypton import extract
    item = upload("trial.pdf", pdf(["trial passage", "recovery-marker"]))
    original = extract.pdf

    def interrupted(data):
        yield next(original(data))
        raise OSError("read interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(extract, "pdf", interrupted)
        worker.process(*worker.claim())
    assert client.get("/jobs/" + item["job_id"]).json()["state"] == "failed"
    assert not client.get("/units").json()
    assert client.post("/jobs/" + item["job_id"] + "/retry").is_success
    worker.process(*worker.claim())
    assert len(client.get("/units?exact=recovery-marker").json()) == 1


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
    assert len({row["file_id"] for row in results}) == 1
    assert len(list(db.STORAGE.iterdir())) == 1
    worker.run_once()
    assert client.get("/units?limit=1").json()[0]["content"] == "one"
    assert client.get("/units?limit=1&offset=1").json()[0]["content"] == "two"
    with db.Session() as session:
        assert session.query(db.Job).count() == session.query(db.Attempt).count() == 1
        assert session.query(db.Unit).count() == 2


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


def test_US08_failed_duplicate(client, upload):
    original = upload("bad.pdf", b"%PDF-1.7\ninvalid")
    worker.process(*worker.claim())
    assert client.get("/jobs/" + original["job_id"]).json()["state"] == "failed"
    copy = upload("copy.pdf", b"%PDF-1.7\ninvalid")
    assert copy["status"] == "accepted" and copy["job_id"] != original["job_id"]
    worker.process(*worker.claim())
    assert not client.get("/units").json()
    assert len(list(db.STORAGE.iterdir())) == 2
