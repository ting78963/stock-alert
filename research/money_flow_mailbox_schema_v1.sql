-- Reference only: applied in 3 migrations to the separate research project; not a production installer.
begin;
create table public.money_flow_mailbox (
  transfer_id text primary key check (length(transfer_id) between 1 and 100),
  digest text not null check (digest ~ '^[0-9a-f]{64}$'),
  envelope jsonb not null,
  created_at timestamptz not null default clock_timestamp(),
  acked_at timestamptz,
  constraint mailbox_envelope_identity check ((
    jsonb_typeof(envelope) = 'object' and
    envelope->>'schema' = 'money-flow-handoff-v1' and
    envelope->>'transfer_id' = transfer_id and envelope->>'digest' = digest and
    envelope->>'kind' in ('B','DELIVERY') and jsonb_typeof(envelope->'payload') = 'object'
  ) is true),
  constraint mailbox_envelope_size check (octet_length(envelope::text) <= 256000),
  constraint mailbox_ack_order check (acked_at is null or acked_at >= created_at)
);
create index money_flow_mailbox_pending on public.money_flow_mailbox (created_at, transfer_id) where acked_at is null;
alter table public.money_flow_mailbox enable row level security;
alter table public.money_flow_mailbox force row level security;
revoke all on table public.money_flow_mailbox from public, anon, authenticated, service_role;
commit;

begin;
create schema money_flow_private;
revoke all on schema money_flow_private from public, anon, authenticated, service_role;
grant usage on schema money_flow_private to authenticated;
create table money_flow_private.principals (
  user_id uuid primary key,
  access_kind text not null check (access_kind in ('publisher','consumer'))
);
alter table money_flow_private.principals enable row level security;
alter table money_flow_private.principals force row level security;
revoke all on money_flow_private.principals from public, anon, authenticated, service_role;
grant select on money_flow_private.principals to authenticated;
create policy principals_own_read on money_flow_private.principals
  for select to authenticated using (user_id = (select auth.uid()));
grant select on public.money_flow_mailbox to authenticated;
grant insert (transfer_id,digest,envelope) on public.money_flow_mailbox to authenticated;
grant update (acked_at) on public.money_flow_mailbox to authenticated;
create policy mailbox_read on public.money_flow_mailbox for select to authenticated
  using (exists (select 1 from money_flow_private.principals p where p.user_id=(select auth.uid()) and p.access_kind in ('publisher','consumer')));
create policy mailbox_publish on public.money_flow_mailbox for insert to authenticated
  with check (acked_at is null and exists (select 1 from money_flow_private.principals p where p.user_id=(select auth.uid()) and p.access_kind='publisher'));
create policy mailbox_consume_ack on public.money_flow_mailbox for update to authenticated
  using (acked_at is null and exists (select 1 from money_flow_private.principals p where p.user_id=(select auth.uid()) and p.access_kind='consumer'))
  with check (acked_at is not null and exists (select 1 from money_flow_private.principals p where p.user_id=(select auth.uid()) and p.access_kind='consumer'));
create function money_flow_private.stamp_ack() returns trigger
  language plpgsql security invoker set search_path=pg_catalog as $$
begin
  if new.acked_at is not null then
    new.acked_at := clock_timestamp();
  end if;
  return new;
end;
$$;
revoke all on function money_flow_private.stamp_ack() from public, anon, authenticated, service_role;
create trigger money_flow_ack_time before update of acked_at on public.money_flow_mailbox
  for each row execute function money_flow_private.stamp_ack();
commit;

begin;
alter table public.money_flow_mailbox drop constraint mailbox_envelope_identity, drop constraint mailbox_envelope_size;
alter table public.money_flow_mailbox alter column envelope type text using envelope::text;
alter table public.money_flow_mailbox add constraint mailbox_envelope_identity check ((
 jsonb_typeof(envelope::jsonb)='object' and
 envelope::jsonb->>'schema'='money-flow-handoff-v1' and
 envelope::jsonb->>'transfer_id'=transfer_id and envelope::jsonb->>'digest'=digest and
 envelope::jsonb->>'kind' in ('B','DELIVERY') and jsonb_typeof(envelope::jsonb->'payload')='object'
 ) is true);
alter table public.money_flow_mailbox add constraint mailbox_envelope_size check (octet_length(envelope)<=240000);
commit;
