"""E1 acceptance examples against the local ingestion API."""
from uuid import UUID

from sqlalchemy import select

from krypton import db, worker


def batch(client, source, files):
    response = client.post(f"/sources/{source}/batches", json={"names": list(files)})
    assert response.status_code == 201
    receipt = response.json()
    for item in receipt["files"]:
        result = client.put("/uploads/" + item["id"], content=files[item["name"]])
        assert result.status_code == 200
    return client.get("/batches/" + receipt["id"]).json()


def test_US01_mixed(client, source, pdf):
    pair = batch(client, source, {"notes.txt": b"notes", "final2.pdf": pdf(["protocol"])})
    ids = {UUID(item["job_id"]) for item in pair["files"]}
    assert len(ids) == 2
    jobs = client.get(f"/sources/{source}/jobs").json()
    assert {j["name"] for j in jobs} == {"notes.txt", "final2.pdf"}
    assert {UUID(j["job_id"]) for j in jobs} == ids
    mixed = batch(client, source, {"notes.txt": b"new", "unsupported.example": b"bad"})
    rows = {r["name"]: r for r in mixed["files"]}
    good, bad = rows["notes.txt"], rows["unsupported.example"]
    assert good["status"] == "accepted" and good["job_id"]
    assert bad["status"] == "rejected" and "format" in bad["error"] and not bad["job_id"]
    with db.Session() as session:
        assert set(session.scalars(select(db.Job.id))) == ids | {UUID(good["job_id"])}


def test_US33_US34_identity(client):
    networks, systems = [
        client.post("/sources", json={"name": name}).json()["id"]
        for name in ("Networks", "Systems")
    ]
    def names():
        return sorted(row["name"] for row in client.get("/sources").json())

    assert names() == ["Networks", "Systems"]
    blank = client.post("/sources", json={"name": "   "})
    assert blank.status_code == 422 and "name" in blank.json()["detail"]
    assert client.patch("/sources/" + systems, json={"name": "Networks"}).status_code == 409
    assert names() == ["Networks", "Systems"]
    batch(client, networks, {"notes.txt": b"protocol"})
    assert worker.run_once()
    hit = client.get("/units?exact=protocol").json()[0]
    ref = f"/units/{hit['unit_id']}?version_id={hit['version_id']}"
    assert client.patch("/sources/" + networks, json={"name": "Networks II"}).is_success
    assert client.get(ref).json() == {**hit, "source": "Networks II"}
