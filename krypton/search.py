"""Search only the current published units. Legacy exact and semantic callers share this path."""
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_

from . import semantic, service
from .db import Source, Unit, Version

Mode = Literal["exact", "semantic"]
VIDEO = ("mp4", "mov")


class Options(BaseModel):
    mode: Mode | None = None
    q: str | None = Field(None, min_length=1, max_length=500)
    exact: str | None = Field(None, min_length=1, max_length=500)
    semantic: str | None = Field(None, min_length=1, max_length=500)
    source_id: UUID | None = None
    kind: str | None = None
    case_sensitive: bool | None = None
    offset: int = Field(0, ge=0)
    limit: int = Field(100, ge=1, le=500)

    def phrase(self):
        values = [v for v in (self.q, self.exact, self.semantic) if v is not None]
        if not values and self.mode is None and self.case_sensitive is None:
            return None, None
        if len(values) != 1 or not values[0].strip():
            raise HTTPException(422, "Supply one nonblank phrase")
        if self.mode and self.q is None:
            raise HTTPException(422, "Use q with mode")
        mode = self.mode or ("semantic" if self.semantic else "exact")
        if self.case_sensitive is not None and mode != "exact":
            raise HTTPException(422, "Case sensitivity applies to exact search")
        return mode, values[0]


def literal(column, phrase, sensitive):
    if sensitive is False:
        return column.icontains(phrase, autoescape=True)
    if sensitive is True:
        return column.contains(phrase, autoescape=True)
    transcript = Version.kind.in_(VIDEO)
    return or_(and_(transcript, column.icontains(phrase, autoescape=True)),
               and_(~transcript, column.contains(phrase, autoescape=True)))


def find(session, options):
    mode, phrase = options.phrase()
    query = service.published()
    if options.source_id:
        query = query.where(Source.id == options.source_id)
    if options.kind:
        query = query.where(Version.kind == options.kind)
    if mode == "semantic":
        return semantic.rank(session, query, phrase, options.offset, options.limit)
    if mode == "exact":
        query = query.where(literal(Unit.content, phrase, options.case_sensitive))
    rows = session.execute(query.order_by(Version.id, Unit.ordinal)
                           .offset(options.offset).limit(options.limit))
    return [service.passage(row) for row in rows]
