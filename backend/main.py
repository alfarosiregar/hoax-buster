import json
import os
import urllib.parse
import urllib.request

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import store
from rag_engine import analyze_hoax

app = FastAPI(title="HoaxBuster API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class AnalyzeRequest(BaseModel):
    text: str
    is_category: bool = False


@app.get("/")
def root():
    return {"message": "HoaxBuster RAG API is running"}


@app.get("/health")
def health():
    return {"status": "ok", **store.stats()}


@app.post("/analyze")
async def analyze(req: AnalyzeRequest):
    result = await analyze_hoax(req.text, req.is_category)
    # Gangguan penyedia dikirim sebagai 503 agar tidak tersimpan sebagai verdict palsu
    if result.get("status") == "error":
        return JSONResponse(
            status_code=503,
            content={**result, "detail": result.get("reasoning", "Analisis gagal.")},
        )
    return result


@app.get("/debug-search")
async def debug_search(q: str = "hoaks vaksin indonesia"):
    """Cek keluaran mentah tiap retriever."""
    from rag_engine import search_duckduckgo, search_google_fact_check

    gfc = search_google_fact_check(q, max_results=3)
    web = search_duckduckgo(q, max_results=3)
    return {"query": q, "google_fact_check": gfc, "tavily": web, "total": len(gfc) + len(web)}


@app.get("/trending-hoaxes")
async def trending_hoaxes(query: str = "hoaks indonesia"):
    try:
        fact_check_key = os.getenv("GOOGLE_FACT_CHECK_API_KEY")
        if not fact_check_key:
            return {"articles": []}

        url = (
            f"https://factchecktools.googleapis.com/v1alpha1/claims:search"
            f"?query={urllib.parse.quote(query)}&languageCode=id&key={fact_check_key}"
        )
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request) as response:
            data = json.loads(response.read().decode())

        articles = []
        for index, claim in enumerate(data.get("claims", [])[:20]):
            reviews = claim.get("claimReview", [])
            if not reviews:
                continue
            review = reviews[0]
            articles.append(
                {
                    "id": f"hoax_{index}",
                    "source": {"name": review.get("publisher", {}).get("name", "CekFakta")},
                    "title": review.get("title") or claim.get("text"),
                    "description": (
                        f"Klaim Beredar: {claim.get('text')} - "
                        f"Rating: {review.get('textualRating', 'Salah')}"
                    ),
                    "urlToImage": "https://images.unsplash.com/photo-1588681664899-f142ff2dc9b1?q=80&w=600&auto=format&fit=crop",
                    "url": review.get("url", ""),
                    "publishedAt": claim.get("claimDate") or review.get("reviewDate") or "",
                }
            )
        return {"articles": articles}
    except Exception as exc:
        print(f"Error trending hoaxes: {exc}")
        return {"articles": []}
