"""Small local text retrieval path. Cache the model only, never search results."""
from functools import lru_cache
from itertools import batched
from pathlib import Path
from threading import Lock

import numpy as np
from fastapi import HTTPException

from . import db, service
from .db import Unit

_model_lock = Lock()


@lru_cache(maxsize=1)
def load_model(directory: Path):
    import onnxruntime as ort
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.log_severity_level = 3
    model = ort.InferenceSession(str(directory / "onnx/model.onnx"), options,
                                 providers=["CPUExecutionProvider"])
    return tokenizer, model


def embed(texts, tokenizer, model):
    tokens = tokenizer.encode_batch(texts, add_special_tokens=False)
    rows = [t.ids or [0] for t in tokens]
    vectors, = model.run(["embeddings"], {
        "input_ids": np.concatenate(rows).astype(np.int64),
        "offsets": np.cumsum([0] + [len(row) for row in rows[:-1]], dtype=np.int64),
    })
    lengths = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.maximum(lengths, 1e-12)


def encoder():
    configured = db.setting("KRYPTON_EMBEDDINGS")
    if not configured:
        raise HTTPException(503, "Semantic search unavailable. Choose Exact and retry.")
    directory = Path(configured)
    try:
        with _model_lock:
            tokenizer, model = load_model(directory)
        return tokenizer, model
    except Exception as exc:
        raise HTTPException(503, "Semantic search unavailable. Choose Exact and retry.") from exc


def scores_for(session, query, phrase):
    tokenizer, model = encoder()
    target = embed([phrase], tokenizer, model)[0]
    candidates = query.with_only_columns(Unit.id, Unit.content, maintain_column_froms=True)
    candidates = candidates.where(Unit.content != "").execution_options(yield_per=128)
    scores = []
    for batch in batched(session.execute(candidates), 128):
        vectors = embed([row.content for row in batch], tokenizer, model)
        for row, score in zip(batch, vectors @ target):
            if score >= 0.20:
                scores.append((float(score), row.id))

    return scores


def rank(session, query, phrase, offset, limit):
    scores = scores_for(session, query, phrase)
    scores.sort(reverse=True)
    page = scores[offset:offset + limit]
    # Re-evaluate visibility under READ COMMITTED after potentially slow inference.
    current = {row[-1].id: service.passage(row) for row in session.execute(
        query.where(Unit.id.in_([key for _, key in page]))
    )}
    return [{**current[key], "score": score} for score, key in page if key in current]
