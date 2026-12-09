"""Korpus cek fakta: pengambilan dokumen, embedding, dan pencarian mirip."""

import json
import math
import os
import re
import time
import urllib.parse
import urllib.request

from dotenv import load_dotenv

from embeddings import embed_texts
from store import (
    chunk_missing_embeddings,
    chunk_replace,
    chunk_set_embeddings,
    chunk_vectors,
    doc_all,
    doc_missing_embeddings,
    doc_update_embeddings,
    doc_upsert,
    doc_vectors,
    fingerprint,
)

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

FACT_CHECK_ENDPOINT = "https://factchecktools.googleapis.com/v1alpha1/claims:search"

# Ambang kemiripan minimum agar hasil pencarian dianggap relevan
MIN_VECTOR_SCORE = 0.62
MIN_LEXICAL_SCORE = 0.25
EMBED_BATCH = 16
# Konstanta RRF: makin kecil, makin besar pengaruh peringkat teratas
RRF_K = 60
# Ukuran passage: konteks cukup panjang tanpa memotong kalimat sembarangan
CHUNK_CHARS = 600
CHUNK_OVERLAP = 80

SEED_QUERIES = (
    "vaksin",
    "kesehatan",
    "covid-19",
    "bansos",
    "gempa",
    "pemilu",
    "politik",
    "judi online",
    "penipuan online",
    "investasi",
    "makanan",
    "hoaks",
    "obat herbal",
    "kanker",
    "diabetes",
    "gizi",
    "imunisasi",
    "banjir",
    "kebakaran",
    "kecelakaan",
    "artis",
    "agama",
    "pendidikan",
    "teknologi",
    "ai",
    "prabowo",
    "kpu",
    "apbn",
    "subsidi",
    "pertamax",
    "listrik",
    "viral",
)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _fact_check_key() -> str:
    return os.getenv("GOOGLE_FACT_CHECK_API_KEY", "")


def fetch_claims(query: str, limit: int = 20) -> list:
    """Ambil klaim yang sudah diverifikasi dari Google Fact Check Tools."""
    if not _fact_check_key():
        return []
    url = (
        f"{FACT_CHECK_ENDPOINT}?query={urllib.parse.quote_plus(query)}"
        f"&languageCode=id&pageSize={min(limit, 50)}&key={_fact_check_key()}"
    )
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        print(f"[corpus] gagal mengambil '{query}': {exc}")
        return []

    documents = []
    for claim in payload.get("claims", []):
        claim_text = _clean(claim.get("text"))
        for review in claim.get("claimReview", []):
            review_url = (review.get("url") or "").strip()
            if not review_url.startswith("http"):
                continue
            title = _clean(review.get("title")) or claim_text
            rating = _clean(review.get("textualRating"))
            publisher = _clean((review.get("publisher") or {}).get("name")) or "Pemeriksa Fakta"
            content = " | ".join(
                part for part in (claim_text, title, f"Rating: {rating}" if rating else "") if part
            )
            documents.append(
                {
                    "id": fingerprint(review_url + claim_text),
                    "claim": claim_text[:600],
                    "title": title[:300],
                    "publisher": publisher[:120],
                    "rating": rating[:80],
                    "url": review_url,
                    "published_at": _clean(claim.get("claimDate") or review.get("reviewDate")),
                    "content": content[:1200],
                }
            )
    return documents


def ingest(queries=None, per_query: int = 20, embed: bool = True) -> dict:
    """Bangun/perbarui korpus dari daftar kueri."""
    queries = list(queries or SEED_QUERIES)
    collected = {}
    for query in queries:
        for document in fetch_claims(query, per_query):
            collected.setdefault(document["id"], document)

    if not collected:
        backfilled = backfill_embeddings()["embedded"] if embed else 0
        return {"fetched": 0, "embedded": 0, "backfilled": backfilled}

    documents = list(collected.values())
    vectors = (
        embed_texts([doc["content"] for doc in documents], task_type="RETRIEVAL_DOCUMENT")
        if embed
        else [None] * len(documents)
    )
    stored = []
    for document, vector in zip(documents, vectors):
        stored.append({**document, "embedding": json.dumps(vector) if vector else None})
    doc_upsert(stored)
    for document in documents:
        chunk_replace(document["id"], _document_passages(document))
    embedded = sum(1 for doc in stored if doc["embedding"])
    # Lengkapi dokumen lama yang dulu gagal di-embed (mis. kuota habis)
    backfilled = backfill_embeddings()["embedded"] if embed else 0
    return {"fetched": len(documents), "embedded": embedded, "backfilled": backfilled}


def _cosine(a: list, b: list) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if not norm_a or not norm_b:
        return 0.0
    return dot / (norm_a * norm_b)


def _tokens(text: str) -> set:
    return {token for token in re.findall(r"[a-zA-Z0-9]+", (text or "").lower()) if len(token) > 2}


def search_lexical(query: str, k: int = 2, min_overlap: float = 0.25) -> list:
    """Pencarian kata kunci tanpa embedding, untuk sub-klaim atau saat kuota habis."""
    query_tokens = _tokens(query)
    if not query_tokens:
        return []
    scored = []
    for document in doc_all():
        text_tokens = _tokens(f"{document['title']} {document['claim']} {document['content']}")
        overlap = len(query_tokens & text_tokens) / len(query_tokens)
        if overlap >= min_overlap:
            scored.append((overlap, document))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [_reference(score, document, "lexical") for score, document in scored[:k]]


def _fill_embeddings(pending: list, text_of, save, batch_size: int, retries: int, pause: float) -> int:
    """Embed item yang belum punya vektor; berhenti aman saat kuota habis."""
    saved = 0
    for start in range(0, len(pending), batch_size):
        batch = pending[start : start + batch_size]
        for attempt in range(retries + 1):
            vectors = embed_texts([text_of(item) for item in batch], task_type="RETRIEVAL_DOCUMENT")
            pairs = [
                {"id": item["id"], "embedding": json.dumps(vector)}
                for item, vector in zip(batch, vectors)
                if vector
            ]
            if pairs:
                saved += save(pairs)
                break
            # Kuota per menit biasanya pulih setelah jeda; batasi percobaan agar tidak menggantung
            if attempt < retries:
                print(f"[backfill] belum bisa embed, jeda {pause:.0f}s lalu ulangi batch ini")
                time.sleep(pause)
    return saved


def backfill_embeddings(
    batch_size: int = EMBED_BATCH, limit: int = 0, retries: int = 2, pause: float = 65.0
) -> dict:
    """Embed ulang dokumen korpus yang belum punya vektor."""
    pending = doc_missing_embeddings(limit)
    embedded = _fill_embeddings(
        pending, lambda doc: doc["content"] or "", doc_update_embeddings, batch_size, retries, pause
    )
    return {"pending": len(pending), "embedded": embedded, "remaining": len(pending) - embedded}


def backfill_chunk_embeddings(
    batch_size: int = EMBED_BATCH, limit: int = 0, retries: int = 2, pause: float = 65.0
) -> dict:
    """Embed ulang passage yang belum punya vektor."""
    pending = chunk_missing_embeddings(limit)
    embedded = _fill_embeddings(
        pending, lambda item: item["text"] or "", chunk_set_embeddings, batch_size, retries, pause
    )
    return {"pending": len(pending), "embedded": embedded, "remaining": len(pending) - embedded}


def sync_chunks(limit: int = 0) -> dict:
    """Pastikan setiap dokumen punya passage tersimpan."""
    documents = doc_all()
    if limit:
        documents = documents[:limit]
    total = sum(chunk_replace(document["id"], _document_passages(document)) for document in documents)
    return {"documents": len(documents), "chunks": total}


def chunk_text(text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list:
    """Pecah teks menjadi passage pendek pada batas kalimat."""
    text = _clean(text)
    if not text:
        return []
    if len(text) <= size:
        return [text]

    chunks, current = [], ""
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if len(current) + len(sentence) + 1 <= size:
            current = f"{current} {sentence}".strip()
            continue
        if current:
            chunks.append(current)
        # Bawa ekor passage sebelumnya sebagai konteks sambungan
        current = f"{current[-overlap:]} {sentence}".strip()
        while len(current) > size:
            chunks.append(current[:size])
            current = current[size - overlap :]
    if current:
        chunks.append(current)
    return chunks


def _document_passages(document: dict) -> list:
    passages = chunk_text(document.get("content") or document.get("claim") or "")
    return passages or [document.get("title") or ""]


def _best_passage(document: dict, query: str) -> str:
    """Pilih passage dokumen yang paling banyak bersinggungan dengan kueri."""
    passages = _document_passages(document)
    query_tokens = _tokens(query)
    return max(
        passages,
        key=lambda passage: len(query_tokens & _tokens(f"{document.get('title', '')} {passage}")),
    )


def _reference(score: float, document: dict, mode: str, passage: str = "") -> dict:
    return {
        "url": document["url"],
        "title": document["title"] or document["claim"],
        "claim": document.get("claim") or "",
        "snippet": (document["content"] or "")[:350],
        "content": (document["content"] or "")[:4000],
        "passage": passage,
        "source_api": "Korpus Cek Fakta",
        "type": "verified",
        "verifiable": True,
        "score": round(score, 3),
        "retrieval": mode,
        "rating": document.get("rating") or "",
        "published_at": document.get("published_at") or "",
    }


def _vector_candidates(query: str, min_vector: float) -> dict:
    """Kandidat vektor dari level dokumen dan passage, ambil yang terbaik per dokumen."""
    vector = embed_texts([query], task_type="RETRIEVAL_QUERY")[0]
    if not vector:
        return {}
    scored = {}
    for document in doc_vectors():
        score = _cosine(vector, document["embedding"])
        if score >= min_vector:
            scored[document["id"]] = (score, document, "")

    documents = {document["id"]: document for document in doc_all()}
    for chunk in chunk_vectors():
        document = documents.get(chunk["doc_id"])
        if not document:
            continue
        score = _cosine(vector, chunk["embedding"])
        if score < min_vector:
            continue
        current = scored.get(chunk["doc_id"])
        if current is None or score > current[0]:
            scored[chunk["doc_id"]] = (score, document, chunk["text"])
    return dict(sorted(scored.items(), key=lambda item: item[1][0], reverse=True))


def _lexical_candidates(query: str, min_lexical: float) -> dict:
    """Pilih passage terbaik per dokumen berdasarkan kecocokan kata kunci."""
    query_tokens = _tokens(query)
    if not query_tokens:
        return {}
    scored = {}
    for document in doc_all():
        best = None
        for passage in _document_passages(document):
            tokens = _tokens(f"{document.get('title', '')} {passage}")
            overlap = len(query_tokens & tokens) / len(query_tokens)
            if best is None or overlap > best[0]:
                best = (overlap, passage)
        if best and best[0] >= min_lexical:
            scored[document["id"]] = (best[0], document, best[1])
    return dict(sorted(scored.items(), key=lambda item: item[1][0], reverse=True))


def _fuse_rankings(rankings: list) -> dict:
    """Gabungkan peringkat dengan Reciprocal Rank Fusion."""
    fused = {}
    for ranking in rankings:
        for rank, doc_id in enumerate(ranking, start=1):
            fused[doc_id] = fused.get(doc_id, 0.0) + 1 / (RRF_K + rank)
    return fused


def search(
    query: str, k: int = 3, min_vector: float = MIN_VECTOR_SCORE, min_lexical: float = MIN_LEXICAL_SCORE
) -> list:
    """Cari korpus dengan fusi vektor dan leksikal (RRF), bukan salah satu saja."""
    if not query.strip():
        return []

    vector_hits = _vector_candidates(query, min_vector)
    lexical_hits = _lexical_candidates(query, min_lexical)
    rankings = [list(hits) for hits in (vector_hits, lexical_hits) if hits]
    fused = _fuse_rankings(rankings)
    if not fused:
        return []

    candidates = {**vector_hits, **lexical_hits}
    documents = {doc_id: item[1] for doc_id, item in candidates.items()}
    passages = {doc_id: item[2] for doc_id, item in candidates.items() if item[2]}

    results = []
    for doc_id, score in sorted(fused.items(), key=lambda item: item[1], reverse=True)[:k]:
        if doc_id in vector_hits and doc_id in lexical_hits:
            mode = "hybrid"
        else:
            mode = "vector" if doc_id in vector_hits else "lexical"
        passage = passages.get(doc_id) or _best_passage(documents[doc_id], query)
        results.append(_reference(score, documents[doc_id], mode, passage))
    return results


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--no-embed", action="store_true")
    parser.add_argument("--per-query", type=int, default=20)
    parser.add_argument("--backfill", action="store_true", help="hanya lengkapi embedding dokumen lama")
    parser.add_argument("--batch", type=int, default=EMBED_BATCH)
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--pause", type=float, default=65.0, help="detik jeda sebelum mengulang batch")
    parser.add_argument("--sync-chunks", action="store_true", help="buat passage dokumen yang belum punya")
    parser.add_argument("--backfill-chunks", action="store_true", help="lengkapi embedding passage")
    options = parser.parse_args()
    if options.sync_chunks:
        print(f"Passage disinkronkan: {sync_chunks()}")
    elif options.backfill_chunks:
        result = backfill_chunk_embeddings(options.batch, retries=options.retries, pause=options.pause)
        print(
            f"Backfill passage: {result['embedded']} terisi, "
            f"{result['remaining']} dari {result['pending']} masih menunggu embedding."
        )
    elif options.backfill:
        result = backfill_embeddings(options.batch, retries=options.retries, pause=options.pause)
        print(
            f"Backfill: {result['embedded']} dokumen terisi, "
            f"{result['remaining']} dari {result['pending']} masih menunggu embedding."
        )
    else:
        print(ingest(per_query=options.per_query, embed=not options.no_embed))
