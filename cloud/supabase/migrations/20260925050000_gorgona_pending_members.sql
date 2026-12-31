-- Access granted ahead of the account: an e-mail the owner lets in gets its membership (and, for
-- an operator, its cameras) the moment Supabase Auth creates that user - by an invite or a first
-- sign-in. Nobody has to come back and run SQL after the invite.
--
-- The table is invisible to the API roles (RLS on, no policy, no grants). The trigger never
-- blocks a sign-up: any error in this bookkeeping is swallowed and the account is still created.

create table public.gorgona_pending_members (
    site_id uuid not null references public.gorgona_sites (site_id) on delete cascade,
    email text not null check (email = lower(email) and email ~ '^[^@\s]+@[^@\s]+$'),
    role text not null check (role in ('owner', 'operator')),
    cameras text[] not null default '{}'
        check (role = 'operator' or cardinality(cameras) = 0),
    created_at timestamptz not null default now(),
    primary key (site_id, email)
);
alter table public.gorgona_pending_members enable row level security;
revoke all on table public.gorgona_pending_members from anon, authenticated;

create function gorgona_private.claim_pending_membership()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    if new.email is null then
        return new;
    end if;
    begin
        insert into public.gorgona_site_members (site_id, user_id, role)
        select p.site_id, new.id, p.role
        from public.gorgona_pending_members p
        where p.email = lower(new.email)
        on conflict (site_id, user_id) do nothing;

        insert into public.gorgona_camera_grants (site_id, user_id, camera_id)
        select p.site_id, new.id, c.camera_id
        from public.gorgona_pending_members p
        cross join lateral unnest(p.cameras) as c (camera_id)
        where p.email = lower(new.email) and p.role = 'operator'
        on conflict do nothing;

        delete from public.gorgona_pending_members where email = lower(new.email);
    exception when others then
        -- The feed's bookkeeping must never stand between a person and their account.
        null;
    end;
    return new;
end;
$$;

revoke all on function gorgona_private.claim_pending_membership() from public, anon, authenticated;

create trigger gorgona_claim_pending_membership
    after insert or update of email on auth.users
    for each row execute function gorgona_private.claim_pending_membership();
