"""Local ingestion API and development-only retrieval adapter."""
import secrets
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from sqlalchemy import select

from . import db, service, storage
from .db import File, Job, Source, Unit, Version


def authorize(credentials: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False))):
    expected = db.setting("KRYPTON_TOKEN")
    if not expected or not credentials or not secrets.compare_digest(
        expected.encode(), credentials.credentials.encode()
    ):
        raise HTTPException(401, "Authorization required")


app = FastAPI(title="Krypton ingestion", dependencies=[Depends(authorize)])


class SourceInput(BaseModel):
    name: str


@app.post("/sources", status_code=201)
def create(body: SourceInput):
    item = service.create_source(body.name)
    return {"id": item.id, "name": item.name}


@app.get("/sources")
def sources():
    with db.Session() as session:
        rows = session.scalars(select(Source).where(Source.workspace == db.WORKSPACE, Source.connected))
        return [{"id": item.id, "name": item.name} for item in rows]


@app.put("/sources/{source_id}/files", status_code=202)
async def upload(source_id: UUID, request: Request, name: str = Query(max_length=255)):
    """Send one file as an application/octet-stream body."""
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > db.LIMIT:
            raise HTTPException(413, f"File exceeds {db.LIMIT} bytes")
        data.extend(chunk)
    with db.Session.begin() as session:
        item = service.source(session, source_id, lock=True)
        if item.folder:
            raise HTTPException(409, "Use folder synchronization for this source")
        try:
            return service.submit(session, item, name, bytes(data))
        except storage.InvalidFile as exc:
            raise HTTPException(422, str(exc)) from None


@app.get("/sources/{source_id}/jobs")
def inventory(source_id: UUID):
    with db.Session() as session:
        service.source(session, source_id)
        rows = session.execute(service.jobs().where(Source.id == source_id).order_by(Job.created))
        return [service.job_status(row) for row in rows]


@app.get("/jobs/{job_id}")
def status(job_id: UUID):
    with db.Session() as session:
        row = session.execute(service.jobs().where(Job.id == job_id)).first()
        if not row:
            raise HTTPException(404, "Job unavailable")
        return service.job_status(row)


@app.post("/jobs/{job_id}/retry")
def retry(job_id: UUID):
    return service.control(job_id, "retry")


@app.get("/units")
def units(source_id: UUID | None = None, exact: str | None = Query(None, min_length=1, max_length=500)):
    """Development adapter for published units. No ranking or semantic retrieval."""
    query = service.published()
    if source_id:
        query = query.where(Source.id == source_id)
    if exact:
        query = query.where(Unit.content.contains(exact, autoescape=True))
    with db.Session() as session:
        return [service.passage(row) for row in session.execute(
            query.order_by(Version.id, Unit.ordinal).limit(100)
        )]


@app.get("/units/{unit_id}")
def resolve(unit_id: UUID, version_id: UUID):
    with db.Session() as session:
        row = session.execute(service.published().where(
            Unit.id == unit_id, Version.id == version_id
        )).first()
        if not row:
            raise HTTPException(404, "Source or version unavailable")
        return service.passage(row)
