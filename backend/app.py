import os
os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
os.environ['TF_CPP_MIN_LOG_LEVEL'] = '3'

import json
import asyncio
import ipaddress
import threading
import time
from collections import defaultdict, deque
from tensorflow.keras.models import load_model
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator
from sentence_transformers import SentenceTransformer

# ── Google credentials bootstrap ─────────────────────────────────────────────
# On cloud hosts (Vercel / HF Space) the JSON key is stored as an env var.
# Write it to /tmp (always writable) and point the SDK at it.
# On local Docker the file is bind-mounted and GOOGLE_APPLICATION_CREDENTIALS
# is already set in docker-compose — don't overwrite it in that case.
if "GOOGLE_SETTINGS" in os.environ:
    _creds_path = "/tmp/google_key.json"
    with open(_creds_path, "w") as _f:
        _f.write(os.environ["GOOGLE_SETTINGS"])
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = _creds_path
    print(f" Google credentials written to {_creds_path}")

# ── CORS ──────────────────────────────────────────────────────────────────────
# Set ALLOWED_ORIGIN in your deployment env to restrict origins.
# e.g. ALLOWED_ORIGIN=https://your-app.vercel.app
# Leave unset to allow all origins (fine for dev / HF Space).
_raw_origin = os.environ.get("ALLOWED_ORIGIN", "")
_allowed_origins: list[str] = (
    [o.strip() for o in _raw_origin.split(",") if o.strip()]
    if _raw_origin
    else ["*"]
)

app = FastAPI(title="Phishing Detection API v3.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=False,   # must be False when allow_origins contains "*"
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Validasi input (Pydantic) ────────────────────────────────────────────────
# Input kosong, hanya spasi, bukan string, atau terlalu panjang ditolak
# otomatis oleh FastAPI dengan HTTP 422.
MAX_URL_LENGTH = 2048


class URLRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=MAX_URL_LENGTH, description="URL tidak boleh kosong")

    @field_validator("url")
    @classmethod
    def check_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("URL tidak boleh kosong atau hanya berisi spasi")
        return v


# ── Rate limiting ─────────────────────────────────────────────────────────────
# Sliding window per IP, disimpan di memori (cukup untuk satu instance server).
RATE_WINDOW_SECONDS = 60
MAX_TRACKED_CLIENTS = 10_000


def _client_ip(request: Request) -> str:
    # Di belakang reverse proxy (mis. HF Space) request.client adalah IP proxy.
    # Ambil IP publik paling kanan di X-Forwarded-For: bagian kiri bisa dipalsukan.
    forwarded = request.headers.get("x-forwarded-for", "")
    for part in reversed(forwarded.split(",")):
        try:
            ip = ipaddress.ip_address(part.strip())
        except ValueError:
            continue
        if ip.is_global:
            return str(ip)
    return request.client.host if request.client else "unknown"


class RateLimiter:
    def __init__(self, max_requests: int, window_seconds: int = RATE_WINDOW_SECONDS):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def __call__(self, request: Request) -> None:
        now = time.monotonic()
        cutoff = now - self.window_seconds

        with self._lock:
            # Buang client yang sudah tidak aktif supaya memori tidak terus naik.
            if len(self._hits) > MAX_TRACKED_CLIENTS:
                for key in [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]:
                    del self._hits[key]

            hits = self._hits[_client_ip(request)]
            while hits and hits[0] <= cutoff:
                hits.popleft()

            if len(hits) >= self.max_requests:
                retry_after = int(hits[0] + self.window_seconds - now) + 1
                raise HTTPException(
                    status_code=429,
                    detail="Terlalu banyak permintaan. Coba lagi sebentar.",
                    headers={"Retry-After": str(retry_after)},
                )
            hits.append(now)


predict_limiter = RateLimiter(max_requests=30)
report_limiter = RateLimiter(max_requests=5)


# ── Load model + processor ────────────────────────────────────────────────────
print(" Memuat Model (.h5) dan Sentence Transformer...")

MODEL_PATH = 'models/phishing_detection_deeplearning.h5'
model = None
processor = None

try:
    if os.path.exists(MODEL_PATH):
        model = load_model(MODEL_PATH)
        print(" Model Keras (.h5) siap.")
    else:
        print(" ERROR: File model (.h5) tidak ditemukan!")

    print(" Menghubungkan ke Sentence Transformer...")
    processor = SentenceTransformer('all-MiniLM-L6-v2')
    print(" Sentence Transformer siap.")
    print(" SEMUA SISTEM GO!")

except Exception as e:
    print(f" Gagal load: {str(e)}")


def _get_gcp_project_id() -> str:
    creds_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")
    if creds_path and os.path.exists(creds_path):
        try:
            with open(creds_path) as f:
                return json.load(f).get("project_id", "")
        except Exception:
            pass
    return ""


def _submit_to_webrisk(url: str) -> None:
    from google.cloud import webrisk_v1

    project_id = _get_gcp_project_id()
    if not project_id:
        raise RuntimeError("Tidak bisa baca project_id dari GOOGLE_APPLICATION_CREDENTIALS.")

    client = webrisk_v1.WebRiskServiceClient()
    submission = webrisk_v1.Submission(uri=url)
    client.create_submission(
        parent=f"projects/{project_id}",
        submission=submission,
    )


@app.get("/")
def home():
    return {
        "status": "Ready",
        "model_loaded": model is not None,
        "processor_loaded": processor is not None,
    }


# ── D. Model Load: inferensi (sama dengan notebooks/EDA.ipynb) ───────────────
def predict_url(url: str) -> dict:
    start = time.perf_counter()
    data_vector = processor.encode([url])
    encoded_at = time.perf_counter()

    prediction = float(model.predict(data_vector)[0][0])
    finished_at = time.perf_counter()

    prob_legitimate = prediction
    prob_phishing = 1 - prediction
    is_phishing = prob_phishing > 0.5

    embedding_ms = (encoded_at - start) * 1000
    model_ms = (finished_at - encoded_at) * 1000

    return {
        "url": url,
        "label": "PHISHING" if is_phishing else "LEGITIMATE",
        "confidence": (prob_phishing if is_phishing else prob_legitimate) * 100,
        "legitimate_chance": prob_legitimate * 100,
        "is_dangerous": bool(is_phishing),
        "embedding_ms": round(embedding_ms, 2),
        "model_inference_ms": round(model_ms, 2),
        "Total_processing_ms": round(embedding_ms + model_ms, 2),
    }


@app.post("/predict", dependencies=[Depends(predict_limiter)])
def predict(request: URLRequest):
    if model is None or processor is None:
        raise HTTPException(status_code=503, detail="Sistem belum siap.")

    try:
        return predict_url(request.url)
    except Exception as e:
        return {"error": str(e)}


@app.post("/report", dependencies=[Depends(report_limiter)])
async def report_to_google(request: URLRequest):
    creds_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")
    if not creds_path or not os.path.exists(creds_path):
        raise HTTPException(
            status_code=500,
            detail="GOOGLE_APPLICATION_CREDENTIALS tidak dikonfigurasi atau file tidak ditemukan.",
        )

    try:
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, _submit_to_webrisk, request.url)
        return {"success": True, "message": "URL berhasil dilaporkan ke Google."}
    except Exception as exc:
        print(f"[report] Error: {exc}")
        raise HTTPException(status_code=502, detail=f"Gagal melaporkan URL: {exc}")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=7860)
