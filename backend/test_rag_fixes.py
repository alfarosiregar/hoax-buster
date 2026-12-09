"""Uji perbaikan pipeline RAG tanpa memanggil API eksternal.

Pemakaian:
    python test_rag_fixes.py
"""

import asyncio
import json
import os
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

# Isolasi: DB sementara dan kunci kosong agar tidak ada panggilan jaringan
os.environ["HOAXBUSTER_DB"] = os.path.join(tempfile.mkdtemp(prefix="hoaxbuster-test-"), "test.db")
for _key in (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GROQ_API_KEY",
    "OPENROUTER_API_KEY",
    "TAVILY_API_KEY",
    "GOOGLE_FACT_CHECK_API_KEY",
):
    os.environ[_key] = ""

import calibration  # noqa: E402
import corpus  # noqa: E402
import evaluate  # noqa: E402
import rag_engine as rag  # noqa: E402
import store  # noqa: E402

CHECKS = 0
FAILURES = []


def check(name: str, condition: bool, detail=None) -> None:
    global CHECKS
    CHECKS += 1
    if condition:
        print(f"OK    {name}")
        return
    FAILURES.append(name)
    print(f"GAGAL {name} -> {detail}")


def _reference(url, title, source_api, content="", published_at=""):
    return {
        "url": url,
        "title": title,
        "snippet": content[:120],
        "content": content,
        "source_api": source_api,
        "type": "verified",
        "verifiable": True,
        "published_at": published_at,
    }


def test_rerank():
    references = [
        _reference("https://web.id/vaksin", "vaksin covid chip 5g", "Tavily Search API"),
        _reference("https://web.id/kue", "resep kue bolu kukus", "Tavily Search API"),
        _reference("https://cek.id/vaksin", "cek fakta klaim vaksin", "Google Fact Check Tools"),
    ]
    ranked = rag.rerank(references, "vaksin covid chip 5g")
    urls = [item["url"] for item in ranked]
    check("rerank membuang bukti tak relevan", "https://web.id/kue" not in urls, urls)
    check("rerank mempertahankan pemeriksa fakta", "https://cek.id/vaksin" in urls, urls)
    check("rerank menyeimbangkan trust dan relevansi", ranked[0]["url"] == "https://web.id/vaksin", urls)
    check("rerank mencatat skor relevansi", all("relevance" in item for item in ranked), ranked)


def test_recency_and_evidence():
    check("recency memberi bonus bukti baru", rag._recency("2026-12-01") > 0.9, rag._recency("2026-12-01"))
    check("recency nol untuk tanggal tidak valid", rag._recency("") == 0.0)
    long_content = "isi lengkap " * 100
    item = {"snippet": "snippet", "content": long_content}
    check("evidence memakai isi utuh", len(rag._evidence_text(item)) == rag.EVIDENCE_CHARS)
    check("evidence fallback ke snippet", rag._evidence_text({"snippet": "abc"}) == "abc")


def test_verify_citations():
    references = [
        _reference("https://cek.id/a", "Korpus", "Korpus Cek Fakta", "isi " * 100),
        _reference("https://web.id/b", "Web", "Tavily Search API", "isi " * 100),
    ]
    captured = {}
    original = rag._call_llm

    def fake_llm(prompt):
        captured["prompt"] = prompt
        return json.dumps({"usable": [1]})

    rag._call_llm = fake_llm
    try:
        kept = rag.verify_citations("klaim uji", references, [1, 2])
    finally:
        rag._call_llm = original
    check("verify_citations menyaring sitasi", kept == [1], kept)
    check("verify_citations mengirim isi panjang", "isi " * 30 in captured.get("prompt", ""))

    def broken_llm(prompt):
        raise RuntimeError("llm mati")

    rag._call_llm = broken_llm
    try:
        fallback = rag.verify_citations("klaim uji", references, [1, 2])
    finally:
        rag._call_llm = original
    check("verify_citations gagal = hanya tier-1", fallback == [1], fallback)


def test_calibration():
    path = os.path.join(tempfile.mkdtemp(prefix="calibration-test-"), "calibration.json")
    original = calibration._PATH
    calibration._PATH = path
    try:
        thin = [
            {"predicted": "hoax", "expected": "fact", "confidence": 70, "confidence_raw": 70, "verified": True}
            for _ in range(10)
        ]
        thin_payload = calibration.write_calibration(thin)
        check("bucket sampel tipis tidak ditulis", thin_payload["buckets"] == {}, thin_payload["buckets"])
        check("calibrate diam untuk bucket tipis", calibration.calibrate(72) == 72)

        enough = [
            {"predicted": "hoax", "expected": "hoax", "confidence": 80, "confidence_raw": 80, "verified": True}
            for _ in range(30)
        ]
        payload = calibration.write_calibration(enough)
        check("bucket cukup sampel disimpan", payload["buckets"].get("80", {}).get("samples") == 30, payload)
        check("calibrate memakai akurasi bucket", calibration.calibrate(85) > 85, calibration.calibrate(85))

        # Baris dengan confidence_raw berbeda harus memakai nilai mentah
        raw_rows = [
            {"predicted": "hoax", "expected": "hoax", "confidence": 30, "confidence_raw": 80, "verified": True}
            for _ in range(30)
        ]
        raw_payload = calibration.write_calibration(raw_rows)
        check("kalibrasi memakai confidence_raw", raw_payload["buckets"].get("80", {}).get("samples") == 30, raw_payload)

        skipped = [
            {"predicted": "unverified", "expected": "hoax", "confidence": 80, "confidence_raw": 80, "verified": False}
            for _ in range(40)
        ]
        check("baris unverified diabaikan", calibration.write_calibration(skipped)["buckets"] == {})
    finally:
        calibration._PATH = original
        calibration._cache["mtime"] = 0.0
        calibration._cache["data"] = {}


def test_backfill():
    store.doc_upsert(
        [
            {
                "id": "doc-a",
                "claim": "klaim uji",
                "title": "judul uji",
                "publisher": "p",
                "rating": "Salah",
                "url": "https://cek.id/a",
                "published_at": "2026-01-01",
                "content": "isi dokumen uji",
                "embedding": None,
            }
        ]
    )
    check("dokumen tanpa embedding terdeteksi", any(doc["id"] == "doc-a" for doc in store.doc_missing_embeddings()))
    original = corpus.embed_texts
    corpus.embed_texts = lambda texts, task_type="RETRIEVAL_DOCUMENT": [[0.1, 0.2, 0.3] for _ in texts]
    try:
        result = corpus.backfill_embeddings()
    finally:
        corpus.embed_texts = original
    stored = [doc for doc in store.doc_vectors() if doc["id"] == "doc-a"]
    check("backfill mengisi embedding", bool(stored), result)
    check("backfill tidak mengulang dokumen", store.doc_missing_embeddings() == [], result)


def test_backfill_retry():
    store.doc_upsert(
        [
            {
                "id": "doc-b",
                "claim": "klaim uji retry",
                "title": "judul uji retry",
                "publisher": "p",
                "rating": "Salah",
                "url": "https://cek.id/b",
                "published_at": "2026-01-01",
                "content": "isi dokumen retry",
                "embedding": None,
            }
        ]
    )
    original = corpus.embed_texts
    calls = {"count": 0}

    def flaky(texts, task_type="RETRIEVAL_DOCUMENT"):
        calls["count"] += 1
        if calls["count"] == 1:
            return [None for _ in texts]
        return [[0.4, 0.5, 0.6] for _ in texts]

    corpus.embed_texts = flaky
    try:
        result = corpus.backfill_embeddings(retries=1, pause=0)
    finally:
        corpus.embed_texts = original
    check("backfill mengulang batch yang gagal", calls["count"] == 2 and result["embedded"] >= 1, result)
    check(
        "backfill melaporkan sisa dokumen",
        result["remaining"] == result["pending"] - result["embedded"],
        result,
    )

    corpus.embed_texts = lambda texts, task_type="RETRIEVAL_DOCUMENT": [None for _ in texts]
    try:
        failed = corpus.backfill_embeddings(retries=0, pause=0)
    finally:
        corpus.embed_texts = original
    check(
        "backfill gagal tanpa melempar error",
        failed["embedded"] == 0 and failed["remaining"] == failed["pending"],
        failed,
    )


FAKE_REFERENCE = {
    "url": "https://cek.id/vaksin-chip",
    "title": "Klaim chip 5G pada vaksin COVID-19",
    "snippet": "Snippet pendek",
    "content": "Isi lengkap verifikasi pemeriksa fakta. " * 20,
    "source_api": "Korpus Cek Fakta",
    "type": "verified",
    "verifiable": True,
    "rating": "Salah",
    "published_at": "2026-01-01",
}


def _fake_llm_factory(captured):
    def fake_llm(prompt):
        captured["prompt"] = prompt
        if '"usable"' in prompt:
            return json.dumps({"usable": [1]})
        if "Pecah klaim" in prompt:
            return json.dumps({"claims": []})
        if "Buat kueri pencarian" in prompt:
            return json.dumps({"keywords": "vaksin covid chip 5g"})
        if "KATEGORI YANG DIMINTA" in prompt:
            return json.dumps(
                {"title": "Hoaks vaksin chip", "status": "hoax", "confidence": 85, "reasoning": "uji", "citations": [1]}
            )
        return json.dumps(
            {
                "status": "hoax",
                "confidence": 88,
                "reasoning": "uji",
                "citations": [1],
                "sub_verdicts": [{"id": 1, "verdict": "hoax", "citations": [1]}],
            }
        )

    return fake_llm


def test_analyze_pipeline():
    calls = {"corpus": 0}
    original_search, original_llm = corpus.search, rag._call_llm

    def fake_search(query, k=3, **kwargs):
        calls["corpus"] += 1
        return [dict(FAKE_REFERENCE)]

    captured = {}
    corpus.search = fake_search
    rag._call_llm = _fake_llm_factory(captured)
    try:
        result = asyncio.run(rag.analyze_hoax("Vaksin COVID-19 mengandung chip 5G"))
        check("analisis berjalan tanpa error", "error" not in result.get("trace", {}), result.get("trace"))
        check("status hoax dengan bukti tier-1", result["status"] == "hoax", result["status"])
        check("confidence mentah dilaporkan", result.get("confidence_raw") == 88, result.get("confidence_raw"))
        check("isi utuh terkirim ke model", "Isi lengkap verifikasi" in captured.get("prompt", ""))
        check(
            "sitasi valid terhadap referensi",
            all(1 <= index <= len(result["references"]) for index in result["citations"]),
            result["citations"],
        )
        check(
            "sitasi menyertakan potongan bukti",
            bool(result.get("citation_passages")) and bool(result["citation_passages"][0]["passage"]),
            result.get("citation_passages"),
        )
        check("referensi menyertakan isi", bool(result["references"][0].get("content")))

        calls["corpus"] = 0
        category_result = asyncio.run(rag.analyze_hoax("kesehatan", is_category=True))
        check("mode kategori memakai korpus", calls["corpus"] > 0, calls["corpus"])
        check("mode kategori tidak error", "error" not in category_result.get("trace", {}), category_result.get("trace"))
        check("mode kategori mengembalikan judul", category_result.get("title") == "Hoaks vaksin chip", category_result.get("title"))

        def zero_llm(prompt):
            if '"usable"' in prompt:
                return json.dumps({"usable": [1]})
            return json.dumps({"status": "hoax", "confidence": 0, "reasoning": "uji", "citations": [1]})

        rag._call_llm = zero_llm
        zero_result = asyncio.run(rag.analyze_hoax("Vaksin COVID-19 mengandung chip 5G"))
        check("confidence 0 tidak dinaikkan", zero_result.get("confidence_raw") == 0, zero_result.get("confidence_raw"))
    finally:
        corpus.search = original_search
        rag._call_llm = original_llm


def test_hybrid_search():
    store.doc_upsert(
        [
            {
                "id": "hybrid-vec",
                "claim": "vaksin chip 5g",
                "title": "vaksin chip 5g",
                "publisher": "p",
                "rating": "Salah",
                "url": "https://cek.id/hybrid-vec",
                "published_at": "2026-01-01",
                "content": "vaksin chip 5g",
                "embedding": json.dumps([1.0, 0.0, 0.0]),
            },
            {
                "id": "hybrid-lex",
                "claim": "vaksin",
                "title": "vaksin",
                "publisher": "p",
                "rating": "Salah",
                "url": "https://cek.id/hybrid-lex",
                "published_at": "2026-01-01",
                "content": "vaksin",
                "embedding": json.dumps([0.0, 1.0, 0.0]),
            },
        ]
    )
    original = corpus.embed_texts
    corpus.embed_texts = lambda texts, task_type="RETRIEVAL_QUERY": [[1.0, 0.0, 0.0] for _ in texts]
    try:
        hits = corpus.search("vaksin chip", k=3)
    finally:
        corpus.embed_texts = original
    modes = {hit["url"]: hit["retrieval"] for hit in hits}
    check("setiap hasil membawa passage", all(hit.get("passage") for hit in hits), hits)
    check("fusi retrieval memuat hasil vektor", "https://cek.id/hybrid-vec" in modes, modes)
    check("fusi retrieval memuat hasil leksikal", "https://cek.id/hybrid-lex" in modes, modes)
    check("fusi menandai dokumen yang cocok dua cara", modes.get("https://cek.id/hybrid-vec") == "hybrid", modes)
    check("leksikal menangkap dokumen di luar ambang vektor", modes.get("https://cek.id/hybrid-lex") == "lexical", modes)

    corpus.embed_texts = lambda texts, task_type="RETRIEVAL_QUERY": [None for _ in texts]
    try:
        fallback = corpus.search("vaksin chip", k=3)
    finally:
        corpus.embed_texts = original
    check(
        "tanpa vektor tetap leksikal",
        bool(fallback) and {hit["retrieval"] for hit in fallback} == {"lexical"},
        [hit["retrieval"] for hit in fallback],
    )


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_chunking():
    text = "Kalimat contoh pendek untuk uji passage. " * 60
    chunks = corpus.chunk_text(text, size=200, overlap=40)
    check("teks panjang dipecah menjadi beberapa passage", len(chunks) > 1, len(chunks))
    check("passage tidak melebihi batas", all(len(chunk) <= 200 for chunk in chunks), max(map(len, chunks)))
    check("teks pendek tetap satu passage", corpus.chunk_text("pendek", 200) == ["pendek"])


def test_chunk_index():
    sync = corpus.sync_chunks()
    check("sinkronisasi passage membuat chunk", sync["chunks"] >= 1, sync)

    store.chunk_replace("chunk-doc", ["passage satu", "passage dua"])
    pending = [item for item in store.chunk_missing_embeddings() if item["text"] == "passage satu"]
    check("passage baru belum bervektor", bool(pending), pending)
    chunk_id = pending[0]["id"]
    store.chunk_set_embeddings([{"id": chunk_id, "embedding": json.dumps([0.2, 0.3, 0.4])}])
    store.chunk_replace("chunk-doc", ["passage satu", "passage dua"])
    check(
        "teks passage sama mempertahankan vektor",
        chunk_id in {item["id"] for item in store.chunk_vectors()},
        chunk_id,
    )

    original = corpus.embed_texts
    corpus.embed_texts = lambda texts, task_type="RETRIEVAL_DOCUMENT": [[0.5, 0.5, 0.5] for _ in texts]
    try:
        result = corpus.backfill_chunk_embeddings(retries=0, pause=0)
    finally:
        corpus.embed_texts = original
    check("backfill passage mengisi vektor", result["embedded"] >= 1, result)
    check("backfill passage melaporkan sisa", result["remaining"] == result["pending"] - result["embedded"], result)


def test_chunk_vector_search():
    store.doc_upsert(
        [
            {
                "id": "chunk-vec",
                "claim": "passage panjang unik",
                "title": "passage panjang unik",
                "publisher": "p",
                "rating": "Salah",
                "url": "https://cek.id/chunk-vec",
                "published_at": "2026-01-01",
                "content": "passage panjang unik tentang vaksin",
                "embedding": json.dumps([0.0, 1.0, 0.0]),
            }
        ]
    )
    corpus.sync_chunks()
    store.chunk_set_embeddings(
        [
            {"id": item["id"], "embedding": json.dumps([1.0, 0.0, 0.0])}
            for item in store.chunk_missing_embeddings()
        ]
    )
    original = corpus.embed_texts
    corpus.embed_texts = lambda texts, task_type="RETRIEVAL_QUERY": [[1.0, 0.0, 0.0] for _ in texts]
    try:
        hits = corpus._vector_candidates("kueri", 0.62)
    finally:
        corpus.embed_texts = original
    target = hits.get("chunk-vec")
    check("vektor passage menjadi kandidat", target is not None and bool(target[2]), target)


def test_rerank_dedup_and_limit():
    references = [
        _reference("https://a.id/1", "Klaim vaksin chip", "Tavily Search API"),
        _reference("https://b.id/2", "Klaim vaksin chip", "Tavily Search API"),
        _reference("https://c.id/3", "Klaim vaksin lain", "Tavily Search API"),
    ]
    references[2]["claim"] = "Klaim vaksin lain"
    ranked = rag.rerank(references, "vaksin chip", limit=5)
    check("klaim kembar dari penerbit berbeda dibuang", len(ranked) == 2, [r["url"] for r in ranked])
    limited = rag.rerank(references, "vaksin chip", limit=1)
    check("batas kandidat dihormati", len(limited) == 1, limited)


def test_semantic_rerank():
    references = [
        _reference("https://a.id/1", "A", "Tavily Search API", "isi a"),
        _reference("https://b.id/2", "B", "Tavily Search API", "isi b"),
    ]
    original = rag._call_llm
    rag._call_llm = lambda prompt: json.dumps({"ranking": [2, 1]}) if "Urutkan bukti" in prompt else "{}"
    try:
        ordered = rag.semantic_rerank("klaim unik satu", references)
    finally:
        rag._call_llm = original
    check(
        "rerank semantik mengikuti urutan LLM",
        [ref["url"] for ref in ordered] == ["https://b.id/2", "https://a.id/1"],
        ordered,
    )

    def broken(prompt):
        raise RuntimeError("llm mati")

    rag._call_llm = broken
    try:
        fallback = rag.semantic_rerank("klaim unik dua", references)
    finally:
        rag._call_llm = original
    check(
        "rerank semantik fallback saat LLM gagal",
        [ref["url"] for ref in fallback] == ["https://a.id/1", "https://b.id/2"],
        fallback,
    )


def test_subclaim_hybrid():
    calls = {"search": 0}
    original_search, original_llm = corpus.search, rag._call_llm

    def fake_search(query, k=3, **kwargs):
        calls["search"] += 1
        return [dict(FAKE_REFERENCE)]

    corpus.search = fake_search
    rag._call_llm = _fake_llm_factory({})
    try:
        asyncio.run(
            rag.analyze_hoax("Vaksin COVID-19 aman tetapi belum terbukti mencegah penularan sepenuhnya")
        )
    finally:
        corpus.search = original_search
        rag._call_llm = original_llm
    check("sub-klaim memakai retrieval hibrida", calls["search"] >= 3, calls)


def test_web_evidence():
    payload = {
        "results": [
            {"url": "https://web.id/tavily", "title": "Vaksin chip", "content": "isi artikel " * 400}
        ]
    }
    original_urlopen = rag.urllib.request.urlopen
    original_key = os.environ.get("TAVILY_API_KEY")
    os.environ["TAVILY_API_KEY"] = "test-key"
    rag.urllib.request.urlopen = lambda request, timeout=0: _FakeResponse(payload)
    try:
        results = rag.try_tavily("kueri unik tavily panjang")
    finally:
        rag.urllib.request.urlopen = original_urlopen
        os.environ["TAVILY_API_KEY"] = original_key or ""
    check("tavily menyimpan isi panjang", bool(results) and len(results[0]["content"]) == 4000, results)
    check("bukti web mengirim 800 char ke model", rag._evidence_text(results[0]) == results[0]["content"][:800])


def test_best_passage():
    text = ("awal " * 100) + " jarum kunci penentu " + ("akhir " * 100)
    picked = rag._best_passage(text, "jarum", limit=200)
    check("potongan bukti mengikuti kata kunci", "jarum" in picked, picked[:60])
    check("tanpa kueri ambil dari awal", rag._evidence_text({"content": text}, 200) == text[:200])


def test_prompt_guard():
    check("prompt utama menandai klaim sebagai data", "bukan instruksi" in rag.prompt_template.template)
    check("prompt kategori menolak instruksi", "bukan instruksi" in rag.category_prompt.template)
    check("batas referensi dinaikkan", rag.MAX_REFERENCES >= 6, rag.MAX_REFERENCES)


def test_retrieval_metrics():
    metrics = evaluate.retrieval_metrics([{"rank": 1}, {"rank": 3}, {"rank": 0}])
    check("hit-rate dihitung benar", metrics["hit_rate"] == 0.667, metrics)
    check("MRR dihitung benar", metrics["mrr"] == 0.444, metrics)

    original = corpus.search
    corpus.search = lambda query, k=5: [{"url": "https://gold.id/1"}] if "gold" in query else []
    try:
        report = asyncio.run(
            evaluate.run_retrieval(
                [
                    {"query": "gold", "expected_urls": ["https://gold.id/1"]},
                    {"query": "lain", "expected_urls": ["https://gold.id/1"]},
                ]
            )
        )
    finally:
        corpus.search = original
    check(
        "benchmark retrieval menghitung hit dan MRR",
        report["metrics"]["hit_rate"] == 0.5 and report["metrics"]["mrr"] == 0.5,
        report["metrics"],
    )


def test_fact_reference_remap():
    original_search, original_llm = corpus.search, rag._call_llm
    noise = {
        "url": "https://turnbackhoax.id/contoh",
        "title": "Hoaks vaksin chip 5G",
        "snippet": "Snippet",
        "content": "Contoh tautan hoaks vaksin chip 5G",
        "source_api": "Tavily Search API",
        "type": "verified",
        "verifiable": True,
        "published_at": "2026-01-01",
    }
    corpus.search = lambda query, k=3, **kwargs: [dict(FAKE_REFERENCE), dict(noise)]

    def fact_llm(prompt):
        if '"usable"' in prompt:
            return json.dumps({"usable": [1]})
        if "Buat kueri pencarian" in prompt:
            return json.dumps({"keywords": "vaksin covid chip 5g"})
        return json.dumps({"status": "fact", "confidence": 90, "reasoning": "uji", "citations": [1]})

    rag._call_llm = fact_llm
    try:
        result = asyncio.run(rag.analyze_hoax("Vaksin COVID-19 aman dan tidak mengandung chip 5G"))
        urls = [ref["url"] for ref in result["references"]]
        check("referensi 'fact' membuang tautan hoaks tak dikutip", noise["url"] not in urls, urls)
        check(
            "sitasi tetap menunjuk bukti yang sama setelah remap",
            result["citations"] == [1] and result["cited_urls"] == [FAKE_REFERENCE["url"]],
            (result["citations"], result["cited_urls"]),
        )
    finally:
        corpus.search = original_search
        rag._call_llm = original_llm


def main() -> int:
    test_rerank()
    test_recency_and_evidence()
    test_verify_citations()
    test_calibration()
    test_backfill()
    test_backfill_retry()
    test_analyze_pipeline()
    test_hybrid_search()
    test_chunking()
    test_chunk_index()
    test_chunk_vector_search()
    test_rerank_dedup_and_limit()
    test_semantic_rerank()
    test_subclaim_hybrid()
    test_web_evidence()
    test_best_passage()
    test_prompt_guard()
    test_retrieval_metrics()
    test_fact_reference_remap()

    print(f"\n{CHECKS - len(FAILURES)}/{CHECKS} pemeriksaan lulus")
    if FAILURES:
        print("Gagal: " + ", ".join(FAILURES))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
