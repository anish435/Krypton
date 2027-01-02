from concurrent.futures import ThreadPoolExecutor
from threading import Event
import os
import subprocess
import sys
import time

from sqlalchemy import event, func, select

import pytest

from krypton import db, storage, sync, worker


@pytest.fixture
def root(tmp_path, monkeypatch):
    root = tmp_path / "approved"
    root.mkdir()
    monkeypatch.setenv("KRYPTON_FOLDER_ROOT", str(root))
    return root


@pytest.fixture
def connect(client, root):
    def create():
        result = client.post("/folders", json={"folder": ".", "name": "Course A"})
        assert result.status_code == 201
        return "/sources/" + result.json()["id"]
    return create


def test_US39_preview(client, root):
    for i in range(6):
        (root / f"{i}.txt").write_text("notes")
    for i in range(2):
        (root / f"{i}.exe").write_bytes(b"exe")
    result = client.get("/folders/preview?folder=.").json()
    assert len(result["candidates"]) == 6
    assert len(result["skipped"]) == 2
    assert all(row['reason'] for row in result['skipped'])
    assert client.get("/sources").json() == []
    assert client.get("/folders/preview?folder=..").status_code == 422
    assert client.get("/folders/preview?folder=C:/").status_code == 422


def test_US11_US12_US13_sync(client, root, connect, pdf):
    source = connect()
    path = root / "final2.pdf"
    path.write_bytes(pdf([""] * 6 + ["sliding window"]))
    assert len(client.post(source + "/sync").json()["jobs"]) == 1
    assert client.post(source + "/sync").json()["jobs"] == []
    worker.run_once()
    old = client.get("/units").json()[0]
    assert old["location"]["page"] == 7
    (root / "notes.txt").write_text("unaffected")
    sync.scheduled()
    worker.run_once()
    path.write_bytes(pdf([""] * 6 + ["rotating token"]))
    assert len(client.post(source + "/sync").json()["jobs"]) == 1
    assert [r["content"] for r in client.get("/units").json()] == ["unaffected"]
    worker.run_once()
    assert client.get("/units?exact=rotating%20token").json()[0]["location"]["page"] == 7
    assert client.get("/units?exact=sliding%20window").json() == []
    assert not client.get("/units?exact=sliding%20window").json()
    path.write_bytes(b"%PDF-1.7\nbad")
    client.post(source + "/sync")
    worker.run_once()
    assert [r["content"] for r in client.get("/units").json()] == ["unaffected"]
    failed = [r["name"] for r in client.get(source + "/jobs").json() if r["state"] == "failed"]
    assert failed == ["final2.pdf"]
    path.write_bytes(pdf(["unaffected"]))
    client.post(source + "/sync")
    worker.run_once()
    hits = client.get("/units?exact=unaffected").json()
    assert len(hits) == 2
    ref = next(r for r in hits if r["type"] == "pdf")
    path.unlink()
    client.post(source + "/sync")
    assert len(client.get("/units?exact=unaffected").json()) == 1
    assert client.get(f"/units/{ref['unit_id']}?version_id={ref['version_id']}").status_code == 404


def test_US11_US13_failed_scan(client, root, connect, monkeypatch):
    for i in range(12):
        (root / f"{i}.txt").write_text(str(i))
    source = connect()
    (root / "0.txt").unlink()
    read = sync.read
    count = 0
    def broken(path):
        nonlocal count
        count += 1
        if count == 6:
            raise OSError("interrupted")
        return read(path)
    monkeypatch.setattr(sync, "read", broken)
    assert client.post(source + "/sync").json()["state"] == "failed"
    assert len(client.get(source + "/jobs").json()) == 12
    root.rename(root.with_name("offline"))
    assert client.post(source + "/sync").json()["error"]
    assert len(client.get(source + "/jobs").json()) == 12


def test_US40_US41_exclusions(client, root, connect):
    source = connect()
    for directory in ["Public", "Drafts"]:
        (root / directory).mkdir()
        (root / directory / "file.txt").write_text(directory)
    client.patch(source + "/monitor", json={"exclusions": ["Drafts"]})
    assert len(client.post(source + "/sync").json()["jobs"]) == 1
    assert client.get(source + "/jobs").json()[0]["name"] == "Public/file.txt"
    client.patch(source + "/monitor", json={"paused": True, "exclusions": []})
    sync.scheduled()
    assert client.post(source + "/sync").json()["state"] == "paused"
    assert len(client.get(source + "/jobs").json()) == 1
    client.patch(source + "/monitor", json={"paused": False})
    assert len(client.post(source + "/sync").json()["jobs"]) == 1
    assert client.post(source + "/sync").json()["jobs"] == []


def test_US42_concurrent(client, root, connect, monkeypatch):
    source = connect()
    (root / "new.txt").write_text("new")
    started, release = Event(), Event()
    original = sync.list_entries
    def wait(*args):
        started.set()
        assert release.wait(5)
        return original(*args)
    monkeypatch.setattr(sync, "list_entries", wait)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(client.post, source + "/sync")
        assert started.wait(5)
        assert client.post(source + "/sync").json() == {"state": "scanning"}
        release.set()
        assert len(future.result().json()["jobs"]) == 1


def test_US43_US44_rename(client, root, connect):
    original = root / "old.txt"
    original.write_text("first")
    source = connect()
    worker.run_once()
    hit = client.get("/units").json()[0]
    original.rename(root / "new.txt")
    original.write_text("second")
    assert len(client.post(source + "/sync").json()["jobs"]) == 1
    worker.run_once()
    rows = client.get("/units").json()
    assert len(rows) == 2
    assert next(r for r in rows if r["filename"] == "old.txt")["file_id"] != hit["file_id"]
    ref = f"/units/{hit['unit_id']}?version_id={hit['version_id']}"
    assert client.get(ref).json()["filename"] == "new.txt"
    assert client.delete(source + "/monitor").json()["connected"]
    assert len(client.get("/units").json()) == 2
    assert not client.delete(source + "/monitor?confirm=true").json()["connected"]
    assert not client.get("/units").json()
    assert original.exists() and (root / "new.txt").exists()


def test_stale_worker(client, root, connect):
    path = root / "notes.txt"
    path.write_text("old")
    source = connect()
    ticket = worker.claim()
    path.write_text("new")
    client.post(source + "/sync")
    assert not worker.finish(*ticket, [{"content": "old", "location": {}}])
    worker.run_once()
    assert [r["content"] for r in client.get("/units").json()] == ["new"]


def test_identical_bytes_do_not_merge_separate_folder_files(client, root, connect):
    first = root / "a.txt"
    second = root / "b.txt"
    first.write_text("same")
    second.write_text("same")
    source = connect()
    old = {row["file_id"] for row in client.get(source + "/jobs").json()}
    first.rename(root / "c.txt")
    second.rename(root / "d.txt")
    client.post(source + "/sync")
    new = client.get(source + "/jobs").json()
    assert {row["file_id"] for row in new} == old
    assert {row["name"] for row in new} == {"c.txt", "d.txt"}


def test_folder_requires_approval(client, monkeypatch):
    monkeypatch.setenv("KRYPTON_FOLDER_ROOT", "")
    assert client.get("/folders/preview?folder=.").status_code == 403


def drain():
    # Use the worker's real claim, extract and publication paths without
    # creating a new interpreter per file in large inventory checks.
    while ticket := worker.claim():
        worker.process(*ticket)


def test_US11_automatic(client, root, connect, pdf, monkeypatch):
    source = connect()
    assert not client.get(source + "/jobs").json()
    monkeypatch.setenv("KRYPTON_SCAN_SECONDS", "5")
    process = subprocess.Popen([sys.executable, "-m", "krypton.worker"])

    def wait_for(predicate):
        deadline = time.monotonic() + 25
        while not predicate():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(.1)

    def scans():
        with db.Session() as session:
            return list(session.scalars(select(db.Scan).order_by(db.Scan.created)))

    try:
        wait_for(lambda: len(scans()) >= 2)
        (root / "final2.pdf").write_bytes(pdf([""] * 6 + ["sliding window"]))
        wait_for(lambda: client.get("/units?exact=sliding%20window").json())
        hits = client.get("/units", params={"source_id": source.split("/")[-1],
                                           "exact": "sliding window"}).json()
        assert [(h["filename"], h["location"]["page"]) for h in hits] == [("final2.pdf", 7)]
        count = len(scans())
        wait_for(lambda: len(scans()) > count)
        assert scans()[-1].state == "complete" and scans()[-1].jobs == []
        assert len(client.get(source + "/jobs").json()) == 1
    finally:
        process.terminate()
        process.wait(timeout=10)
    for i in range(3):
        (root / f"note{i}.txt").write_text(str(i))
    assert len(client.post(source + "/sync").json()["jobs"]) == 3
    before = client.get(source + "/jobs").json()
    assert len(before) == 4
    root.rename(root.with_name("offline"))
    failure = client.post(source + "/sync").json()
    assert failure["state"] == "failed" and failure["error"]
    assert client.get(source + "/jobs").json() == before


def test_US13_inventory(client, root, connect, monkeypatch):
    for i in range(12):
        (root / f"{i}.txt").write_text(f"known {i}")
    source = connect()
    drain()
    before = client.get("/units?exact=known").json()
    assert len({h["file_id"] for h in before}) == 12
    inventory = client.get(source + "/jobs").json()

    def interrupted(path, **kwargs):
        if midway:
            yield path, [], [f"{i}.txt" for i in range(6)]
        kwargs["on_error"](PermissionError("listing failed"))

    for midway in (False, True):
        with monkeypatch.context() as patch:
            patch.setattr(root.__class__, "walk", interrupted)
            result = client.post(source + "/sync").json()
        assert result["state"] == "failed" and not result["jobs"]
        assert client.get(source + "/jobs").json() == inventory
        assert client.get("/units?exact=known").json() == before
        with db.Session() as session:
            assert not session.scalar(select(func.count()).select_from(db.File).where(db.File.removed))
    for path in root.glob("*.txt"):
        path.unlink()
    assert client.post(source + "/sync").json()["state"] == "complete"
    assert client.get("/units").json() == client.get(source + "/jobs").json() == []
    with db.Session() as session:
        assert session.scalar(select(func.count()).select_from(db.File).where(db.File.removed)) == 12


def test_partial_snapshot_failure(client, root, connect, monkeypatch):
    source = connect()
    for i in range(2):
        (root / f"{i}.txt").write_text(str(i))
    save = storage.save

    def fail_second(key, data):
        if list(db.STORAGE.glob("*")):
            raise OSError("no space")
        save(key, data)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "save", fail_second)
        assert client.post(source + "/sync").json()["state"] == "failed"
    assert not list(db.STORAGE.glob("*"))
    assert client.get(source + "/jobs").json() == []
    assert len(client.post(source + "/sync").json()["jobs"]) == 2


def test_US12_US43_reuse(client, root, connect):
    path = root / "notes.txt"
    path.write_bytes(b"first")
    source = connect()
    drain()
    stamp = path.stat().st_mtime_ns
    path.write_bytes(b"other")
    os.utime(path, ns=(stamp, stamp))
    assert path.stat().st_mtime_ns == stamp
    assert len(client.post(source + "/sync").json()["jobs"]) == 1
    assert not client.get("/units").json()
    drain()
    hit, = client.get("/units").json()
    assert hit["content"] == "other"
    ref = f"/units/{hit['unit_id']}?version_id={hit['version_id']}"
    path.rename(root / "renamed.txt")
    assert not client.post(source + "/sync").json()["jobs"]
    assert client.get("/units").json() == [{**hit, "filename": "renamed.txt"}]
    path.write_text("replacement")
    assert len(client.post(source + "/sync").json()["jobs"]) == 1
    drain()
    assert client.get(ref).json() == {**hit, "filename": "renamed.txt"}
    fresh, = client.get("/units?exact=replacement").json()
    assert fresh["file_id"] != hit["file_id"]


def test_US43_ambiguous_links(client, root, connect):
    path = root / "one.txt"
    path.write_text("shared")
    other = root / "two.txt"
    other.hardlink_to(path)
    source = connect()
    original = {row["file_id"] for row in client.get(source + "/jobs").json()}
    path.rename(root / "a.txt")
    other.rename(root / "b.txt")
    assert len(client.post(source + "/sync").json()["jobs"]) == 2
    assert original.isdisjoint(row["file_id"] for row in client.get(source + "/jobs").json())


def test_US12_US13_late_publication(client, root, connect):
    path = root / "queued.txt"
    path.write_text("initial")
    source = connect()
    for action in ("replace", "delete"):
        ticket = worker.claim()
        if action == "replace":
            path.write_text("revision")
        else:
            path.unlink()
        assert client.post(source + "/sync").json()["state"] == "complete"
        assert not worker.finish(*ticket, [{"content": "stale", "location": {}}])
        with db.Session() as session:
            assert session.scalar(select(func.count()).select_from(db.Unit)) == 0
        assert not client.get("/units").json()


def test_US41_paused_add(client, root, connect):
    (root / "old.txt").write_text("existing")
    source = connect()
    client.patch(source + "/monitor", json={"paused": True})
    (root / "new.txt").write_text("new")
    sync.scheduled()
    assert [j["name"] for j in client.get(source + "/jobs").json()] == ["old.txt"]
    client.patch(source + "/monitor", json={"paused": False})
    sync.scheduled()
    sync.scheduled()
    assert sorted(j["name"] for j in client.get(source + "/jobs").json()) == ["new.txt", "old.txt"]


def test_US40_nested_and_escape(client, root, tmp_path):
    nested = root / "Course" / "Drafts"
    nested.mkdir(parents=True)
    (nested / "private.txt").write_text("private")
    (root / "Course" / "public.txt").write_text("public")
    outside = tmp_path / "external"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside")
    link = root / "escape"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    assert client.get("/folders/preview?folder=escape").status_code == 403
    for bad in ("../external", ".. /external", "C:folder", "//server/share"):
        assert client.get("/folders/preview", params={"folder": bad}).status_code == 422
    result = client.get("/folders/preview", params={"folder": ".", "exclusions": "Course/Drafts"})
    assert result.json()["candidates"] == ["Course/public.txt"]
    invalid = {"name": "Bad", "folder": ".", "exclusions": ["../external"]}
    assert client.post("/folders", json=invalid).status_code == 422
    assert not client.get("/sources").json()


@pytest.mark.parametrize("action", ["pause", "disconnect"])
def test_US42_scan_control_race(client, root, connect, action):
    source = connect()
    (root / "discovered.txt").write_text("first")
    scanning, competing, release = Event(), Event(), Event()

    def barrier(connection, cursor, statement, *args):
        if "INSERT INTO scans" in statement and not scanning.is_set():
            scanning.set()
            assert release.wait(10)
        elif scanning.is_set() and "FOR UPDATE" in statement and "FROM sources" in statement:
            competing.set()

    event.listen(db.engine, "before_cursor_execute", barrier)
    try:
        with ThreadPoolExecutor(2) as pool:
            scheduled = pool.submit(sync.scheduled)
            try:
                assert scanning.wait(5)
                assert client.post(source + "/sync").json() == {"state": "scanning"}
                if action == "pause":
                    control = pool.submit(client.patch, source + "/monitor", json={"paused": True})
                else:
                    control = pool.submit(client.delete, source + "/monitor?confirm=true")
                assert competing.wait(5)
                assert not control.done()
            finally:
                release.set()
            scheduled.result(10)
            assert control.result(10).is_success
    finally:
        event.remove(db.engine, "before_cursor_execute", barrier)
    (root / "later.txt").write_text("second")
    sync.scheduled()
    with db.Session() as session:
        assert session.query(db.Scan).count() == 2
        assert session.query(db.Job).count() == 1
    if action == "pause":
        assert client.post(source + "/sync").json()["state"] == "paused"
    else:
        assert client.post(source + "/sync").status_code == 404
