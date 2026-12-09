"""SQLite untuk cache retrieval, korpus cek fakta, dan jejak analisis."""

import hashlib
import json
import os
import sqlite3
import threading
import time

DB_PATH = os.getenv(
    "HOAXBUSTER_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "hoaxbuster.db")
)

_lock = threading.Lock()
_conn = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cache (
  namespace TEXT NOT NULL,
  key TEXT NOT NULL,
  value TEXT NOT NULL,
  expires_at REAL NOT NULL,
  PRIMARY KEY (namespace, key)
);
CREATE TABLE IF NOT EXISTS documents (
  id TEXT PRIMARY KEY,
  claim TEXT,
  title TEXT,
  publisher TEXT,
  rating TEXT,
  url TEXT,
  published_at TEXT,
  content TEXT,
  embedding TEXT,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS traces (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at REAL NOT NULL,
  claim TEXT,
  status TEXT,
  confidence INTEGER,
  payload TEXT
);
CREATE TABLE IF NOT EXISTS chunks (
  id TEXT PRIMARY KEY,
  doc_id TEXT NOT NULL,
  idx INTEGER NOT NULL,
  text TEXT NOT NULL,
  embedding TEXT,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);
"""


def _connection() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.executescript(_SCHEMA)
    return _conn


def fingerprint(text: str) -> str:
    """Kunci cache pendek dan stabil untuk sebuah teks."""
    normalized = " ".join((text or "").lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]


def cache_get(namespace: str, key: str):
    with _lock:
        row = _connection().execute(
            "SELECT value, expires_at FROM cache WHERE namespace=? AND key=?", (namespace, key)
        ).fetchone()
    if not row or row["expires_at"] < time.time():
        return None
    try:
        return json.loads(row["value"])
    except json.JSONDecodeError:
        return None


def cache_set(namespace: str, key: str, value, ttl_seconds: int) -> None:
    payload = json.dumps(value, ensure_ascii=False)
    with _lock:
        _connection().execute(
            "INSERT INTO cache(namespace, key, value, expires_at) VALUES(?,?,?,?) "
            "ON CONFLICT(namespace, key) DO UPDATE SET value=excluded.value, expires_at=excluded.expires_at",
            (namespace, key, payload, time.time() + ttl_seconds),
        )
        _connection().commit()


def doc_upsert(documents: list) -> int:
    """Simpan/perbarui dokumen korpus beserta embedding-nya."""
    if not documents:
        return 0
    now = time.time()
    with _lock:
        conn = _connection()
        conn.executemany(
            "INSERT INTO documents(id, claim, title, publisher, rating, url, published_at, content, embedding, updated_at) "
            "VALUES(:id,:claim,:title,:publisher,:rating,:url,:published_at,:content,:embedding,:updated_at) "
            "ON CONFLICT(id) DO UPDATE SET claim=excluded.claim, title=excluded.title, publisher=excluded.publisher, "
            "rating=excluded.rating, url=excluded.url, published_at=excluded.published_at, content=excluded.content, "
            "embedding=COALESCE(excluded.embedding, documents.embedding), updated_at=excluded.updated_at",
            [{**doc, "updated_at": now} for doc in documents],
        )
        conn.commit()
    return len(documents)


def doc_vectors() -> list:
    with _lock:
        rows = _connection().execute(
            "SELECT id, claim, title, publisher, rating, url, published_at, content, embedding "
            "FROM documents WHERE embedding IS NOT NULL"
        ).fetchall()
    result = []
    for row in rows:
        try:
            vector = json.loads(row["embedding"])
        except (TypeError, json.JSONDecodeError):
            continue
        result.append({**dict(row), "embedding": vector})
    return result


def doc_missing_embeddings(limit: int = 0) -> list:
    """Ambil dokumen yang belum punya vektor untuk di-embed ulang."""
    query = "SELECT id, content FROM documents WHERE embedding IS NULL ORDER BY updated_at"
    params = ()
    if limit:
        query += " LIMIT ?"
        params = (limit,)
    with _lock:
        rows = _connection().execute(query, params).fetchall()
    return [dict(row) for row in rows]


def doc_update_embeddings(pairs: list) -> int:
    """Simpan vektor untuk dokumen yang sudah ada."""
    if not pairs:
        return 0
    with _lock:
        conn = _connection()
        conn.executemany(
            "UPDATE documents SET embedding=:embedding, updated_at=:updated_at WHERE id=:id",
            [{**pair, "updated_at": time.time()} for pair in pairs],
        )
        conn.commit()
    return len(pairs)


def chunk_replace(doc_id: str, texts: list) -> int:
    """Sinkronkan passage dokumen; teks yang sama mempertahankan vektornya."""
    now = time.time()
    kept = set()
    with _lock:
        conn = _connection()
        existing = {
            row["id"] for row in conn.execute("SELECT id FROM chunks WHERE doc_id=?", (doc_id,))
        }
        for idx, text in enumerate(texts):
            chunk_id = fingerprint(f"{doc_id}:{idx}:{text}")
            kept.add(chunk_id)
            if chunk_id in existing:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO chunks(id, doc_id, idx, text, embedding, updated_at) "
                "VALUES(?,?,?,?,NULL,?)",
                (chunk_id, doc_id, idx, text, now),
            )
        for chunk_id in existing - kept:
            conn.execute("DELETE FROM chunks WHERE id=?", (chunk_id,))
        conn.commit()
    return len(kept)


def chunk_vectors() -> list:
    with _lock:
        rows = _connection().execute(
            "SELECT id, doc_id, idx, text, embedding FROM chunks WHERE embedding IS NOT NULL"
        ).fetchall()
    result = []
    for row in rows:
        try:
            vector = json.loads(row["embedding"])
        except (TypeError, json.JSONDecodeError):
            continue
        result.append({**dict(row), "embedding": vector})
    return result


def chunk_missing_embeddings(limit: int = 0) -> list:
    query = "SELECT id, text FROM chunks WHERE embedding IS NULL ORDER BY updated_at"
    params = ()
    if limit:
        query += " LIMIT ?"
        params = (limit,)
    with _lock:
        rows = _connection().execute(query, params).fetchall()
    return [dict(row) for row in rows]


def chunk_set_embeddings(pairs: list) -> int:
    if not pairs:
        return 0
    now = time.time()
    with _lock:
        conn = _connection()
        conn.executemany(
            "UPDATE chunks SET embedding=?, updated_at=? WHERE id=?",
            [(pair["embedding"], now, pair["id"]) for pair in pairs],
        )
        conn.commit()
    return len(pairs)


def doc_all() -> list:
    with _lock:
        rows = _connection().execute(
            "SELECT id, claim, title, publisher, rating, url, published_at, content, embedding FROM documents"
        ).fetchall()
    return [dict(row) for row in rows]


def trace_save(claim: str, status: str, confidence: int, payload: dict) -> None:
    with _lock:
        _connection().execute(
            "INSERT INTO traces(created_at, claim, status, confidence, payload) VALUES(?,?,?,?,?)",
            (time.time(), claim[:500], status, confidence, json.dumps(payload, ensure_ascii=False)),
        )
        _connection().commit()


def trace_recent(limit: int = 20) -> list:
    with _lock:
        rows = _connection().execute(
            "SELECT created_at, claim, status, confidence, payload FROM traces ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def stats() -> dict:
    with _lock:
        conn = _connection()
        cache_rows = conn.execute("SELECT COUNT(*) FROM cache WHERE expires_at > ?", (time.time(),)).fetchone()[0]
        docs = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        embedded = conn.execute("SELECT COUNT(*) FROM documents WHERE embedding IS NOT NULL").fetchone()[0]
        traces = conn.execute("SELECT COUNT(*) FROM traces").fetchone()[0]
        chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        chunks_embedded = conn.execute("SELECT COUNT(*) FROM chunks WHERE embedding IS NOT NULL").fetchone()[0]
    return {
        "cache_entries": cache_rows,
        "corpus_documents": docs,
        "corpus_embedded": embedded,
        "corpus_chunks": chunks,
        "corpus_chunks_embedded": chunks_embedded,
        "traces": traces,
    }
