-- Full schema + Row Level Security for the AI support widget.
-- Run once in the Supabase SQL editor (idempotent).
--
-- Tenancy model: one business == one auth.users row (businesses.id = auth.uid()).
-- * The dashboard talks to Postgres directly with the user's JWT, so every
--   table the dashboard reads is protected by RLS keyed on auth.uid().
-- * The FastAPI backend uses the service-role key (bypasses RLS) and therefore
--   enforces tenancy itself: it derives business_id from the verified JWT.
-- * Anonymous (widget) traffic has NO direct table access; it only reaches
--   data through the backend's /chat and /escalate endpoints.

create extension if not exists vector;

create table if not exists public.businesses (
  id uuid primary key references auth.users (id) on delete cascade,
  name text,
  description text,
  tone text,
  created_at timestamptz not null default now()
);

create table if not exists public.documents (
  id uuid primary key default gen_random_uuid(),
  business_id uuid not null references public.businesses (id) on delete cascade,
  title text,
  source_type text not null check (source_type in ('text', 'pdf', 'url')),
  raw_content text not null,
  created_at timestamptz not null default now()
);
create index if not exists documents_business_idx on public.documents (business_id);

create table if not exists public.chunks (
  id uuid primary key default gen_random_uuid(),
  document_id uuid not null references public.documents (id) on delete cascade,
  content text not null,
  embedding vector(768)
);
create index if not exists chunks_document_idx on public.chunks (document_id);

create table if not exists public.chat_logs (
  id uuid primary key default gen_random_uuid(),
  business_id uuid not null references public.businesses (id) on delete cascade,
  question text not null,
  answer text not null,
  was_escalated boolean not null default false,
  created_at timestamptz not null default now()
);
create index if not exists chat_logs_business_idx on public.chat_logs (business_id, created_at desc);

create table if not exists public.escalations (
  id uuid primary key default gen_random_uuid(),
  chat_log_id uuid not null references public.chat_logs (id) on delete cascade,
  visitor_email text not null,
  created_at timestamptz not null default now()
);

-- ---------------------------------------------------------------- RLS
alter table public.businesses  enable row level security;
alter table public.documents   enable row level security;
alter table public.chunks      enable row level security;
alter table public.chat_logs   enable row level security;
alter table public.escalations enable row level security;

-- No policy for anon => anon gets nothing. Authenticated users only see their own rows.
drop policy if exists "own business" on public.businesses;
create policy "own business" on public.businesses
  for all to authenticated
  using (id = auth.uid()) with check (id = auth.uid());

drop policy if exists "own documents" on public.documents;
create policy "own documents" on public.documents
  for all to authenticated
  using (business_id = auth.uid()) with check (business_id = auth.uid());

drop policy if exists "own chunks" on public.chunks;
create policy "own chunks" on public.chunks
  for all to authenticated
  using (exists (select 1 from public.documents d
                 where d.id = chunks.document_id and d.business_id = auth.uid()))
  with check (exists (select 1 from public.documents d
                      where d.id = chunks.document_id and d.business_id = auth.uid()));

-- Chat logs are written by the backend (service role); owners may only read/delete.
drop policy if exists "own chat logs" on public.chat_logs;
create policy "own chat logs" on public.chat_logs
  for select to authenticated using (business_id = auth.uid());

drop policy if exists "own escalations" on public.escalations;
create policy "own escalations" on public.escalations
  for select to authenticated
  using (exists (select 1 from public.chat_logs l
                 where l.id = escalations.chat_log_id and l.business_id = auth.uid()));

-- ---------------------------------------------------------------- vector search
-- SECURITY INVOKER (default): runs with the caller's RLS. The backend calls it with the
-- service role and always passes the business id. Not callable by anon/authenticated
-- clients, so nobody can search another tenant's embeddings.
create or replace function public.match_chunks(
  query_embedding vector(768),
  match_count int default 3,
  filter_business_id uuid default null
)
returns table (id uuid, document_id uuid, content text, similarity double precision)
language sql stable
as $$
  select c.id, c.document_id, c.content,
         1 - (c.embedding <=> query_embedding) as similarity
  from public.chunks as c
  join public.documents as d on d.id = c.document_id
  where c.embedding is not null
    and d.business_id = filter_business_id
  order by c.embedding <=> query_embedding
  limit least(greatest(match_count, 1), 10);
$$;

revoke execute on function public.match_chunks(vector, int, uuid) from public, anon, authenticated;
grant  execute on function public.match_chunks(vector, int, uuid) to service_role;
