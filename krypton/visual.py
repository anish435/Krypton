"""Optional local CLIP encoders. Query images never enter storage."""
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from threading import Lock

import numpy as np
from fastapi import HTTPException
from PIL import Image, ImageOps, UnidentifiedImageError

from . import db, storage

_lock = Lock()
MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)


def pixels(data):
    try:
        with Image.open(BytesIO(data)) as source:
            if source.format not in ("PNG", "JPEG") or source.width * source.height > 32_000_000:
                raise ValueError
            image = ImageOps.exif_transpose(source).convert("RGB")
            image = ImageOps.fit(image, (224, 224), method=Image.Resampling.BICUBIC)
            return ((np.asarray(image, dtype=np.float32) / 255 - MEAN) / STD).transpose(2, 0, 1)
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "Unreadable or oversized reference image") from exc


@lru_cache(maxsize=1)
def load_model(directory):
    import onnxruntime as ort
    from tokenizers import Tokenizer

    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=77)
    tokenizer.enable_padding(length=77, pad_id=49407, pad_token="<|endoftext|>")
    vision, text = (
        ort.InferenceSession(str(directory / "onnx" / name), options, providers=["CPUExecutionProvider"])
        for name in ("vision_model.onnx", "text_model.onnx")
    )
    return tokenizer, vision, text


def normalize(matrix):
    return matrix / np.maximum(np.linalg.norm(matrix, axis=1, keepdims=True), 1e-12)


def scores(rows, phrase=None, reference=None):
    directory = db.setting("KRYPTON_CLIP")
    if not directory:
        raise HTTPException(503, "Visual search unavailable. Configure the local CLIP model.")
    try:
        with _lock:
            tokenizer, vision, text = load_model(Path(directory))
        if reference is not None:
            target = vision.run(["image_embeds"], {"pixel_values": reference[None]})[0]
        else:
            encoded = tokenizer.encode(phrase)
            inputs = {"input_ids": np.asarray([encoded.ids], dtype=np.int64),
                      "attention_mask": np.asarray([encoded.attention_mask], dtype=np.int64)}
            target = text.run(["text_embeds"], {i.name: inputs[i.name] for i in text.get_inputs()})[0]
        target = normalize(target)[0]
        results = {}
        for unit in rows:
            frame = pixels(storage.path(unit.artifact).read_bytes())
            vector = vision.run(["image_embeds"], {"pixel_values": frame[None]})[0]
            score = float(normalize(vector)[0] @ target)
            if score >= (0.55 if reference is not None else 0.20):
                results[unit.id] = score
        return results
    except Exception as exc:
        raise HTTPException(503, "Visual search unavailable. Check the local model and thumbnails.") from exc
