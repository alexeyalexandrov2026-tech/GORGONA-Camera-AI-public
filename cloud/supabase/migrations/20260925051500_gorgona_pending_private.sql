-- The pending-members table moves out of the API schema: nothing outside the database ever reads
-- it, and in gorgona_private the API cannot even name it (Supabase advisor 0008 is then moot).

alter table public.gorgona_pending_members set schema gorgona_private;

create or replace function gorgona_private.claim_pending_membership()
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
        from gorgona_private.gorgona_pending_members p
        where p.email = lower(new.email)
        on conflict (site_id, user_id) do nothing;

        insert into public.gorgona_camera_grants (site_id, user_id, camera_id)
        select p.site_id, new.id, c.camera_id
        from gorgona_private.gorgona_pending_members p
        cross join lateral unnest(p.cameras) as c (camera_id)
        where p.email = lower(new.email) and p.role = 'operator'
        on conflict do nothing;

        delete from gorgona_private.gorgona_pending_members where email = lower(new.email);
    exception when others then
        -- The feed's bookkeeping must never stand between a person and their account.
        null;
    end;
    return new;
end;
$$;
