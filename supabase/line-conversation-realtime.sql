do $$
begin
  if not exists (
    select 1 from pg_publication_tables
    where pubname = 'supabase_realtime' and schemaname = 'public' and tablename = 'line_remote_jobs'
  ) then
    alter publication supabase_realtime add table public.line_remote_jobs;
  end if;
end $$;
