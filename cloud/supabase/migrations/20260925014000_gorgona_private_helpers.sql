-- The membership helpers the policies call move out of the API schema.
--
-- In public they were also callable as /rest/v1/rpc/... by any signed-in user. They only ever
-- answered about the caller, but nothing needs them there (Supabase advisor 0029). In a schema the
-- API does not expose, policies (and Realtime, which checks them as the subscriber) still call
-- them; nobody can call them directly.

create schema if not exists gorgona_private;
revoke all on schema gorgona_private from public;
grant usage on schema gorgona_private to authenticated;

create function gorgona_private.is_site_member(p_site uuid)
returns boolean
language sql stable security definer
set search_path = ''
as $$
    select exists (
        select 1 from public.gorgona_site_members m
        where m.site_id = p_site and m.user_id = (select auth.uid()));
$$;

create function gorgona_private.is_site_owner(p_site uuid)
returns boolean
language sql stable security definer
set search_path = ''
as $$
    select exists (
        select 1 from public.gorgona_site_members m
        where m.site_id = p_site and m.user_id = (select auth.uid()) and m.role = 'owner');
$$;

create function gorgona_private.can_view_camera(p_site uuid, p_camera text)
returns boolean
language sql stable security definer
set search_path = ''
as $$
    select exists (
        select 1 from public.gorgona_site_members m
        where m.site_id = p_site and m.user_id = (select auth.uid())
          and (m.role = 'owner' or exists (
              select 1 from public.gorgona_camera_grants g
              where g.site_id = p_site and g.user_id = m.user_id and g.camera_id = p_camera)));
$$;

revoke all on function gorgona_private.is_site_member(uuid), gorgona_private.is_site_owner(uuid),
    gorgona_private.can_view_camera(uuid, text) from public, anon;
grant execute on function gorgona_private.is_site_member(uuid),
    gorgona_private.is_site_owner(uuid), gorgona_private.can_view_camera(uuid, text)
    to authenticated;

alter policy "members read their sites" on public.gorgona_sites
    using (gorgona_private.is_site_member(site_id));
alter policy "own membership, or the owner reads all" on public.gorgona_site_members
    using (user_id = (select auth.uid()) or gorgona_private.is_site_owner(site_id));
alter policy "own grants, or the owner reads all" on public.gorgona_camera_grants
    using (user_id = (select auth.uid()) or gorgona_private.is_site_owner(site_id));
alter policy "owners read their nodes" on public.gorgona_nodes
    using (gorgona_private.is_site_owner(site_id));
alter policy "cameras the reader may see" on public.gorgona_cameras
    using (gorgona_private.can_view_camera(site_id, camera_id));
alter policy "events of cameras the reader may see" on public.gorgona_events
    using (gorgona_private.can_view_camera(site_id, camera_id));

drop function public.gorgona_is_site_member(uuid);
drop function public.gorgona_is_site_owner(uuid);
drop function public.gorgona_can_view_camera(uuid, text);
