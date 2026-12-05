-- Street research library: one row per collected document (bank / asset-manager /
-- central-bank research). Written only by street_research.py with the service key.
-- Originals and extracted text live in the private storage bucket "street";
-- only the derived card (summary, calls) is exported to outputs/street_research.json.
create table if not exists public.street_docs (
  id            bigserial primary key,
  url           text not null unique,
  institution   text not null,
  title         text,
  subtype       text,               -- outlook | report | article | podcast | central_bank
  parent_url    text,               -- the article page a PDF was linked from
  published     date,
  status        text not null default 'new',  -- new | fetched | thin | gated | failed | skipped
  error         text,
  sha256_16     text,
  words         integer,
  storage_path  text,
  text_path     text,
  card          jsonb,
  card_model    text,
  carded_at     timestamptz,
  discovered_at timestamptz not null default now(),
  fetched_at    timestamptz
);
create index if not exists street_docs_status_idx on public.street_docs (status);
create index if not exists street_docs_pub_idx on public.street_docs (published desc);
alter table public.street_docs enable row level security;   -- no policies: service key only

insert into storage.buckets (id, name, public)
values ('street', 'street', false)
on conflict (id) do nothing;

-- signed-in, allow-listed users (px_is_allowed) can read the bucket: the app opens PDFs through signed links
drop policy if exists street_read on storage.objects;
create policy street_read on storage.objects for select to authenticated
  using (bucket_id = 'street' and public.px_is_allowed());
