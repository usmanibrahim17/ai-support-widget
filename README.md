# AI Support Widget

**Multi-tenant AI support widget SaaS: businesses sign up, upload docs, embed one script tag.**

For the production AWS version of the same idea, see [rag-on-aws](https://github.com/usmanibrahim17/rag-on-aws).

## Status

This is a portfolio prototype without a live demo. The Next.js production build passes and the Python API compiles, but the security changes and [`supabase/schema.sql`](supabase/schema.sql) have not been tested end to end against a live Supabase project, and the repo has no automated tests.

## Features

- **One-line install** — `<script src=".../widget.js" data-business-id="…"></script>` adds a chat bubble to any site.
- **Retrieval-augmented answers** — documents (pasted text, PDF, or a URL) are chunked, embedded and searched with pgvector; the model answers *only* from the retrieved context.
- **Human hand-off** — when the bot doesn't know, it collects the visitor's email and records an escalation for the business.
- **Per-business persona** — name, description and tone shape every answer.
- **Dashboard** — manage documents, copy the embed snippet, review chat logs and escalations.
- **Tenant isolation by design** — Postgres Row Level Security plus JWT-derived tenancy in the API (see [Security](#security)).

## Architecture

```mermaid
flowchart LR
    V[Visitor on customer site] -->|widget.js| W[Chat widget]
    W -->|POST /api/py/chat<br/>business_id| API
    O[Business owner] --> D[Next.js dashboard]
    D -->|Supabase JWT| API[FastAPI backend]
    D -->|JWT + RLS reads| DB[(Supabase Postgres<br/>pgvector + RLS)]
    API -->|service role<br/>tenant enforced in code| DB
    API -->|embed + generate| G[Gemini API]
```

**Ingest:** upload → extract text (PDF / URL / text) → 500-char chunks with overlap → Gemini embeddings (768-d) → `chunks` table.
**Chat:** question → embedding → `match_chunks` (cosine similarity, filtered by business) → Gemini answers from the top 3 chunks → logged to `chat_logs`; exact "I don't know" fallback ⇒ escalation prompt.

## Tech stack

Next.js 14 (App Router) · TypeScript · Tailwind CSS · FastAPI (Python) · Supabase (Auth, Postgres, pgvector, RLS) · Google Gemini (embeddings + chat) · vanilla-JS embeddable widget.

## Security

| Concern | Control |
| --- | --- |
| Tenant isolation (DB) | RLS enabled on `businesses`, `documents`, `chunks`, `chat_logs`, `escalations`; every policy is keyed on `auth.uid()`. Anonymous clients have **no** table access. See [`supabase/schema.sql`](supabase/schema.sql). |
| Tenant isolation (API) | Owner endpoints (`upload`, `process`, `business-profile`) require a Supabase JWT; the business id comes from the verified token, never from the request body. |
| Vector search | `match_chunks` always filters by business and is executable only by the service role. |
| Chat abuse | Per-IP and per-business sliding-window rate limits, 1 000-char questions, 20-turn / 2 000-char history caps, UUID-validated ids. |
| Ingestion abuse | Per-user rate limit, size caps on text/PDF/URL bodies and chunk counts, SSRF guard on URL ingestion (public IPs only, redirects re-checked). |
| Secrets | Service key and Gemini key are server-side env vars only; git history scanned — no secrets committed. |

Known limits:

- The rate limiter is in memory, so each server instance counts separately, and the client IP comes from `X-Forwarded-For`, which is only trustworthy behind a proxy that overwrites it. A hard limit needs a shared store (e.g. Redis) or a firewall rule.
- The SSRF guard resolves the host before fetching, so it does not fully protect against DNS rebinding.
- The `business_id` in the embed snippet is a public identifier. Anyone who has it can chat as a visitor and use up that business's rate limit.

## Run locally

You need Node.js 18.17+, Python 3.10+, a Supabase project and a Gemini API key.

```bash
git clone https://github.com/usmanibrahim17/ai-support-widget && cd ai-support-widget
npm install
python -m venv venv
```

1. Run [`supabase/schema.sql`](supabase/schema.sql) in the Supabase SQL editor.
2. Copy `.env.local.example` to `.env.local` and set `NEXT_PUBLIC_SUPABASE_URL` and `NEXT_PUBLIC_SUPABASE_ANON_KEY`. Set both `NEXT_PUBLIC_API_URL` and `NEXT_PUBLIC_WIDGET_URL` to `http://localhost:3000`.
3. Create `.env` with `SUPABASE_URL`, `SUPABASE_SERVICE_KEY` and `GEMINI_API_KEY`.
4. Run `npm run dev`. It installs the Python requirements into `venv` and starts Next.js and FastAPI together.
5. Sign up at http://localhost:3000/login, save your business profile (required before adding documents), then add a document.
6. To try the widget on the sample bakery page, put your business id in the script tag at the bottom of `public/demo/index.html` and open http://localhost:3000/demo/index.html.

## License

MIT. Originally based on the [Next.js FastAPI starter](https://github.com/digitros/nextjs-fastapi) (© 2023 Diego Valdez); see [LICENSE](LICENSE).
