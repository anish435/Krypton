"""Queue invariants across competing requests and worker attempts."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID

from sqlalchemy import func, select

from krypton import db, worker


def operate(client, key, operation):
    response = client.post(f"/jobs/{key}/{operation}")
    assert response.status_code == 200
    return response.json()


def test_US49_claim_race(client, upload):
    key = upload("race.txt", b"race")["job_id"]
    barrier = Barrier(2, timeout=5)

    def claim():
        barrier.wait()
        return worker.claim()

    with ThreadPoolExecutor(2) as pool:
        future = pool.submit(claim)
        barrier.wait()
        result = operate(client, key, "cancel")
        ticket = future.result(10)
    if ticket:
        assert result["state"] == "processing"
        worker.process(*ticket)
        result = operate(client, key, "cancel")
        assert result["state"] == "ready" and result["message"] == "Job already finished"
    else:
        assert result["state"] == "cancelled"
    assert worker.claim() is None
    with db.Session() as session:
        assert session.query(db.Attempt).count() == session.query(db.Unit).count() == int(bool(ticket))
    assert len(list(db.STORAGE.iterdir())) == 1


def test_US50_running(client, upload):
    first, second, last = [upload(name + ".txt", name.encode())["job_id"] for name in "ACB"]
    ticket = worker.claim()
    assert str(ticket[0]) == first
    barrier = Barrier(2, timeout=5)

    def promote():
        barrier.wait()
        return operate(client, last, "urgent")

    with ThreadPoolExecutor(2) as pool:
        pending = [pool.submit(promote) for _ in range(2)]
        assert all(f.result(10)["urgent"] for f in pending)
    with db.Session() as session:
        job = session.get(db.Job, ticket[0])
        assert job.attempt_id == ticket[1] and job.state == "processing"
        assert session.query(db.Attempt).count() == 1
    worker.process(*ticket)
    priority = worker.claim()
    assert str(priority[0]) == last
    worker.process(*priority)
    ticket = worker.claim()
    assert str(ticket[0]) == second
    worker.process(*ticket)
    assert worker.claim() is None
    assert len(client.get("/units").json()) == 3
    assert len(list(db.STORAGE.iterdir())) == 3


def test_stale_publication(client, upload):
    key = upload("lease.txt", b"live")["job_id"]
    old = worker.claim()
    with db.Session.begin() as session:
        session.get(db.Job, old[0]).lease = session.scalar(select(func.now()))
    new = worker.claim()
    assert new[0] == old[0] == UUID(key) and new[1] != old[1]
    barrier = Barrier(2, timeout=5)

    def late():
        barrier.wait()
        return worker.finish(*old, [{"content": "stale", "location": {}}])

    with ThreadPoolExecutor(2) as pool:
        future = pool.submit(late)
        barrier.wait()
        worker.process(*new)
        assert not future.result(10)
    with db.Session() as session:
        assert sorted(a.state for a in session.query(db.Attempt)) == ["expired", "ready"]
        assert session.query(db.Unit).count() == 1
    assert [h["content"] for h in client.get("/units").json()] == ["live"]
    assert len(list(db.STORAGE.iterdir())) == 1


def test_E2_queue_model(client, upload):
    import random
    from collections import Counter

    rng = random.Random(50217)
    jobs, expected, attempts = {}, {}, Counter()
    counts = Counter()
    running = None
    for step in range(120):
        choices = ["add"]
        waiting = [k for k, state in jobs.items() if state == "queued"]
        failed = [k for k, state in jobs.items() if state == "failed"]
        if waiting:
            choices += ["cancel", "urgent"]
            if not running:
                choices += ["claim"] * 3
        if running:
            choices += ["fail", "finish"]
        if failed:
            choices += ["retry", "replace"]
        action = rng.choice(choices)
        counts[action] += 1
        if action == "add":
            content = f"passage-{step}"
            key = upload(f"file-{step}.txt", content.encode())["job_id"]
            jobs[key] = "queued"
            expected[key] = content
        elif action in ("cancel", "urgent"):
            key = rng.choice(waiting)
            result = operate(client, key, action)
            if action == "cancel":
                jobs[key] = "cancelled"
            else:
                assert result["urgent"]
        elif action == "claim":
            running = worker.claim()
            key = str(running[0])
            assert key in waiting
            jobs[key] = "processing"
            attempts[key] += 1
        elif action in ("fail", "finish"):
            key = str(running[0])
            if action == "fail":
                assert not worker.finish(*running, [], error="Injected fault")
                jobs[key] = "failed"
            else:
                worker.process(*running)
                jobs[key] = "ready"
            running = None
        elif action == "retry":
            key = rng.choice(failed)
            assert operate(client, key, "retry")["state"] == "queued"
            jobs[key] = "queued"
        elif action == "replace":
            old = rng.choice(failed)
            content = f"replacement-{step}"
            result = client.put(f"/jobs/{old}/replacement", content=content.encode()).json()
            jobs[old] = "superseded"
            jobs[result["job_id"]] = "queued"
            expected[result["job_id"]] = content
        with db.Session() as session:
            actual = {str(j.id): j.state for j in session.query(db.Job)}
            assert actual == {k: ("failed" if v == "superseded" else v)
                              for k, v in jobs.items()}, (step, action)
            assert Counter(str(a.job_id) for a in session.query(db.Attempt)) == attempts
        assert len(list(db.STORAGE.iterdir())) == len(jobs)
        live = [expected[k] for k, state in jobs.items() if state == "ready"]
        assert sorted(h["content"] for h in client.get("/units").json()) == sorted(live)
        for key, state in jobs.items():
            if state == "superseded":
                assert client.get("/jobs/" + key).status_code == 404
    assert set(counts) == {"add", "cancel", "urgent", "claim", "fail", "finish", "retry", "replace"}
    print("50217", dict(counts), "jobs", len(jobs), "attempts", sum(attempts.values()))
