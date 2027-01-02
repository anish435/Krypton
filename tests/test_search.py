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
