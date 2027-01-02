"""Loopback checks of the actual FastAPI page, API and worker processes."""
from contextlib import contextmanager
import socket
import subprocess
import sys
import time

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

from krypton import db, sync, worker


@pytest.fixture
def approved(tmp_path, monkeypatch):
    root = tmp_path / "approved"
    root.mkdir()
    monkeypatch.setenv("KRYPTON_FOLDER_ROOT", str(root))
    return root


@pytest.fixture
def address():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


@contextmanager
def server(address):
    process = subprocess.Popen([
        sys.executable, "-m", "uvicorn", "krypton.api:app", "--host", "127.0.0.1",
        "--port", address.split(":")[-1], "--log-level", "warning",
    ])
    try:
        headers = {"Authorization": "Bearer " + db.setting("KRYPTON_TOKEN")}
        with httpx.Client(base_url=address, headers=headers, trust_env=False, timeout=20) as api:
            deadline = time.monotonic() + 15
            while True:
                assert process.poll() is None and time.monotonic() < deadline
                try:
                    assert api.get("/settings").status_code == 200
                    break
                except httpx.ConnectError:
                    time.sleep(.05)
            yield api
    finally:
        process.terminate()
        process.wait(timeout=10)


@pytest.fixture
def page():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            yield browser.new_page()
        finally:
            browser.close()


def login(page, address):
    page.goto(address)
    page.fill("#token", db.setting("KRYPTON_TOKEN"))
    page.click("#login button")
    expect(page.locator("main")).to_be_visible()


def test_US39_dismiss(approved, address, page):
    for i in range(8):
        suffix = "txt" if i < 6 else "exe"
        (approved / f"{i}.{suffix}").write_text("notes")
    with server(address) as api:
        login(page, address)
        page.fill("#folder", ".")
        page.click("#inspect")
        expect(page.locator("#candidates li")).to_have_count(8)
        expect(page.locator("#candidates li").filter(has_text="Unsupported format")).to_have_count(2)
        page.click("#dismiss")
        expect(page.locator("#candidates li")).to_have_count(0)
        expect(page.locator("#connect")).to_be_disabled()
        assert api.get("/sources").json() == []
        with db.Session() as session:
            assert session.query(db.Job).count() == 0


def process_one():
    subprocess.run([sys.executable, "-m", "krypton.worker", "--once"], check=True, timeout=30)


def search(page, text):
    page.fill("#query", text)
    page.press("#query", "Enter")


def assert_modes(api, expected):
    for mode in ("exact", "semantic"):
        result = api.get("/units", params={mode: "sliding window"})
        assert result.status_code == 200
        assert {h["file_id"] for h in result.json()} == expected


def missing(page):
    page.click("#saved")
    expect(page.locator("#viewer")).to_contain_text("Source missing")
    expect(page.locator("#viewer strong, #viewer img, #viewer p")).to_have_count(0)
    expect(page.get_by_role("button", name="New search")).to_be_visible()


def test_US13_restart(approved, address, page):
    removed = approved / "delete.txt"
    removed.write_text("sliding window")
    (approved / "survive.txt").write_text("sliding window")
    with server(address) as api:
        source = api.post("/folders", json={"name": "Course A", "folder": "."}).json()["id"]
        process_one()
        process_one()
        by_name = {h["filename"]: h for h in api.get("/units").json()}
        gone, kept = by_name["delete.txt"], by_name["survive.txt"]
        assert gone["file_id"] != kept["file_id"]
        assert_modes(api, {kept["file_id"], gone["file_id"]})
        login(page, address)
        search(page, "sliding window")
        expect(page.locator("#results li")).to_have_count(2)
        page.locator("#results li").filter(has_text="delete.txt").get_by_text("Save").click()
        saved = page.evaluate("JSON.parse(localStorage.getItem('krypton.saved'))")
        assert saved == {key: gone[key] for key in ("version_id", "unit_id")}
        removed.unlink()
        assert api.post(f"/sources/{source}/sync").json()["state"] == "complete"
        assert_modes(api, {kept["file_id"]})
        missing(page)
        page.locator("#results li").filter(has_text="delete.txt").get_by_text("Open").click()
        expect(page.locator("#viewer")).to_contain_text("Source missing")
        page.locator("#results li").filter(has_text="survive.txt").get_by_text("Open").click()
        expect(page.locator("#viewer")).to_contain_text("survive.txt")
    process_one()
    with server(address) as api:
        assert_modes(api, {kept["file_id"]})
        page.reload()
        login(page, address)
        missing(page)
        removed.write_text("different material")
        assert len(api.post(f"/sources/{source}/sync").json()["jobs"]) == 1
        process_one()
        replacement, = api.get("/units?exact=different").json()
        assert replacement["file_id"] != gone["file_id"]
        missing(page)
        assert_modes(api, {kept["file_id"]})
        page.select_option("#mode", "semantic")
        search(page, "sliding window")
        expect(page.locator("#results li")).to_have_count(1)
        page.get_by_role("button", name="Open", exact=True).click()
        expect(page.locator("#viewer")).to_contain_text("survive.txt")


def test_US40_US41_US42_US44_controls(approved, address, page):
    public, private = approved / "Public", approved / "Drafts"
    public.mkdir()
    private.mkdir()
    (public / "a.txt").write_bytes(b"visible public")
    (private / "b.txt").write_bytes(b"visible draft")
    with server(address) as api:
        login(page, address)
        page.fill("#label", "Networks")
        page.fill("#folder", ".")
        page.fill("#omit", "Drafts")
        page.click("#inspect")
        expect(page.locator("#candidates li")).to_have_count(1)
        page.click("#connect")
        expect(page.locator("#jobs")).to_contain_text("Public/a.txt")
        source = "/sources/" + api.get("/sources").json()[0]["id"]
        assert [j["name"] for j in api.get(source + "/jobs").json()] == ["Public/a.txt"]
        process_one()
        page.click("#pause")
        expect(page.locator("#paused")).to_be_visible()
        page.fill("#exclude", "")
        with page.expect_response("**/monitor"):
            page.click("#apply")
        sync.scheduled()
        assert len(api.get(source + "/jobs").json()) == 1
        page.click("#pause")
        expect(page.locator("#paused")).to_be_hidden()
        page.click("#sync")
        expect(page.locator("#jobs")).to_contain_text("Drafts/b.txt")
        assert api.post(source + "/sync").json()["jobs"] == []
        process_one()
        search(page, "visible")
        expect(page.locator("#results li")).to_have_count(2)
        page.once("dialog", lambda dialog: dialog.dismiss())
        page.click("#disconnect")
        assert len(api.get("/units").json()) == 2
        assert len(api.get("/sources").json()) == 1
        page.once("dialog", lambda dialog: dialog.accept())
        page.click("#disconnect")
        expect(page.locator("#controls")).to_be_hidden()
        expect(page.locator("#results li")).to_have_count(0)
        assert api.get("/units").json() == api.get("/sources").json() == []
        with db.Session() as session:
            count = session.query(db.Scan).count()
        sync.scheduled()
        with db.Session() as session:
            assert session.query(db.Scan).count() == count
        assert (public / "a.txt").read_bytes() == b"visible public"
        assert (private / "b.txt").read_bytes() == b"visible draft"


def test_US33_US34_saved_label(address, page):
    with server(address) as api:
        login(page, address)
        for name in ("Systems", "Networks"):
            page.fill("#label", name)
            page.click("#create")
            expect(page.locator("#label")).to_have_value("")
        options = page.locator("#sources option")
        assert sorted(options.all_text_contents()) == ["Networks", "Systems"]
        page.fill("#label", "   ")
        page.click("#create")
        expect(page.locator("#message")).to_contain_text("Invalid source name")
        expect(options).to_have_count(2)
        page.select_option("#sources", label="Systems")
        page.fill("#label", "Networks")
        page.click("#rename")
        expect(page.locator("#message")).to_contain_text("already exists")
        assert sorted(options.all_text_contents()) == ["Networks", "Systems"]
        page.select_option("#sources", label="Networks")
        source = page.input_value("#sources")
        assert api.put(f"/sources/{source}/files?name=notes.txt", content=b"protocol").is_success
        process_one()
        search(page, "protocol")
        page.get_by_role("button", name="Save", exact=True).click()
        page.fill("#label", "Networks II")
        page.click("#rename")
        expect(page.locator("#label")).to_have_value("")
        page.click("#saved")
        expect(page.locator("#viewer")).to_contain_text("Networks II")
        expect(page.locator("#viewer")).to_contain_text("protocol")


def test_US02_progress(address, page, pdf):
    with server(address) as api:
        source = api.post("/sources", json={"name": "Course A"}).json()["id"]
        login(page, address)
        page.set_input_files("#files", {
            "name": "quartz.pdf", "mimeType": "application/pdf", "buffer": pdf(["quartz-428"]),
        })
        page.click("#submit")
        jobs = page.locator("#jobs li")
        expect(jobs).to_have_count(1)
        queued, = api.get(f"/sources/{source}/jobs").json()
        key = queued["job_id"]
        expect(jobs).to_contain_text("queued")
        expect(jobs).to_contain_text(key)
        ticket = worker.claim()
        assert str(ticket[0]) == key
        page.click("#refresh")
        expect(jobs).to_contain_text("processing")
        expect(jobs).to_contain_text(key)
        search(page, "quartz-428")
        expect(page.locator("#search-status")).to_contain_text("No matching passages")
        assert not api.get("/units?exact=quartz-428").json()
        worker.process(*ticket)
        failed = api.put(f"/sources/{source}/files?name=bad.pdf", content=b"%PDF-1.7\nbroken").json()
        process_one()
        page.reload()
        login(page, address)
        expect(jobs).to_have_count(2)
        expect(jobs.filter(has_text=key)).to_contain_text("ready")
        expect(jobs.filter(has_text=failed["job_id"])).to_contain_text("failed")
        search(page, "quartz-428")
        expect(page.locator("#results li")).to_have_count(1)
        expect(page.locator("#results")).to_contain_text("quartz.pdf")
        hit, = api.get("/units?exact=quartz-428").json()
        assert hit["content"] == "quartz-428" and hit["version_id"] == queued["version_id"]


def test_US08_exact_restart(address, page, pdf):
    with server(address) as api:
        a, b = [api.post("/sources", json={"name": name}).json()["id"]
                for name in ("Course A", "Course B")]
        data = pdf(["sliding window"])
        original = api.put(f"/sources/{a}/files?name=final2.pdf", content=data).json()
        for owner, text in ((a, b"protocol sliding window"), (b, b"protocol other")):
            api.put(f"/sources/{owner}/files?name=notes.txt", content=text).raise_for_status()
        api.put(f"/sources/{a}/files?name=sliding-window.txt", content=b"attendance").raise_for_status()
        for _ in range(4):
            worker.process(*worker.claim())
    with server(address) as api:
        login(page, address)
        page.set_input_files("#files", {"name": "duplicate.pdf", "mimeType": "application/pdf",
                                        "buffer": data})
        page.click("#submit")
        expect(page.locator("#receipt")).to_contain_text("duplicate.pdf · duplicate")
        expect(page.locator("#receipt")).to_contain_text(original["job_id"])
        search(page, "sliding window")
        results = page.locator("#results li")
        expect(results).to_have_count(2)
        for name in ("final2.pdf", "notes.txt"):
            expect(results.filter(has_text=name)).to_contain_text("sliding window")
        assert len(api.get("/units?exact=sliding%20window&kind=pdf").json()) == 1
        search(page, "protocol")
        expect(results).to_have_count(2)
        for name in ("Course A", "Course B"):
            expect(results.filter(has_text=name)).to_contain_text("notes.txt")
        assert len({r["file_id"] for r in api.get("/units?exact=protocol").json()}) == 2
        search(page, "nonexistent-term-771")
        expect(page.locator("#search-status")).to_contain_text("No matching passages")
        expect(page.locator("#query")).to_have_value("nonexistent-term-771")
        assert len(list(db.STORAGE.iterdir())) == 4


def test_US14_heading(address, page):
    from io import BytesIO
    from docx import Document

    doc = Document()
    doc.add_heading("First", 1)
    doc.add_paragraph("other")
    doc.add_heading("Second", 1)
    doc.add_paragraph("token rotation")
    data = BytesIO()
    doc.save(data)
    with server(address) as api:
        owner = api.post("/sources", json={"name": "Course A"}).json()["id"]
        path = f"/sources/{owner}/files"
        api.put(path, params={"name": "labs.docx"}, content=data.getvalue()).raise_for_status()
        process_one()
        login(page, address)
        search(page, "token rotation")
        page.get_by_role("button", name="Open", exact=True).click()
        viewer = page.locator("#viewer")
        expect(viewer).to_contain_text("labs.docx · Second · Course A")
        expect(viewer.locator("mark")).to_have_text("token rotation")
        assert api.get("/units?exact=token%20rotation").json()[0]["location"]["heading_path"] == ["Second"]


def test_US57_US59_search_controls(address, page):
    with server(address) as api:
        owner = api.post("/sources", json={"name": "Course A"}).json()["id"]
        for name, body in [("code.txt", b"Python code"), ("animal.txt", b"Python snake"),
                           ("lab-seven.txt", b"unrelated notes")]:
            api.put(f"/sources/{owner}/files", params={"name": name}, content=body).raise_for_status()
            worker.process(*worker.claim())
        login(page, address)
        page.locator("summary").click()
        page.fill("#exclude-term", "snake")
        search(page, "Python")
        rows = page.locator("#results li")
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text("Python code")
        page.click("#clear-term")
        expect(rows).to_have_count(2)
        expect(page.locator("#query")).to_have_value("Python")
        search(page, "lab-seven")
        expect(page.locator("#search-status")).to_contain_text("No matching passages")
        page.select_option("#mode", "filename")
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text("lab-seven.txt · Course A · Filename match")


def test_US10_switch(address, page, tmp_path, monkeypatch, pdf):
    monkeypatch.setenv("KRYPTON_EMBEDDINGS", str(tmp_path))
    with server(address) as api:
        owner = api.post("/sources", json={"name": "Course A"}).json()["id"]
        api.put(f"/sources/{owner}/files?name=final2.pdf", content=pdf(["sliding window"])).raise_for_status()
        process_one()
        login(page, address)
        page.select_option("#mode", "semantic")
        search(page, "sliding window")
        expect(page.locator("#search-status")).to_contain_text("Semantic search unavailable")
        page.click("#use-exact")
        expect(page.locator("#query")).to_have_value("sliding window")
        expect(page.locator("#results li")).to_have_count(1)
        expect(page.locator("#results")).to_contain_text("final2.pdf")


def test_US16_preview(address, page):
    from PIL import Image
    from io import BytesIO
    from uuid import uuid4

    image = BytesIO()
    Image.new("RGB", (900, 600), "red").save(image, "JPEG")
    with server(address) as api:
        owner = api.post("/sources", json={"name": "Course B"}).json()["id"]
        for name, data in [("008.jpg", image.getvalue()), ("bad.jpg", b"\xff\xd8\xffbad")]:
            result = api.put(f"/sources/{owner}/files", params={"name": name}, content=data).json()
            process_one()
        assert api.get("/jobs/" + result["job_id"]).json()["state"] == "failed"
        hit, = api.get("/units").json()
        url = f"/units/{hit['unit_id']}/original?version_id={hit['version_id']}"
        assert api.get(url).content == image.getvalue()
        assert api.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert api.get(url.split("?")[0], params={"version_id": str(uuid4())}).status_code == 404
        login(page, address)
        page.select_option("#mode", "filename")
        search(page, "008.jpg")
        page.get_by_role("button", name="Open", exact=True).click()
        viewer = page.locator("#viewer")
        expect(viewer).to_contain_text("008.jpg · Course B")
        expect(viewer.locator("img")).to_have_count(2)
        assert viewer.locator("img").evaluate_all(
            "async imgs => Promise.all(imgs.map(async i => {await i.decode(); return i.naturalWidth}))"
        ) == [768, 900]


def test_rapid_queries(address, page):
    with server(address) as api:
        source = api.post("/sources", json={"name": "Test"}).json()["id"]
        api.put(f"/sources/{source}/files?name=test.txt", content=b"first phrase\nsecond phrase").raise_for_status()
        worker.process(*worker.claim())
        login(page, address)
        delayed = []
        page.route("**/units?*q=first*", lambda route: delayed.append(route))
        page.route("**/units?*q=second*", lambda route: route.continue_())
        with page.expect_request("**/units?*q=first*"):
            search(page, "first")
        search(page, "second")
        expect(page.locator("#results li")).to_have_count(1)
        assert len(delayed) == 1
        delayed[0].continue_()
        expect(page.locator("#results")).to_contain_text("second phrase")
        expect(page.locator("#search-status")).to_contain_text("second")
        assert "first phrase" not in page.locator("#results").inner_text()
