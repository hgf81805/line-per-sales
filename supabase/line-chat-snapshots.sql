create table public.line_chat_snapshots (
  device_id uuid not null,
  user_id uuid not null,
  kind text not null check (kind in ('direct','group')),
  captured_at timestamptz not null,
  chats jsonb not null check (
    jsonb_typeof(chats) = 'array' and jsonb_array_length(chats) <= 30
    and octet_length(chats::text) <= 65000
  ),
  primary key (device_id, kind),
  foreign key (device_id, user_id)
    references public.line_remote_devices(id, user_id) on delete cascade
);
alter table public.line_chat_snapshots enable row level security;
revoke all on public.line_chat_snapshots from public, anon, authenticated;
grant select, insert, update on public.line_chat_snapshots to authenticated;
create policy line_chat_snapshots_owner on public.line_chat_snapshots
  for all to authenticated
  using ((select auth.uid()) = user_id
    and coalesce((select (auth.jwt()->>'is_anonymous')::boolean), false) = false)
  with check ((select auth.uid()) = user_id
    and coalesce((select (auth.jwt()->>'is_anonymous')::boolean), false) = false);
