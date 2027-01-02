"""Search only the current published units. Legacy exact and semantic callers share this path."""
import re
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import distinct_on

from . import db, ranking, semantic, service, visual
from .db import File, GlossaryEntry, Source, Unit, Version

Mode = Literal["exact", "semantic", "filename", "keywords", "proximity", "fuzzy", "speech", "image_text", "visual", "hybrid"]
IMAGES = ("png", "jpg", "jpeg")
VIDEO = ("mp4", "mov")


class Options(BaseModel):
    mode: Mode | None = None
    q: str | None = Field(None, min_length=1, max_length=500)
    exact: str | None = Field(None, min_length=1, max_length=500)
    semantic: str | None = Field(None, min_length=1, max_length=500)
    source_id: UUID | None = None
    kind: str | None = None
    case_sensitive: bool | None = None
    glossary: bool = False
    contextual: bool = False
    exclude: str | None = Field(None, min_length=1, max_length=500)
    gap: int | None = Field(None, ge=0, le=100)
    offset: int = Field(0, ge=0)
    limit: int = Field(100, ge=1, le=500)

    def phrase(self):
        values = [v for v in (self.q, self.exact, self.semantic) if v is not None]
        if not values and self.mode is None and self.case_sensitive is None and self.gap is None and self.exclude is None and not self.glossary and not self.contextual:
            return None, None
        if len(values) != 1 or not values[0].strip():
            raise HTTPException(422, "Supply one nonblank phrase")
        if self.mode and self.q is None:
            raise HTTPException(422, "Use q with mode")
        mode = self.mode or ("semantic" if self.semantic else "exact")
        if self.case_sensitive is not None and mode != "exact":
            raise HTTPException(422, "Case sensitivity applies to exact search")
        if self.contextual and mode != "hybrid":
            raise HTTPException(422, "Contextual ranking requires hybrid search")
        if self.glossary and mode != "exact":
            raise HTTPException(422, "Glossary requires exact search")
        if (mode == "proximity") != (self.gap is not None):
            raise HTTPException(422, "Specify gap only for proximity search")
        if self.exclude is not None and not self.exclude.strip():
            raise HTTPException(422, "Enter a nonblank exclusion")
        return mode, values[0]


def literal(column, phrase, sensitive):
    if sensitive is False:
        return column.icontains(phrase, autoescape=True)
    if sensitive is True:
        return column.contains(phrase, autoescape=True)
    transcript = Version.kind.in_(VIDEO)
    return or_(and_(transcript, column.icontains(phrase, autoescape=True)),
               and_(~transcript, column.contains(phrase, autoescape=True)))


def words(text):
    return re.findall(r"\w+(?:-\w+)*[+#]*", text.casefold())


def nearby(text, terms, gap):
    positions = {}
    for index, token in enumerate(words(text)):
        if token not in terms:
            continue
        other = terms[1] if token == terms[0] else terms[0]
        if other in positions and index - positions[other] - 1 <= gap:
            return True
        positions[token] = index
    return False


def match_rows(session, query, options, mode, phrase):
    """Evaluate passage-local predicates before applying offset and limit."""
    terms = words(phrase)
    if not terms or (mode == "proximity" and len(terms) != 2):
        raise HTTPException(422, "Enter keywords or exactly two proximity terms")
    rows = session.execute(query.order_by(Version.id, Unit.ordinal).execution_options(yield_per=128))
    results = []
    for row in rows:
        content = row[-1].content
        if mode == "keywords" and not set(terms).issubset(words(content)):
            continue
        if mode == "proximity" and not nearby(content, terms, options.gap):
            continue
        results.append({**service.passage(row), "match": mode})
        if len(results) == options.offset + options.limit:
            break
    return results[options.offset:]


def spelling(query, word):
    if word == query:
        return 1.0
    if len(query) >= 3 and word.startswith(query):
        return 0.8 + 0.1 * len(query) / len(word)
    if len(query) < 4 or abs(len(query) - len(word)) > 2:
        return 0.0
    # Bound the dynamic program to a two-edit band.
    previous = {i: i for i in range(min(2, len(word)) + 1)}
    for i, letter in enumerate(query, 1):
        row = {0: i} if i <= 2 else {}
        for j in range(max(1, i - 2), min(len(word), i + 2) + 1):
            row[j] = min(previous.get(j, 3) + 1, row.get(j - 1, 3) + 1,
                         previous.get(j - 1, 3) + (letter != word[j - 1]))
        if min(row.values()) > 2:
            return 0.0
        previous = row
    distance = previous.get(len(word), 3)
    if distance > 2 or distance / max(len(query), len(word)) > 0.25:
        return 0.0
    return 0.8 - distance / max(len(query), len(word))


def fuzzy_scores(candidates, phrase):
    terms = words(phrase)
    if not terms:
        raise HTTPException(422, "Enter at least one word")
    scores = {}
    for row in candidates:
        tokens = set(words(row.content))
        best = [max((spelling(term, token) for token in tokens), default=0) for term in terms]
        if all(best):
            scores[row.id] = sum(best) / len(best)
    return scores



def ranked(session, query, scores, options, mode):
    order = sorted(scores, key=lambda key: (-scores[key], key))
    ids = order[options.offset:options.offset + options.limit]
    current = {row[-1].id: service.passage(row) for row in session.execute(
        query.where(Unit.id.in_(ids))
    )}
    return [{**current[key], "score": scores[key], "match": mode} for key in ids if key in current]


def hybrid(session, query, options, phrase):
    text = query.where(~Version.kind.in_(IMAGES))
    exact = text.where(literal(Unit.content, phrase, None))
    methods = {"exact": {key: 1.0 for key in session.scalars(
        exact.with_only_columns(Unit.id, maintain_column_froms=True)
    )}}
    candidates = text.with_only_columns(Unit.id, Unit.content, maintain_column_froms=True)
    methods["fuzzy"] = fuzzy_scores(session.execute(candidates), phrase) if words(phrase) else {}
    notices = []
    try:
        methods["semantic"] = {key: score for score, key in semantic.scores_for(session, text, phrase)}
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        notices.append("Semantic search unavailable")
    if options.kind is None or options.kind in IMAGES + VIDEO:
        frames = query.where(Unit.artifact.is_not(None)).with_only_columns(Unit, maintain_column_froms=True)
        try:
            methods["visual"] = visual.scores(session.scalars(frames), phrase=phrase)
        except HTTPException as exc:
            if exc.status_code != 503:
                raise
            notices.append("Visual search unavailable")
    scores, evidence = ranking.combine(methods)
    if options.contextual and scores:
        units = session.scalars(query.where(Unit.id.in_(scores), ~Version.kind.in_(IMAGES))
                                .with_only_columns(Unit, maintain_column_froms=True))
        scores, warning = ranking.rerank(phrase, [u for u in units if u.content], scores)
        if warning:
            notices.append(warning)
    results = ranked(session, query, scores, options, "hybrid")
    for hit in results:
        hit["evidence"] = evidence[hit["unit_id"]]
    return {"hits": results, "notices": notices}


def find(session, options):
    mode, phrase = options.phrase()
    query = service.published()
    if options.source_id:
        query = query.where(Source.id == options.source_id)
    if options.kind:
        query = query.where(Version.kind == options.kind)
    if options.exclude:
        query = query.where(~Unit.content.icontains(options.exclude, autoescape=True))
    if mode == "hybrid":
        return hybrid(session, query, options, phrase)
    if mode == "visual":
        query = query.where(Unit.artifact.is_not(None))
        rows = session.scalars(query.with_only_columns(Unit, maintain_column_froms=True))
        return ranked(session, query, visual.scores(rows, phrase=phrase), options, mode)
    if mode in ("speech", "image_text"):
        types = VIDEO if mode == "speech" else IMAGES
        query = query.where(Version.kind.in_(types), Unit.content.icontains(phrase, autoescape=True))
    if mode in ("exact", "semantic", "keywords", "proximity", "fuzzy"):
        query = query.where(~Version.kind.in_(IMAGES))
    if mode in ("keywords", "proximity"):
        return match_rows(session, query, options, mode, phrase)
    if mode == "filename":
        query = query.where(File.name.icontains(phrase, autoescape=True))
        first = query.with_only_columns(Version.id, Unit.ordinal, maintain_column_froms=True)
        first = first.ext(distinct_on(Version.id)).order_by(Version.id, Unit.ordinal).subquery()
        query = query.join(first, and_(first.c.id == Version.id, first.c.ordinal == Unit.ordinal))
    if mode == "fuzzy":
        rows = session.execute(query.with_only_columns(Unit.id, Unit.content, maintain_column_froms=True)
                               .execution_options(yield_per=128))
        return ranked(session, query, fuzzy_scores(rows, phrase), options, mode)
    if mode == "semantic":
        return semantic.rank(session, query, phrase, options.offset, options.limit)
    expansions = {}
    if mode == "exact":
        direct = literal(Unit.content, phrase, options.case_sensitive)
        matches = [direct]
        if options.glossary:
            definitions = select(GlossaryEntry.source_id, GlossaryEntry.expansion).join(
                Source, Source.id == GlossaryEntry.source_id
            ).where(Source.workspace == db.WORKSPACE, Source.connected,
                    GlossaryEntry.term == phrase.strip().casefold())
            if options.source_id:
                definitions = definitions.where(Source.id == options.source_id)
            expansions = dict(session.execute(definitions).all())
            for source, term in expansions.items():
                matches.append(and_(Source.id == source, Unit.content.icontains(term, autoescape=True)))
        query = query.where(or_(*matches))
    rows = session.execute(query.order_by(Version.id, Unit.ordinal)
                           .offset(options.offset).limit(options.limit))
    results = []
    for row in rows:
        hit = service.passage(row)
        if options.q is not None:
            hit["match"] = mode
        term = expansions.get(hit["source_id"])
        if term and term.casefold() in hit["content"].casefold():
            hit.update(match="glossary", expansion=term)
        results.append(hit)
    return results


def reference(data, source_id, offset, limit):
    pixels = visual.pixels(data)
    options = Options(source_id=source_id, offset=offset, limit=limit)
    query = service.published().where(Version.kind.in_(IMAGES), Unit.artifact.is_not(None))
    if source_id:
        query = query.where(Source.id == source_id)
    with db.Session() as session:
        rows = session.scalars(query.with_only_columns(Unit, maintain_column_froms=True))
        return ranked(session, query, visual.scores(rows, reference=pixels), options, "reference")
