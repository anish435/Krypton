"""Loopback checks of the actual FastAPI page, API and worker processes."""
from contextlib import contextmanager
import socket
import subprocess
import sys
import time

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

from krypton import db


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
