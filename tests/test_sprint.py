import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright

from krypton import db, worker
from krypton.api import app


@pytest.fixture
def live():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(5)


def test_US33_US34_labels(client, upload):
    networks = client.post("/sources", json={"name": "Networks"}).json()["id"]
    assert client.post("/sources", json={"name": "  "}).status_code == 422
    assert len(client.get("/sources").json()) == 2
    upload("notes.txt", b"protocol", networks)
    worker.run_once()
    hit = client.get("/units").json()[0]
    ref = f"/units/{hit['unit_id']}?version_id={hit['version_id']}"
    assert client.patch("/sources/" + networks, json={"name": "Course A"}).status_code == 409
    assert client.get(ref).json()["source"] == "Networks"
    assert client.patch("/sources/" + networks, json={"name": "Networks II"}).status_code == 200
    assert client.get(ref).json()["source"] == "Networks II"


def test_US35_US36_preview(live, client, source, tmp_path, pdf):
    doc = tmp_path / "notes.pdf"
    note = tmp_path / "notes.txt"
    doc.write_bytes(sized_pdf(pdf, 2_000_000))
    note.write_bytes(b"notes".ljust(3000000, b" "))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page()
        page.goto(live)
        page.fill("#token", db.setting("KRYPTON_TOKEN"))
        page.click("#login button")
        page.set_input_files("#files", [doc, note])
        expect(page.locator("#total")).to_have_text("5000000 bytes total")
        expect(page.locator("#preview")).to_contain_text("notes.pdf")
        expect(page.locator("#preview")).to_contain_text("notes.txt")
        assert client.get(f"/sources/{source}/jobs").json() == []
        page.locator("#preview button").first.click()
        page.click("#submit")
        expect(page.locator("#receipt")).to_contain_text("notes.txt · accepted")
        assert [item["name"] for item in client.get(f"/sources/{source}/jobs").json()] == ["notes.txt"]
        doc.write_bytes(sized_pdf(pdf, 11 * 1024**2))
        page.set_input_files("#files", doc)
        expect(page.locator("#preview")).to_contain_text("notes.pdf")
        expect(page.locator("#submit")).to_be_disabled()
        expect(page.locator("#limit")).to_contain_text(str(db.LIMIT))
        browser.close()


def sized_pdf(pdf, size):
    # Preserve xref offsets and the end marker at the physical end of the file.
    data = pdf(["boundary"])
    pos = data.rindex(b"startxref")
    return data[:pos].ljust(size - len(data[pos:]), b" ") + data[pos:]


def test_US36_limit(client, source, upload, pdf):
    assert db.LIMIT == 10 * 1024**2
    data = sized_pdf(pdf, db.LIMIT)
    assert upload("boundary.pdf", data)["job_id"]
    assert worker.run_once()
    assert client.get("/units?exact=boundary").json()[0]["location"]["page"] == 1
    path = f"/sources/{source}/files?name=large.pdf"
    assert client.put(path, content=data + b" ").status_code == 413
    result = client.put(path, content=sized_pdf(pdf, 11 * 1024**2))
    assert result.status_code == 413


def test_US37_receipts(client, source):
    path = f"/sources/{source}/batches"
    batch = client.post(path, json={"names": ["a.txt", "b.txt", "c.txt", "bad.exe"]}).json()
    for entry in batch["files"]:
        client.put("/uploads/" + entry["id"], content=entry["name"].encode())
    first = client.get("/batches/" + batch["id"]).json()
    other = client.post(path, json={"names": ["other.txt"]}).json()
    assert client.put("/uploads/" + other["files"][0]["id"], content=b"other").json()["job_id"]
    assert client.get("/batches/" + batch["id"]).json() == first
    receipt = client.get("/batches/" + batch["id"]).json()["files"]
    assert {r["name"] for r in receipt} == {"a.txt", "b.txt", "c.txt", "bad.exe"}
    assert sorted(r["status"] for r in receipt) == ["accepted"] * 3 + ["rejected"]
    assert len(receipt) == 4
    assert sum(bool(r["job_id"]) for r in receipt) == 3
    assert [r["name"] for r in receipt if r["error"]] == ["bad.exe"]


def test_US38_cancel(live, client, source, pdf):
    batch = client.post(f"/sources/{source}/batches", json={"names": ["a.pdf", "b.txt"]}).json()
    first, second = ["/uploads/" + r["id"] for r in batch["files"]]
    started, resume = threading.Event(), threading.Event()
    data = pdf(["test"])
    def partial():
        yield data[:len(data)//2]
        started.set()
        assert resume.wait(10)
        yield data[len(data)//2:]
    headers = {"Authorization": "Bearer " + db.setting("KRYPTON_TOKEN")}
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(httpx.put, live + first, content=partial(), headers=headers, trust_env=False)
        assert started.wait(5)
        assert client.post(first + "/cancel").json()["status"] == "cancelled"
        assert client.put(second, content=b"other").json()["job_id"]
        resume.set()
        assert future.result().json()["status"] == "cancelled"
    assert len(list(db.STORAGE.iterdir())) == 1
    assert len(client.get(f"/sources/{source}/jobs").json()) == 1


def test_US45_US46_US47_text(client, upload, pdf):
    text = "café தமிழ்"
    upload("good.txt", text.encode())
    invalid = upload("invalid.txt", b"\xff")
    empty = upload("empty.txt", b"  \r\n")
    upload("blank.pdf", pdf(["", "only second"]))
    words = ["word" + str(i) for i in range(240)]
    paragraphs = [" ".join(words[:70]), " ".join(words[70:140]), " ".join(words)]
    original = "\n\n".join(paragraphs)
    upload("long.txt", original.encode())
    while worker.run_once():
        pass
    for item, reason in [(invalid, "UTF-8"), (empty, "No content")]:
        assert reason in client.get("/jobs/" + item["job_id"]).json()["error"]
    results = client.get("/units").json()
    assert text in [r["content"] for r in results]
    assert [r["location"]["page"] for r in results if r["type"] == "pdf"] == [2]
    chunks = [r for r in results if r["filename"] == "long.txt"]
    assert [len(r["content"].split()) for r in chunks] == [70, 70, 100, 100, 40]
    assert " ".join(r["content"] for r in chunks).split() == words[:140] + words
    for r in chunks:
        loc = r["location"]
        assert original[loc["start"]:loc["end"]] == r["content"]


def test_US48_locked(client, upload, pdf):
    item = upload("locked.pdf", pdf(["secret"], encryption=5, user_pw="test-password"))
    worker.run_once()
    key = "/jobs/" + item["job_id"]
    assert "Locked" in client.get(key).json()["error"]
    assert not client.get("/units").json()
    result = client.put(key + "/replacement", content=pdf(["unlocked"])).json()
    assert result["file_id"] == item["file_id"]
    worker.run_once()
    assert [r["content"] for r in client.get("/units").json()] == ["unlocked"]


def test_US49_US50_queue(client, upload):
    a, b, c = [upload(f"{i}.txt", i.encode())["job_id"] for i in "abc"]
    assert client.post(f"/jobs/{c}/cancel").json()["state"] == "cancelled"
    client.post(f"/jobs/{b}/urgent")
    first = worker.claim()
    assert str(first[0]) == b
    client.post(f"/jobs/{a}/urgent")
    assert client.get(f"/jobs/{b}").json()["state"] == "processing"
    worker.process(*first)
    assert client.post(f"/jobs/{b}/cancel").json()["state"] == "ready"
    assert worker.run_once()
    assert not worker.run_once()
    assert {r["content"] for r in client.get("/units").json()} == {"a", "b"}

def test_search_passages_and_states(live, upload, pdf):
    upload("notes.txt", b"Section 2\n<em>sliding window</em>")
    upload("final.pdf", pdf([""] * 6 + ["sliding window"]))
    while worker.run_once():
        pass

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page()
        page.goto(live)
        page.fill("#token", db.setting("KRYPTON_TOKEN"))
        page.click("#login button")
        query = page.locator("#query")
        status = page.locator("#search-status")
        results = page.locator("#results")

        query.fill("sliding window")
        query.press("Enter")
        expect(results.locator("li")).to_have_count(2)
        expect(results).to_contain_text("final.pdf · Page 7")
        expect(results).to_contain_text("notes.txt · Section 2")
        expect(results).to_contain_text("<em>sliding window</em>")
        expect(results.locator("em")).to_have_count(0)

        query.fill("absent phrase")
        page.click("#search button")
        expect(status).to_contain_text("No matching passages")
        expect(results.locator("li")).to_have_count(0)

        page.route("**/units?*", lambda route: route.fulfill(
            status=503, json={"detail": "Service unavailable"}
        ))
        query.press("Enter")
        expect(status).to_have_text("Search failed. Service unavailable")
        browser.close()
