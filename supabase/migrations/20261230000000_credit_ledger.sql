-- Clipora credit ledger: every grant/deduction/refund is an append-only row.
-- Balance = sum(delta) for the user (matched by auth user id OR email, so a
-- checkout completed before sign-in still lands on the same account).
create extension if not exists pgcrypto;

create table if not exists public.credit_ledger (
  id uuid primary key default gen_random_uuid(),
  user_id uuid references auth.users(id) on delete set null,
  email text,
  delta integer not null check (delta <> 0),
  reason text not null,
  job_id text,
  idempotency_key text not null unique,
  balance_after integer,
  created_at timestamptz not null default now(),
  check (user_id is not null or email is not null)
);
create index if not exists credit_ledger_user_idx on public.credit_ledger(user_id);
create index if not exists credit_ledger_email_idx on public.credit_ledger(lower(email));
create index if not exists credit_ledger_job_idx on public.credit_ledger(job_id);

alter table public.credit_ledger enable row level security;
drop policy if exists "users read own credit ledger" on public.credit_ledger;
create policy "users read own credit ledger" on public.credit_ledger
  for select to authenticated
  using (auth.uid() = user_id or lower(email) = lower(coalesce(auth.jwt() ->> 'email', '')));
-- No insert/update/delete policies: only the service role (backend) writes.

create or replace function public.credit_balance(p_user_id uuid, p_email text)
returns integer language sql stable security definer set search_path = public as $$
  select coalesce(sum(delta), 0)::integer from public.credit_ledger
  where (p_user_id is not null and user_id = p_user_id)
     or (p_email is not null and lower(email) = lower(p_email));
$$;

create or replace function public.grant_credits(
  p_user_id uuid, p_email text, p_amount integer, p_reason text,
  p_idempotency_key text, p_job_id text default null)
returns jsonb language plpgsql security definer set search_path = public as $$
declare v_balance integer; v_existing public.credit_ledger%rowtype;
begin
  if p_amount is null or p_amount <= 0 then raise exception 'amount must be positive'; end if;
  perform pg_advisory_xact_lock(hashtext(coalesce(p_user_id::text, lower(p_email))));
  select * into v_existing from public.credit_ledger where idempotency_key = p_idempotency_key;
  if found then
    return jsonb_build_object('ok', true, 'granted', false,
      'balance', public.credit_balance(p_user_id, p_email));
  end if;
  v_balance := public.credit_balance(p_user_id, p_email) + p_amount;
  insert into public.credit_ledger(user_id, email, delta, reason, job_id, idempotency_key, balance_after)
  values (p_user_id, lower(p_email), p_amount, p_reason, p_job_id, p_idempotency_key, v_balance);
  return jsonb_build_object('ok', true, 'granted', true, 'balance', v_balance);
end $$;

create or replace function public.deduct_credits(
  p_user_id uuid, p_email text, p_amount integer, p_job_id text)
returns jsonb language plpgsql security definer set search_path = public as $$
declare v_balance integer; v_existing public.credit_ledger%rowtype;
begin
  if p_amount is null or p_amount <= 0 then raise exception 'amount must be positive'; end if;
  if p_job_id is null or p_job_id = '' then raise exception 'job_id required'; end if;
  -- Serialize per account so concurrent jobs cannot spend the same credits.
  perform pg_advisory_xact_lock(hashtext(coalesce(p_user_id::text, lower(p_email))));
  select * into v_existing from public.credit_ledger
   where idempotency_key = 'deduct:' || p_job_id;
  if found then
    return jsonb_build_object('ok', true, 'already_charged', true,
      'balance', public.credit_balance(p_user_id, p_email));
  end if;
  v_balance := public.credit_balance(p_user_id, p_email);
  if v_balance < p_amount then
    return jsonb_build_object('ok', false, 'balance', v_balance, 'required', p_amount);
  end if;
  v_balance := v_balance - p_amount;
  insert into public.credit_ledger(user_id, email, delta, reason, job_id, idempotency_key, balance_after)
  values (p_user_id, lower(p_email), -p_amount, 'clip_job', p_job_id, 'deduct:' || p_job_id, v_balance);
  return jsonb_build_object('ok', true, 'already_charged', false, 'balance', v_balance);
end $$;

revoke all on function public.credit_balance(uuid, text) from public, anon, authenticated;
revoke all on function public.grant_credits(uuid, text, integer, text, text, text) from public, anon, authenticated;
revoke all on function public.deduct_credits(uuid, text, integer, text) from public, anon, authenticated;
grant execute on function public.credit_balance(uuid, text) to service_role;
grant execute on function public.grant_credits(uuid, text, integer, text, text, text) to service_role;
grant execute on function public.deduct_credits(uuid, text, integer, text) to service_role;
