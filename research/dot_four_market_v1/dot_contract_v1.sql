-- Candidate migration. Apply only after provisioning dedicated principals and reviewing RLS.
begin;
create schema if not exists dot_private_v1;
revoke all on schema dot_private_v1 from public, anon, authenticated, service_role;
create table if not exists dot_private_v1.principals (
  subject uuid not null references auth.users(id),
  role text not null check (role in ('publisher','reader_public','reader_brief','hamilton')),
  primary key(subject,role)
);
revoke all on dot_private_v1.principals from public, anon, authenticated, service_role;
create or replace function dot_private_v1.has_role(wanted text)
returns boolean language sql stable security definer set search_path = ''
as $$ select exists(select 1 from dot_private_v1.principals p
   where p.subject=auth.uid() and p.role=wanted) $$;
revoke all on function dot_private_v1.has_role(text) from public, anon, service_role;
grant usage on schema dot_private_v1 to authenticated;
grant execute on function dot_private_v1.has_role(text) to authenticated;

create table if not exists public.dot_projection_v1 (
 id text primary key check (id ~ '^[0-9a-f]{64}$'),
 sha256 text not null check (sha256 ~ '^[0-9a-f]{64}$'),
 timeline text not null check(timeline in ('HISTORICAL','FORWARD')),
 account text not null check(account in ('A1','A2','B1','B2')),
 scope text not null check(scope in ('PUBLIC','BRIEF')),
 body jsonb not null,
 inserted_at timestamptz not null default now(),
 check (account not in ('A1','B1') or scope='PUBLIC'),
 check (body ?& array['schema','id','sha256','timeline','account','scope','occurred_at','available_at','payload']),
 check (body->>'schema'='dot-projection-v1' and body->>'id'=id
    and body->>'sha256'=sha256 and body->>'timeline'=timeline
    and body->>'account'=account and body->>'scope'=scope),
 check ((body->>'occurred_at')::timestamptz <= (body->>'available_at')::timestamptz
    and (body->>'available_at')::timestamptz <= inserted_at)
);
alter table public.dot_projection_v1 enable row level security;
alter table public.dot_projection_v1 force row level security;
revoke all on public.dot_projection_v1 from public, anon, authenticated, service_role;
grant select,insert on public.dot_projection_v1 to authenticated;
create policy dot_projection_insert on public.dot_projection_v1 for insert to authenticated
 with check (dot_private_v1.has_role('publisher'));
create policy dot_projection_read on public.dot_projection_v1 for select to authenticated using (
 dot_private_v1.has_role('publisher') or dot_private_v1.has_role('reader_brief')
 or (scope='PUBLIC' and dot_private_v1.has_role('reader_public'))
);

create table if not exists public.dot_hamilton_inbox_v1 (
 id uuid primary key, submitted_by uuid not null default auth.uid() references auth.users(id),
 message text not null check(length(message) between 1 and 10000),
 available_at timestamptz not null default now(), source_ref text not null
);
alter table public.dot_hamilton_inbox_v1 enable row level security;
alter table public.dot_hamilton_inbox_v1 force row level security;
revoke all on public.dot_hamilton_inbox_v1 from public, anon, authenticated, service_role;
grant select,insert on public.dot_hamilton_inbox_v1 to authenticated;
create policy dot_inbox_insert on public.dot_hamilton_inbox_v1 for insert to authenticated
 with check (dot_private_v1.has_role('hamilton') and submitted_by=auth.uid()
             and available_at<=now());
create policy dot_inbox_read on public.dot_hamilton_inbox_v1 for select to authenticated using (
 dot_private_v1.has_role('publisher') or
 (dot_private_v1.has_role('hamilton') and submitted_by=auth.uid())
);
-- No update/delete policy. Provision subjects separately after verifying identity.
commit;
