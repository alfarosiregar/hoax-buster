"""Embedding teks lewat Gemini API dengan cache SQLite."""

import json
import os
import time
import urllib.error
import urllib.request

from dotenv import load_dotenv

from store import cache_get, cache_set, fingerprint

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

_MODELS = ("gemini-embedding-001",)
_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents"
_CACHE_NS = "embedding"
_BATCH = 10
# Kuota embedding dibatasi per menit; jeda pendek cukup untuk memulihkannya
_COOLDOWN_SECONDS = 60

_model_in_use = None
_cooldown_until = 0.0


def _api_key() -> str:
    return os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""


def _request(model: str, texts: list, task_type: str) -> list:
    key = _api_key()
    body = json.dumps(
        {
            "requests": [
                {
                    "model": f"models/{model}",
                    "content": {"parts": [{"text": text}]},
                    "taskType": task_type,
                }
                for text in texts
            ]
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        _ENDPOINT.format(model=model),
        data=body,
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return [item.get("values", []) for item in payload.get("embeddings", [])]


def embed_texts(texts: list, task_type: str = "RETRIEVAL_DOCUMENT") -> list:
    """Kembalikan vektor untuk setiap teks; None bila embedding tidak tersedia."""
    global _model_in_use, _cooldown_until
    if not texts:
        return []
    if not _api_key() or time.time() < _cooldown_until:
        return [None] * len(texts)

    results = [None] * len(texts)
    pending = []
    for index, text in enumerate(texts):
        cached = cache_get(_CACHE_NS, f"{task_type}:{fingerprint(text)}")
        if cached:
            results[index] = cached
        else:
            pending.append((index, text))

    if not pending:
        return results

    models = [_model_in_use] if _model_in_use else list(_MODELS)
    for start in range(0, len(pending), _BATCH):
        chunk = pending[start : start + _BATCH]
        vectors = None
        for model in models:
            try:
                vectors = _request(model, [text for _, text in chunk], task_type)
                _model_in_use = model
                break
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
                _model_in_use = None
                if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
                    _cooldown_until = time.time() + _COOLDOWN_SECONDS
                    print(f"[embedding] kuota Gemini tercapai (429); embedding dijeda {_COOLDOWN_SECONDS}s")
                    return results
                print(f"[embedding] model {model} gagal: {exc}")
        if not vectors or len(vectors) != len(chunk):
            continue
        for (index, text), vector in zip(chunk, vectors):
            if not vector:
                continue
            results[index] = vector
            cache_set(_CACHE_NS, f"{task_type}:{fingerprint(text)}", vector, ttl_seconds=30 * 24 * 3600)
    return results
