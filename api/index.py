import base64
import io
import ipaddress
import os
import re
import socket
import threading
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import google.generativeai as genai
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from pypdf import PdfReader
from supabase import Client, create_client

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_KEY")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_EMBEDDING_MODEL = "models/gemini-embedding-001"
EMBEDDING_DIMENSIONS = 768
GEMINI_CHAT_MODEL = "gemini-3.6-flash"
CHUNK_SIZE = 500
CHUNK_OVERLAP = 50
CHAT_MATCH_COUNT = 3
CHAT_HISTORY_LIMIT = 20

# --- Abuse limits -----------------------------------------------------------
MAX_QUESTION_CHARS = 1000
MAX_HISTORY_TURNS = 20
MAX_HISTORY_TURN_CHARS = 2000
MAX_TEXT_UPLOAD_CHARS = 200_000
MAX_PDF_BASE64_CHARS = 3_000_000  # ~2.2 MB PDF; Vercel caps request bodies at 4.5 MB
MAX_URL_FETCH_BYTES = 2_000_000
MAX_CHUNKS_PER_DOCUMENT = 400
MAX_FIELD_CHARS = 2000
# Sliding-window limits: (max requests, window seconds).
RATE_LIMITS = {
    "chat_ip": (20, 60),
    "chat_business": (300, 3600),
    "escalate_ip": (5, 60),
    "ingest_user": (30, 3600),
}
ESCALATION_MESSAGE = "I don't know, let me connect you with someone who can help."
DEFAULT_BUSINESS_NAME = "this business"
DEFAULT_BUSINESS_DESCRIPTION = ""
DEFAULT_BUSINESS_TONE = "neutral and helpful"

supabase: Client | None = None
if SUPABASE_URL and SUPABASE_SERVICE_KEY:
    supabase = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)

if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)

### Create FastAPI instance with custom docs and openapi url
app = FastAPI(docs_url="/api/py/docs", openapi_url="/api/py/openapi.json")

# The widget runs on arbitrary third-party business websites, so the API
# has to accept requests from any origin — there's no fixed allowlist we
# could maintain. allow_credentials must stay False: browsers reject the
# combination of allow_origins=["*"] with credentialed requests outright,
# and none of these endpoints rely on cookies/browser-managed credentials
# (business_id is passed explicitly in each request body instead).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class UploadRequest(BaseModel):
    source_type: Literal["text", "pdf", "url"]
    content: str = Field(max_length=MAX_PDF_BASE64_CHARS)
    title: str | None = Field(default=None, max_length=200)


class HistoryTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=MAX_HISTORY_TURN_CHARS)


class ChatRequest(BaseModel):
    business_id: uuid.UUID
    question: str = Field(max_length=MAX_QUESTION_CHARS)
    history: list[HistoryTurn] = Field(default=[], max_length=MAX_HISTORY_TURNS)


class EscalateRequest(BaseModel):
    business_id: uuid.UUID
    chat_log_id: uuid.UUID
    visitor_email: str = Field(max_length=254)


class BusinessProfileRequest(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=MAX_FIELD_CHARS)
    tone: str | None = Field(default=None, max_length=200)


EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# --- Rate limiting ------------------------------------------------------------
# In-memory sliding window. On serverless this is per-instance (best effort);
# for a hard global limit put Redis/Upstash or Vercel WAF rules in front.
_rate_hits: dict[str, deque] = defaultdict(deque)
_rate_lock = threading.Lock()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _rate_limit(bucket: str, key: str) -> None:
    limit, window = RATE_LIMITS[bucket]
    now = time.monotonic()
    with _rate_lock:
        hits = _rate_hits[f"{bucket}:{key}"]
        while hits and now - hits[0] > window:
            hits.popleft()
        if len(hits) >= limit:
            raise HTTPException(status_code=429, detail="Too many requests, slow down")
        hits.append(now)
        if len(_rate_hits) > 50_000:  # crude memory cap
            for stale in [k for k, v in _rate_hits.items() if not v][:10_000]:
                _rate_hits.pop(stale, None)


# --- Auth ---------------------------------------------------------------------
def current_business_id(authorization: str | None = Header(default=None)) -> str:
    """Verify the Supabase JWT and return the caller's user id (== business id)."""
    if supabase is None:
        raise HTTPException(status_code=500, detail="Supabase is not configured")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    token = authorization[7:].strip()
    try:
        user = supabase.auth.get_user(token).user
    except Exception:
        user = None
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return str(user.id)


def _assert_public_url(url: str) -> None:
    """Block SSRF: only http(s) URLs resolving to public IPs."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Only http(s) URLs are allowed")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443)
    except socket.gaierror as exc:
        raise ValueError("Could not resolve URL host") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ValueError("URL points to a non-public address")


@app.exception_handler(HTTPException)
async def _http_exception_handler(_request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"status": "error", "message": exc.detail},
    )


def _error_response(message: str, status_code: int = 400) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"status": "error", "message": message},
    )


def _extract_text(source_type: str, content: str) -> str:
    if source_type == "text":
        if len(content) > MAX_TEXT_UPLOAD_CHARS:
            raise ValueError(f"Text is too long (max {MAX_TEXT_UPLOAD_CHARS} characters)")
        return content.strip()

    if source_type == "url":
        url = content.strip()
        try:
            body = b""
            # Follow redirects manually so every hop is re-checked against SSRF.
            for _ in range(4):
                _assert_public_url(url)
                response = requests.get(
                    url, timeout=15, stream=True, allow_redirects=False
                )
                if response.is_redirect:
                    url = requests.compat.urljoin(url, response.headers.get("location", ""))
                    continue
                response.raise_for_status()
                body = response.raw.read(MAX_URL_FETCH_BYTES, decode_content=True)
                break
            else:
                raise ValueError("Too many redirects")
        except requests.RequestException as exc:
            raise ValueError("Failed to fetch URL") from exc

        soup = BeautifulSoup(body.decode(response.encoding or "utf-8", "replace"), "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        return soup.get_text(separator="\n", strip=True)[:MAX_TEXT_UPLOAD_CHARS]

    if source_type == "pdf":
        try:
            pdf_bytes = base64.b64decode(content, validate=True)
        except (ValueError, base64.binascii.Error) as exc:
            raise ValueError(f"Invalid base64 PDF data: {exc}") from exc

        try:
            reader = PdfReader(io.BytesIO(pdf_bytes))
            pages = [page.extract_text() or "" for page in reader.pages]
        except Exception as exc:
            raise ValueError(f"Failed to parse PDF: {exc}") from exc

        text = "\n".join(pages).strip()[:MAX_TEXT_UPLOAD_CHARS]
        if not text:
            raise ValueError("PDF contains no extractable text")
        return text

    raise ValueError(f"Unsupported source_type: {source_type}")


def _chunk_text(
    text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP
) -> list[str]:
    normalized_text = text.strip()
    if not normalized_text:
        raise ValueError("Document is empty")

    if chunk_size <= 0:
        raise ValueError("chunk_size must be greater than 0")

    if overlap < 0 or overlap >= chunk_size:
        raise ValueError("overlap must be between 0 and chunk_size - 1")

    chunks: list[str] = []
    step = chunk_size - overlap

    for start in range(0, len(normalized_text), step):
        end = min(start + chunk_size, len(normalized_text))
        chunk = normalized_text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(normalized_text):
            break

    return chunks


def _create_embedding(chunk: str) -> list[float]:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    try:
        result = genai.embed_content(
            model=GEMINI_EMBEDDING_MODEL,
            content=chunk,
            output_dimensionality=EMBEDDING_DIMENSIONS,
        )
    except Exception as exc:
        raise RuntimeError(f"Failed to reach Gemini embeddings API: {exc}") from exc

    try:
        embedding = result["embedding"]
    except (KeyError, TypeError) as exc:
        raise RuntimeError("Gemini embeddings API returned an invalid response") from exc

    return embedding


def _get_business_profile(business_id: str) -> dict:
    default_profile = {
        "name": DEFAULT_BUSINESS_NAME,
        "description": DEFAULT_BUSINESS_DESCRIPTION,
        "tone": DEFAULT_BUSINESS_TONE,
    }

    if supabase is None:
        return default_profile

    try:
        result = (
            supabase.table("businesses")
            .select("name, description, tone")
            .eq("id", business_id)
            .limit(1)
            .execute()
        )
    except Exception:
        return default_profile

    if not result.data:
        return default_profile

    row = result.data[0]
    return {
        "name": row.get("name") or default_profile["name"],
        "description": row.get("description") or default_profile["description"],
        "tone": row.get("tone") or default_profile["tone"],
    }


def _build_chat_messages(
    question: str, chunks: list[dict], profile: dict
) -> list[dict[str, str]]:
    if chunks:
        context = "\n\n".join(
            [
                f"Chunk {index + 1} (similarity {chunk.get('similarity', 0):.3f}):\n"
                f"{chunk.get('content', '')}"
                for index, chunk in enumerate(chunks)
            ]
        )
    else:
        context = "No relevant context was found."

    persona = f"You are a support assistant for {profile['name']}. "
    if profile["description"]:
        persona += f"About the business: {profile['description']}. "
    persona += f"Respond in a tone that is {profile['tone']}. "

    return [
        {
            "role": "system",
            "content": (
                persona
                + "If the visitor's message is a greeting, thanks, or other small "
                "talk, respond naturally and briefly — do not treat it as an "
                "unanswered question. "
                "For actual questions, answer ONLY using the provided context. "
                "If the context does not contain a real answer to the question, "
                f"reply with exactly: \"{ESCALATION_MESSAGE}\""
            ),
        },
        {
            "role": "user",
            "content": (
                f"Question:\n{question}\n\n"
                f"Context:\n{context}\n\n"
                "Answer using only the context above."
            ),
        },
    ]


def _create_chat_completion(
    question: str, chunks: list[dict], profile: dict, history: list[HistoryTurn]
) -> str:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    messages = _build_chat_messages(question, chunks, profile)
    system_message = next(m["content"] for m in messages if m["role"] == "system")
    user_message = next(m["content"] for m in messages if m["role"] == "user")

    history_contents = [
        {
            "role": "user" if turn.role == "user" else "model",
            "parts": [{"text": turn.content}],
        }
        for turn in history[-CHAT_HISTORY_LIMIT:]
    ]
    contents = history_contents + [
        {"role": "user", "parts": [{"text": user_message}]}
    ]

    try:
        model = genai.GenerativeModel(
            GEMINI_CHAT_MODEL, system_instruction=system_message
        )
        response = model.generate_content(
            contents,
            generation_config=genai.types.GenerationConfig(temperature=0),
        )
    except Exception as exc:
        raise RuntimeError(f"Failed to reach Gemini chat API: {exc}") from exc

    try:
        answer = response.text.strip()
    except (ValueError, AttributeError) as exc:
        raise RuntimeError("Gemini chat API returned an invalid response") from exc

    return answer or ESCALATION_MESSAGE


def _match_chunks(
    query_embedding: list[float],
    business_id: str,
    match_count: int = CHAT_MATCH_COUNT,
) -> list[dict]:
    if supabase is None:
        raise RuntimeError("Supabase client is not configured")

    params = {
        "query_embedding": query_embedding,
        "match_count": match_count,
        "filter_business_id": business_id,
    }
    try:
        result = supabase.rpc("match_chunks", params).execute()
    except Exception as exc:
        raise RuntimeError("Failed to search the knowledge base") from exc

    return result.data or []


def _save_chat_log(
    business_id: str, question: str, answer: str, was_escalated: bool
) -> str:
    if supabase is None:
        raise RuntimeError("Supabase client is not configured")

    try:
        result = (
            supabase.table("chat_logs")
            .insert(
                {
                    "business_id": business_id,
                    "question": question,
                    "answer": answer,
                    "was_escalated": was_escalated,
                }
            )
            .execute()
        )
    except Exception as exc:
        raise RuntimeError(f"Failed to save chat log: {exc}") from exc

    if not result.data:
        raise RuntimeError("Failed to save chat log: no data returned")

    return result.data[0]["id"]



@app.get("/api/py/health")
def health():
    return {"status": "ok"}


@app.post("/api/py/upload")
def upload_document(
    body: UploadRequest,
    business_id: str = Depends(current_business_id),
):
    _rate_limit("ingest_user", business_id)

    try:
        raw_content = _extract_text(body.source_type, body.content)
    except ValueError as exc:
        return _error_response(str(exc))

    if not raw_content:
        return _error_response("No text content could be extracted")

    row = {
        "business_id": business_id,
        "title": body.title or "Untitled",
        "source_type": body.source_type,
        "raw_content": raw_content,
    }

    try:
        result = supabase.table("documents").insert(row).execute()
    except Exception:
        return _error_response("Failed to save document", status_code=500)

    if not result.data:
        return _error_response("Failed to save document", status_code=500)

    return {
        "status": "ok",
        "id": result.data[0].get("id"),
        "preview": raw_content[:300],
    }


@app.post("/api/py/process/{document_id}")
def process_document(
    document_id: uuid.UUID,
    business_id: str = Depends(current_business_id),
):
    _rate_limit("ingest_user", business_id)
    document_id = str(document_id)

    try:
        result = (
            supabase.table("documents")
            .select("id, business_id, raw_content")
            .eq("id", document_id)
            .eq("business_id", business_id)
            .limit(1)
            .execute()
        )
    except Exception:
        return _error_response("Failed to load document", status_code=500)

    if not result.data:
        return _error_response("Document was not found", status_code=404)

    raw_content = (result.data[0].get("raw_content") or "").strip()
    if not raw_content:
        return _error_response("Document has no raw_content to process")

    try:
        chunks = _chunk_text(raw_content)
    except ValueError as exc:
        return _error_response(str(exc))

    if len(chunks) > MAX_CHUNKS_PER_DOCUMENT:
        return _error_response(
            f"Document is too large (max {MAX_CHUNKS_PER_DOCUMENT} chunks)"
        )

    rows = []
    try:
        for chunk in chunks:
            rows.append(
                {
                    "document_id": document_id,
                    "content": chunk,
                    "embedding": _create_embedding(chunk),
                }
            )
    except RuntimeError:
        return _error_response("Embedding service unavailable", status_code=502)

    try:
        insert_result = supabase.table("chunks").insert(rows).execute()
    except Exception:
        return _error_response("Failed to save chunks", status_code=500)

    chunks_created = len(insert_result.data) if insert_result.data else len(rows)

    return {
        "status": "ok",
        "document_id": document_id,
        "chunks_created": chunks_created,
    }


@app.post("/api/py/chat")
def chat(body: ChatRequest, request: Request):
    if supabase is None:
        return _error_response("Service is not configured", status_code=500)

    business_id = str(body.business_id)
    _rate_limit("chat_ip", _client_ip(request))
    _rate_limit("chat_business", business_id)

    question = body.question.strip()
    if not question:
        return _error_response("Question is required")

    profile = _get_business_profile(business_id)

    try:
        question_embedding = _create_embedding(question)
    except RuntimeError:
        return _error_response("Embedding service unavailable", status_code=502)

    try:
        matches = _match_chunks(question_embedding, business_id, CHAT_MATCH_COUNT)
    except RuntimeError:
        return _error_response("Failed to search the knowledge base", status_code=500)

    top_chunks = matches[:CHAT_MATCH_COUNT]

    try:
        answer = _create_chat_completion(question, top_chunks, profile, body.history)
    except RuntimeError:
        return _error_response("Chat service unavailable", status_code=502)

    # Escalate only when the model returned the exact "I don't know" fallback,
    # so confident answers and small talk are never flagged by similarity alone.
    was_escalated = answer.strip().lower() == ESCALATION_MESSAGE.lower()

    try:
        chat_log_id = _save_chat_log(business_id, question, answer, was_escalated)
    except RuntimeError:
        return _error_response("Failed to save chat log", status_code=500)

    return {
        "answer": answer,
        "escalate": was_escalated,
        "chat_log_id": chat_log_id,
    }


@app.post("/api/py/escalate")
def escalate(body: EscalateRequest, request: Request):
    if supabase is None:
        return _error_response("Service is not configured", status_code=500)

    _rate_limit("escalate_ip", _client_ip(request))

    business_id = str(body.business_id)
    chat_log_id = str(body.chat_log_id)
    visitor_email = body.visitor_email.strip()

    if not visitor_email or not EMAIL_PATTERN.match(visitor_email):
        return _error_response("visitor_email is not a valid email address")

    try:
        chat_log_result = (
            supabase.table("chat_logs")
            .select("id")
            .eq("id", chat_log_id)
            .eq("business_id", business_id)
            .limit(1)
            .execute()
        )
    except Exception:
        return _error_response("Failed to look up chat log", status_code=500)

    if not chat_log_result.data:
        return _error_response("chat_log was not found", status_code=404)

    try:
        insert_result = (
            supabase.table("escalations")
            .insert({"chat_log_id": chat_log_id, "visitor_email": visitor_email})
            .execute()
        )
    except Exception:
        return _error_response("Failed to save escalation", status_code=500)

    if not insert_result.data:
        return _error_response("Failed to save escalation", status_code=500)

    return {"status": "ok", "escalation_id": insert_result.data[0]["id"]}


@app.post("/api/py/business-profile")
def upsert_business_profile(
    body: BusinessProfileRequest,
    business_id: str = Depends(current_business_id),
):
    row = {
        "id": business_id,
        "name": body.name,
        "description": body.description,
        "tone": body.tone,
    }

    try:
        result = supabase.table("businesses").upsert(row).execute()
    except Exception:
        return _error_response("Failed to save business profile", status_code=500)

    if not result.data:
        return _error_response("Failed to save business profile", status_code=500)

    return {"status": "ok", "profile": result.data[0]}


@app.get("/api/py/business-profile")
def get_business_profile(business_id: str = Depends(current_business_id)):
    try:
        result = (
            supabase.table("businesses")
            .select("id, name, description, tone")
            .eq("id", business_id)
            .limit(1)
            .execute()
        )
    except Exception:
        return _error_response("Failed to load business profile", status_code=500)

    if not result.data:
        return {
            "business_id": business_id,
            "name": "",
            "description": "",
            "tone": DEFAULT_BUSINESS_TONE,
            "exists": False,
        }

    row = result.data[0]
    return {
        "business_id": business_id,
        "name": row.get("name") or "",
        "description": row.get("description") or "",
        "tone": row.get("tone") or DEFAULT_BUSINESS_TONE,
        "exists": True,
    }
