create function public.line_claim_job(p_device_id uuid, p_conversation_only boolean)
returns setof public.line_remote_jobs
language sql security invoker set search_path = '' as $$
  update public.line_remote_jobs j
  set status = 'processing', claim_id = gen_random_uuid()
  where j.id = (
    select q.id from public.line_remote_jobs q
    join public.line_remote_devices d on d.id = q.device_id and d.user_id = q.user_id
    where q.device_id = p_device_id and q.user_id = (select auth.uid())
      and d.enabled and q.status = 'pending' and q.deadline > now()
      and (q.action = 'conversation' and not (q.payload ?| array['summarize','reply_purpose'])) = p_conversation_only
    order by q.created_at, q.id
    for update of q skip locked limit 1
  )
  returning j.*;
$$;
revoke all on function public.line_claim_job(uuid, boolean) from public, anon;
grant execute on function public.line_claim_job(uuid, boolean) to authenticated;
