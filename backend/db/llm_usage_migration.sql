-- ============================================================
-- Per-user daily quota for the routes that call an LLM (Gemini).
--
-- One row per (user, route group, UTC day). The backend calls
-- public.consume_llm_quota(...) BEFORE every model call; the function
-- increments the counter and says whether the call is allowed, in ONE
-- statement, so parallel requests (on one server or many) cannot both slip
-- past the limit. Nothing is kept in process memory.
--
-- Route groups and their limits live in backend/app/services/llm_quota.py
-- (LLM_DAILY_LIMIT_* environment variables). The limit is passed in on each
-- call, so changing it never needs a migration.
--
-- Run AFTER db/migrations.sql. Idempotent.
-- ============================================================

create table if not exists public.llm_usage_daily (
  -- No foreign key on purpose: a signed-in user whose profiles row has not
  -- been created yet must still be metered, not fail with a 500.
  user_id     uuid        not null,
  route_group text        not null,
  usage_date  date        not null,   -- UTC day
  call_count  integer     not null default 0 check (call_count >= 0),
  updated_at  timestamptz not null default now(),
  primary key (user_id, route_group, usage_date)
);

alter table public.llm_usage_daily enable row level security;
-- No policies: only the service-role backend reads or writes this table.


-- consume_llm_quota — count one call and say whether it is allowed.
--
--   * First call of the day for this user + group: inserts call_count = 1.
--   * Later calls: increments only while call_count < p_limit. The
--     ON CONFLICT ... DO UPDATE ... WHERE takes the row lock and re-checks
--     the condition against the latest committed count, so two concurrent
--     requests at count = limit - 1 cannot both succeed.
--   * At the limit: nothing is written; returns allowed = false.
--
-- Returns one row: (allowed boolean, used integer) where `used` is the count
-- for the day after this call (or the current count when refused).
create or replace function public.consume_llm_quota(
  p_user_id     uuid,
  p_route_group text,
  p_usage_date  date,
  p_limit       integer
)
returns table (allowed boolean, used integer)
language plpgsql
security definer
set search_path = public
as $$
declare
  v_count integer;
begin
  if p_limit is null or p_limit <= 0 then
    select coalesce(max(d.call_count), 0) into v_count
      from public.llm_usage_daily d
     where d.user_id = p_user_id and d.route_group = p_route_group and d.usage_date = p_usage_date;
    return query select false, v_count;
    return;
  end if;

  insert into public.llm_usage_daily as d (user_id, route_group, usage_date, call_count)
  values (p_user_id, p_route_group, p_usage_date, 1)
  on conflict (user_id, route_group, usage_date)
  do update set call_count = d.call_count + 1, updated_at = now()
     where d.call_count < p_limit
  returning d.call_count into v_count;

  if v_count is not null then
    return query select true, v_count;
    return;
  end if;

  -- The row exists and is already at the limit.
  select d.call_count into v_count
    from public.llm_usage_daily d
   where d.user_id = p_user_id and d.route_group = p_route_group and d.usage_date = p_usage_date;
  return query select false, v_count;
end;
$$;

-- Only the backend (service role) may call it — a user token must not be
-- able to spend or inspect someone else's quota through PostgREST.
revoke all on function public.consume_llm_quota(uuid, text, date, integer) from public, anon, authenticated;
grant execute on function public.consume_llm_quota(uuid, text, date, integer) to service_role;
