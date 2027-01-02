"""Fuse independent rankings by unit ID and optionally rerank text in context."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError

from fastapi import HTTPException

from . import semantic

WEIGHTS = {"exact": 1.0, "semantic": 0.8, "fuzzy": 0.6, "visual": 1.0}
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="context")


def combine(methods):
    scores, reasons = {}, {}
    for method, values in methods.items():
        ordered = sorted(values, key=lambda key: (-values[key], key))
        previous = None
        for position, key in enumerate(ordered, 1):
            if values[key] != previous:
                rank = position
                previous = values[key]
            scores[key] = scores.get(key, 0.0) + WEIGHTS[method] / (60 + rank)
            reasons.setdefault(key, []).append(method)
    return scores, reasons


def contextual(phrase, rows):
    # Compare the complete query with the full passage using the same offline encoder.
    tokenizer, model = semantic.encoder()
    vectors = semantic.embed([phrase] + [row.content for row in rows], tokenizer, model)
    return {row.id: float(vector @ vectors[0]) for row, vector in zip(rows, vectors[1:])}


def rerank(phrase, rows, scores, timeout=2):
    future = _pool.submit(contextual, phrase, rows)
    try:
        context = future.result(timeout=timeout)
    except (TimeoutError, HTTPException):
        future.cancel()
        return scores, "Contextual ranking unavailable. Original ranking retained."
    updated = dict(scores)
    for key, value in context.items():
        updated[key] += 0.1 * (1 + value) / 2
    return updated, None
