"""Ukur akurasi pipeline RAG pada set klaim berlabel.

Pemakaian:
    python evaluate.py --file eval/claims.jsonl --limit 10
"""

import argparse
import asyncio
import json
import os
import statistics
import sys
import time

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

import corpus  # noqa: E402
from rag_engine import analyze_hoax  # noqa: E402

LABELS = ("hoax", "fact", "partial")


def load_claims(path: str) -> list:
    claims = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            claims.append(json.loads(line))
    return claims


def normalize(status: str) -> str:
    return status if status in LABELS else "unverified"


def is_conformant(predicted: str, support: int, refute: int, contradicted: bool) -> bool:
    """Verdict searah bukti: "hoax" perlu bantahan, status lain perlu penopang."""
    if contradicted or predicted not in LABELS:
        return False
    return (refute if predicted == "hoax" else support) > 0


def retrieval_metrics(rows: list) -> dict:
    """Hit-rate@k dan MRR dari posisi dokumen relevan pertama."""
    total = max(len(rows), 1)
    hits = sum(1 for row in rows if row["rank"])
    reciprocal = sum(1 / row["rank"] for row in rows if row["rank"])
    return {
        "queries": len(rows),
        "hit_rate": round(hits / total, 3),
        "mrr": round(reciprocal / total, 3),
    }


async def run_retrieval(entries: list, k: int = 5) -> dict:
    """Uji kualitas retrieval korpus terhadap URL bukti yang diharapkan."""
    rows = []
    for item in entries:
        hits = corpus.search(item["query"], k=k)
        urls = [hit["url"] for hit in hits]
        expected = set(item.get("expected_urls") or [])
        rank = next((index for index, url in enumerate(urls, 1) if url in expected), 0)
        rows.append({"query": item["query"], "returned": urls, "rank": rank})
        print(f"rank={rank or '-':>2} | {item['query'][:70]}")
    return {"metrics": retrieval_metrics(rows), "rows": rows}


async def run(claims: list, delay: float = 1.5) -> dict:
    rows = []
    for index, item in enumerate(claims):
        if index and delay:
            await asyncio.sleep(delay)
        started = time.time()
        # Evaluasi wajib menjalankan pipeline penuh agar hasil lama tidak menutupi regresi
        result = await analyze_hoax(item["claim"], use_cache=False)
        trace = result.get("trace") or {}
        # Gangguan penyedia dicatat terpisah, bukan dihitung sebagai klaim tanpa verdict
        predicted = "error" if result.get("status") == "error" else normalize(result.get("status", ""))
        support = int(trace.get("citations_support") or 0)
        refute = int(trace.get("citations_refute") or 0)
        conformant = is_conformant(predicted, support, refute, bool(trace.get("contradicted")))
        rows.append(
            {
                "claim": item["claim"],
                "expected": item["label"],
                "predicted": predicted,
                "confidence": result.get("confidence", 0),
                "confidence_raw": result.get("confidence_raw", result.get("confidence", 0)),
                "citations": len(result.get("citations") or []),
                "verified": bool(result.get("verified")),
                "tier1": bool(trace.get("tier1_cited")),
                "evidence_level": result.get("evidence_level", "none"),
                "support": support,
                "refute": refute,
                "contradicted": bool(trace.get("contradicted")),
                "conformant": bool(conformant),
                "seconds": round(time.time() - started, 2),
            }
        )
        print(
            f"{rows[-1]['expected']:8} -> {rows[-1]['predicted']:10} "
            f"conf={rows[-1]['confidence']:3} sitasi={rows[-1]['citations']} "
            f"bukti={rows[-1]['evidence_level']:12} arah={'OK' if conformant else 'X '} "
            f"{rows[-1]['seconds']:5.1f}s | {item['claim'][:60]}"
        )

    labeled = [row for row in rows if row["predicted"] not in ("unverified", "error")]
    metrics = {
        "total": len(rows),
        "errors": sum(1 for row in rows if row["predicted"] == "error"),
        "covered": len(labeled),
        "coverage": round(len(labeled) / max(len(rows), 1), 3),
        "accuracy": round(
            sum(1 for row in labeled if row["predicted"] == row["expected"]) / max(len(labeled), 1), 3
        ),
        # Akurasi ketat: klaim unverified dihitung salah, bukan dikeluarkan
        "accuracy_strict": round(
            sum(1 for row in rows if row["predicted"] == row["expected"]) / max(len(rows), 1), 3
        ),
        "citation_rate": round(sum(1 for row in rows if row["citations"] > 0) / max(len(rows), 1), 3),
        # Grounding: berapa banyak jawaban berstatus yang benar-benar bersitasi
        "grounded_rate": round(
            sum(1 for row in labeled if row["citations"] > 0) / max(len(labeled), 1), 3
        ),
        "tier1_rate": round(sum(1 for row in rows if row["tier1"]) / max(len(rows), 1), 3),
        # Conformance: verdict berstatus yang benar-benar searah dengan arah buktinya
        "conformance": round(sum(1 for row in labeled if row["conformant"]) / max(len(labeled), 1), 3),
        "evidence_levels": {
            level: sum(1 for row in rows if row["evidence_level"] == level)
            for level in ("fact_checker", "web", "none")
        },
        "mean_confidence": round(
            statistics.mean([row["confidence_raw"] for row in rows]), 1
        ) if rows else 0,
        "mean_seconds": round(statistics.mean([row["seconds"] for row in rows]), 2) if rows else 0,
        "per_class": {},
    }
    for label in LABELS:
        tp = sum(1 for row in labeled if row["predicted"] == label and row["expected"] == label)
        fp = sum(1 for row in labeled if row["predicted"] == label and row["expected"] != label)
        fn = sum(1 for row in labeled if row["predicted"] != label and row["expected"] == label)
        metrics["per_class"][label] = {
            "precision": round(tp / (tp + fp), 3) if tp + fp else 0,
            "recall": round(tp / (tp + fn), 3) if tp + fn else 0,
            "support": tp + fn,
        }
    return {"metrics": metrics, "rows": rows}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default=os.path.join("eval", "claims.jsonl"))
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--out", default="")
    parser.add_argument("--write-calibration", action="store_true")
    parser.add_argument("--delay", type=float, default=1.5)
    parser.add_argument("--retrieval", default="", help="uji retrieval dengan file JSONL kueri")
    parser.add_argument("--k", type=int, default=5)
    args = parser.parse_args()

    if args.retrieval:
        if not os.path.exists(args.retrieval):
            print(f"File tidak ditemukan: {args.retrieval}")
            return 1
        report = asyncio.run(run_retrieval(load_claims(args.retrieval), k=args.k))
        print(json.dumps(report["metrics"], indent=2, ensure_ascii=False))
        if args.out:
            with open(args.out, "w", encoding="utf-8") as handle:
                json.dump(report, handle, indent=2, ensure_ascii=False)
        return 0

    if not os.path.exists(args.file):
        print(f"File tidak ditemukan: {args.file}")
        return 1

    claims = load_claims(args.file)
    if args.limit:
        claims = claims[: args.limit]

    report = asyncio.run(run(claims, delay=args.delay))
    print(json.dumps(report["metrics"], indent=2, ensure_ascii=False))
    if args.write_calibration:
        from calibration import write_calibration

        payload = write_calibration(report["rows"])
        print(
            f"Kalibrasi ditulis: {len(payload['buckets'])} bucket "
            f"(minimal {payload['min_samples']} sampel per bucket)"
        )
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
