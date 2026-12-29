"""Exercise the API over loopback with a separate worker and real files."""
import socket
import subprocess
import sys
import threading
import time
from uuid import uuid4

import httpx
import pymupdf
import uvicorn

from krypton import db
from krypton.api import app


def main():
    token = db.setting("KRYPTON_TOKEN")
    if not token:
        raise SystemExit("Set KRYPTON_TOKEN first")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            with httpx.Client(base_url=url, trust_env=False,
                              headers={"Authorization": "Bearer " + token}) as client:
                demonstrate(client)
        finally:
            server.should_exit = True
            thread.join(5)


def demonstrate(client):
    name = "Demo " + uuid4().hex[:8]
    source = client.post("/sources", json={"name": name}).raise_for_status().json()["id"]
    with pymupdf.open() as pdf:
        for _ in range(7):
            page = pdf.new_page()
        page.insert_text((72, 72), "sliding window")
        files = {"notes.txt": b"Section 2\nsliding window", "final2.pdf": pdf.tobytes()}
    jobs = []
    for filename, data in files.items():
        response = client.put(f"/sources/{source}/files", params={"name": filename}, content=data)
        jobs.append(response.raise_for_status().json()["job_id"])
    print("Submitted", jobs)
    for key in jobs:
        print(client.get(f"/jobs/{key}").json()["state"])
    assert client.get("/units", params={"source_id": source}).json() == []
    for _ in jobs:
        subprocess.run([sys.executable, "-m", "krypton.worker", "--once"], check=True)
    for key in jobs:
        assert client.get(f"/jobs/{key}").json()["state"] == "ready"
    hits = client.get("/units", params={"source_id": source, "exact": "sliding window"}).json()
    assert len(hits) == 2
    for hit in hits:
        print("ready", hit["filename"], hit["content"], hit["location"])
        if hit["type"] == "pdf":
            assert hit["location"]["page"] == 7
        else:
            assert hit["location"]["section"] == "Section 2"


if __name__ == "__main__":
    main()
