-- Max Clipper site + admin dashboard - Supabase schema
-- 1. Create a free project at https://supabase.com
-- 2. Open SQL Editor -> New query -> paste this whole file -> Run
-- 3. In Authentication -> Providers -> Email, make sure Email is enabled
-- 4. Create your admin user in Authentication -> Users -> Add user
-- 5. Change the email in the last INSERT below to YOUR admin email and run it again

create table if not exists public.admin_emails (
  email text primary key
);

create table if not exists public.profiles (
  id uuid primary key references auth.users(id) on delete cascade,
  email text,
  plan text not null default 'free',
  credits integer not null default 3,
  created_at timestamptz not null default now()
);

create table if not exists public.events (
  id bigint generated always as identity primary key,
  created_at timestamptz not null default now(),
  event_type text not null,
  user_id text,
  metadata jsonb not null default '{}'::jsonb
);

create table if not exists public.payments (
  id bigint generated always as identity primary key,
  created_at timestamptz not null default now(),
  reference text unique,
  user_id uuid,
  amount numeric not null default 0,
  currency text not null default 'NGN',
  status text not null default 'pending',
  plan text
);

create table if not exists public.waitlist (
  id bigint generated always as identity primary key,
  created_at timestamptz not null default now(),
  email text not null unique
);

create index if not exists events_created_at_idx on public.events (created_at desc);
create index if not exists events_type_idx on public.events (event_type);

-- Security-definer helper avoids recursive RLS checks.
create or replace function public.is_admin()
returns boolean
language sql
security definer
set search_path = public
stable
as $$
  select exists (
    select 1 from public.admin_emails
    where email = auth.jwt() ->> 'email'
  );
$$;

alter table public.admin_emails enable row level security;
alter table public.profiles enable row level security;
alter table public.events enable row level security;
alter table public.payments enable row level security;
alter table public.waitlist enable row level security;

-- Only emails listed in admin_emails can read admin data.
drop policy if exists "admin reads admin emails" on public.admin_emails;
create policy "admin reads admin emails" on public.admin_emails
  for select to authenticated
  using (public.is_admin());

drop policy if exists "admin reads profiles" on public.profiles;
create policy "admin reads profiles" on public.profiles
  for select to authenticated
  using (public.is_admin());

drop policy if exists "admin reads events" on public.events;
create policy "admin reads events" on public.events
  for select to authenticated
  using (public.is_admin());

drop policy if exists "admin reads payments" on public.payments;
create policy "admin reads payments" on public.payments
  for select to authenticated
  using (public.is_admin());

drop policy if exists "admin reads waitlist" on public.waitlist;
create policy "admin reads waitlist" on public.waitlist
  for select to authenticated
  using (public.is_admin());

-- Visitors can join the waiting list, but cannot read other people's emails.
drop policy if exists "anyone can join waitlist" on public.waitlist;
create policy "anyone can join waitlist" on public.waitlist
  for insert to anon, authenticated
  with check (true);

grant usage on schema public to anon, authenticated;
grant insert on public.waitlist to anon, authenticated;

-- IMPORTANT: replace this with your own email, then run just this line.
insert into public.admin_emails (email)
values ('you@example.com')
on conflict (email) do nothing;
