import os
import subprocess
import sys
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from krypton import db
from krypton.api import app


@pytest.fixture(scope="session", autouse=True)
def database():
    schema = "test_" + uuid4().hex
    original = db.engine
    with original.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {schema}"))
    options = f"-csearch_path={schema}"
    db.engine = create_engine(db.url, connect_args={"options": options})
    db.Session = sessionmaker(db.engine, expire_on_commit=False)
    previous = os.environ.get("PGOPTIONS")
    os.environ["PGOPTIONS"] = options
    try:
        command.upgrade(Config("alembic.ini"), "head")
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as root:
            subprocess.run([sys.executable, "-c", """
from krypton import db, worker, api
from sqlalchemy import text
from pathlib import Path
import sys
with db.engine.connect() as conn:
    assert conn.scalar(text("SELECT current_schema()")) == sys.argv[1]
    assert db.STORAGE == Path(sys.argv[2]).resolve()
""", schema, root], env=dict(os.environ, KRYPTON_STORAGE=root), check=True, timeout=20)
        yield schema
    finally:
        db.engine.dispose()
        db.engine = original
        db.Session = sessionmaker(original, expire_on_commit=False)
        if previous is None:
            os.environ.pop("PGOPTIONS", None)
        else:
            os.environ["PGOPTIONS"] = previous
        with original.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))


@pytest.fixture(autouse=True)
def isolated(database, monkeypatch, tmp_path):
    monkeypatch.setenv("KRYPTON_FOLDER_ROOT", "")
    monkeypatch.setattr(db, "STORAGE", tmp_path / "storage")
    monkeypatch.setenv("KRYPTON_STORAGE", str(db.STORAGE))
    monkeypatch.setenv("KRYPTON_TOKEN", uuid4().hex)
    if not database.startswith("test_") or os.environ["PGOPTIONS"] != "-csearch_path=" + database:
        raise RuntimeError("Unsafe subprocess search path")
    with db.engine.begin() as connection:
        if connection.scalar(text("SHOW search_path")) != database or (
            connection.scalar(text("SELECT current_schema()")) != database
        ):
            raise RuntimeError("Refusing to truncate outside the disposable schema")
        tables = ", ".join(table.name for table in db.Base.metadata.tables.values())
        connection.execute(text(f"TRUNCATE {tables}"))


@pytest.fixture
def client():
    with TestClient(app, headers={"Authorization": "Bearer " + db.setting("KRYPTON_TOKEN")}) as api:
        yield api


@pytest.fixture
def source(client):
    return client.post("/sources", json={"name": "Course A"}).json()["id"]


@pytest.fixture
def upload(client, source):
    def send(name, data, owner=source):
        response = client.put(f"/sources/{owner}/files", params={"name": name}, content=data)
        assert response.status_code == 202, response.text
        return response.json()
    return send


@pytest.fixture
def pdf():
    import pymupdf

    def make(pages, **options):
        with pymupdf.open() as doc:
            for value in pages:
                doc.new_page().insert_text((72, 72), value)
            return doc.tobytes(**options)
    return make
