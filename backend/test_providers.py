"""Uji penyedia LLM: latensi, validitas JSON, dan tingkat keberhasilan.

Pemakaian:
    python test_providers.py --runs 3
"""

import argparse
import os
import time

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

import rag_engine as rag  # noqa: E402

PROMPT = rag.prompt_template.format(
    claim="Vaksin COVID-19 mengandung chip 5G",
    search_results=(
        "[1] Google Fact Check Tools | Keliru: Vaksin Mengandung Microchip | Rating: Salah (https://contoh.id/a)\n"
        "[2] Korpus Cek Fakta | Klaim chip 5G pada vaksin | Rating: Salah (https://contoh.id/b)"
    ),
)

PROVIDERS = (
    ("groq", rag.call_groq_api),
    ("openrouter", rag.call_openrouter_api),
    ("gemini", rag._gemini_call),
)


def check_call(call, label: str) -> dict:
    started = time.time()
    try:
        raw = call(PROMPT)
        parsed = rag.parse_llm_json(raw)
        return {
            "label": label,
            "ok": parsed.get("status") in ("hoax", "fact", "partial"),
            "seconds": round(time.time() - started, 2),
            "confidence": parsed.get("confidence"),
            "citations": len(parsed.get("citations") or []),
            "error": "",
        }
    except Exception as exc:
        message = str(exc)
        return {
            "label": label,
            "ok": False,
            "skipped": "429" in message or "RESOURCE_EXHAUSTED" in message,
            "seconds": round(time.time() - started, 2),
            "confidence": None,
            "citations": 0,
            "error": message[:120].replace("\n", " "),
        }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()

    summary = {}
    for name, call in PROVIDERS:
        results = [check_call(call, name) for _ in range(args.runs)]
        passed = sum(1 for item in results if item["ok"])
        skipped = sum(1 for item in results if not item["ok"] and item.get("skipped"))
        summary[name] = {"ok": passed, "total": args.runs, "skipped": skipped}
        for item in results:
            state = "OK    " if item["ok"] else ("KUOTA " if item.get("skipped") else "GAGAL ")
            detail = (
                f"conf={item['confidence']} sitasi={item['citations']}"
                if item["ok"]
                else item["error"]
            )
            print(f"{name:11} {state} {item['seconds']:5.2f}s  {detail}")

    print("\nRingkasan:")
    for name, data in summary.items():
        note = f", {data['skipped']} kena kuota" if data["skipped"] else ""
        print(f"  {name:11} {data['ok']}/{data['total']} berhasil{note}")

    required = ("groq", "openrouter")
    broken = [name for name in required if summary[name]["ok"] == 0]
    if broken:
        print(f"\nPenyedia wajib bermasalah: {', '.join(broken)}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
