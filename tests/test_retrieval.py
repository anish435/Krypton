"""Search dependencies and deleted file visibility on the real PostgreSQL inventory."""
from uuid import uuid4

import numpy as np
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from krypton import db, semantic, worker


def test_US10_paraphrase(client, upload):
    passages = [
        "The sender limits unconfirmed packets",
        "Honeybees pollinate spring blossoms",
        "Limestone caves form underground",
        "The orchestra rehearses symphonies",
        "Tomatoes need sunlight",
        "Avalanches cover mountain slopes",
        "Comets orbit the sun",
        "Paintings decorate museum walls",
        "Migratory birds fly south",
        "Bakers knead dough",
        "Sculptors carve marble",
        "Ceramic glazes melt in kilns",
        "Sharks breathe through gills",
        "Pianists practice scales",
        "Wild horses graze on grass",
        "Woodpeckers nest in trees",
        "Copper conducts electricity",
        "Coral reefs shelter fish",
        "Dancers perform ballet",
        "Volcanoes release ash",
    ]
    question = "How much data can travel before a receipt arrives?"
    upload("labelled.txt", "\n".join(passages).encode())
    assert worker.run_once()
    assert not client.get("/units", params={"exact": question}).json()
    result = client.get("/units", params={"semantic": question, "limit": 5})
    assert result.status_code == 200
    assert passages[0] in [row["content"] for row in result.json()]
    print("Labelled rank", [row["content"] for row in result.json()].index(passages[0]) + 1)


def test_US10_offline(client, upload, pdf, tmp_path, monkeypatch):
    monkeypatch.setenv("KRYPTON_EMBEDDINGS", str(tmp_path))
    upload("final2.pdf", pdf(["sliding window"]))
    worker.run_once()
    assert client.get("/units?semantic=sliding%20window").status_code == 503
    assert client.get("/units?exact=sliding%20window").json()[0]["type"] == "pdf"
    for query in ("exact=%20", "semantic=%20", "exact=a&semantic=b"):
        assert client.get("/units?" + query).status_code == 422


def test_US13_visibility(client, tmp_path, monkeypatch):
    root = tmp_path / "approved"
    root.mkdir()
    monkeypatch.setenv("KRYPTON_FOLDER_ROOT", str(root))
    for name in ["one", "two"]:
        (root / f"{name}.txt").write_text("sliding window")
    source = client.post("/folders", json={"folder": ".", "name": "Test"}).json()["id"]
    for _ in range(2):
        worker.process(*worker.claim())
    original = {r["filename"]: r for r in client.get("/units").json()}
    victim, survivor = original["one.txt"], original["two.txt"]
    ref = f"/units/{victim['unit_id']}?version_id={victim['version_id']}"
    paths = ["/units?exact=sliding%20window", "/units?semantic=sliding%20window", ref]
    for path in paths:
        assert client.get(path, headers={"Authorization": "Bearer invalid"}).status_code == 401
        assert client.get(path).headers["cache-control"] == "private, no-store"
    with monkeypatch.context() as patch:
        patch.setattr(db, "WORKSPACE", uuid4())
        assert client.get(ref).status_code == 404
        for path in paths[:2]:
            assert client.get(path).json() == []

    # Let the real model score both units, then delete before the final visibility check.
    encode = semantic.embed

    def delayed(texts, *args):
        vectors = encode(texts, *args)
        if len(texts) == 2:
            (root / "one.txt").unlink()
            assert client.post(f"/sources/{source}/sync").json()["state"] == "complete"
        return vectors

    with monkeypatch.context() as patch:
        patch.setattr(semantic, "embed", delayed)
        assert [r["file_id"] for r in client.get(paths[1]).json()] == [survivor["file_id"]]
    with db.Session() as session:
        assert len(list(session.scalars(select(db.Unit)))) == 2
    assert client.get(ref).status_code == 404
    for path in paths[:2]:
        assert [r["file_id"] for r in client.get(path).json()] == [survivor["file_id"]]


def test_embedding_normalization():
    from pathlib import Path
    model = semantic.load_model(Path(db.setting("KRYPTON_EMBEDDINGS")))
    vectors = semantic.embed(["sliding window", "sliding window", "passage"], *model)
    np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), 1, atol=1e-5)
    np.testing.assert_allclose(vectors[0], vectors[1])
    assert not np.allclose(vectors[0], vectors[2])


def test_semantic_disabled(monkeypatch):
    monkeypatch.setenv("KRYPTON_EMBEDDINGS", "")
    with pytest.raises(HTTPException) as error:
        semantic.rank(None, None, "test", 0, 5)
    assert error.value.status_code == 503
