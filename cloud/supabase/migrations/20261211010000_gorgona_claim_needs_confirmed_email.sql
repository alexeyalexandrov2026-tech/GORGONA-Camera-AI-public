-- Access granted ahead of time to an e-mail address went to whoever created an account with that
-- address, confirmed or not. With e-mail confirmation on, a stranger could sign up as the invited
-- person and take their place before they ever saw the invitation. The claim now waits until
-- Supabase has confirmed the address (auth.users.email_confirmed_at), and also runs when that
-- confirmation arrives later, not only when the row is created.

create or replace function gorgona_private.claim_pending_membership()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    if new.email is null or new.email_confirmed_at is null then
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

revoke all on function gorgona_private.claim_pending_membership() from public, anon, authenticated;

drop trigger if exists gorgona_claim_pending_membership on auth.users;
create trigger gorgona_claim_pending_membership
    after insert or update of email, email_confirmed_at on auth.users
    for each row execute function gorgona_private.claim_pending_membership();
