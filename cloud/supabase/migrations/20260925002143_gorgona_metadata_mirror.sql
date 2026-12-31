-- GORGONA cloud feed: event metadata mirrored from the PC, for the people the owner lets in.
--
-- The PC stays the record; this is a read-only copy for phones and other devices. It holds no
-- pictures, clips, file paths, plates or written descriptions - only what the PC's allowlist
-- (storage/db.py, _cloud_projection) sends: camera, type, severity, times, detector labels and
-- the threat level.
--
-- Writes come only through gorgona_ingest(), called by the Cloudflare Worker with the secret key
-- after it has matched the node credential to a node_id. Browsers read through RLS and write
-- nothing: no insert, update or delete is granted or allowed by any policy.
--
-- Access: an owner sees every camera of the site; an operator sees only the cameras granted to
-- them. Membership and grants are managed by the owner with the service role (SQL editor), not
-- from a browser.

-- -- objects -------------------------------------------------------------------------------------
create table public.gorgona_sites (
    site_id uuid primary key default gen_random_uuid(),
    name text not null check (char_length(name) between 1 and 100),
    created_at timestamptz not null default now()
);

create table public.gorgona_site_members (
    site_id uuid not null references public.gorgona_sites (site_id) on delete cascade,
    user_id uuid not null references auth.users (id) on delete cascade,
    role text not null check (role in ('owner', 'operator')),
    created_at timestamptz not null default now(),
    primary key (site_id, user_id)
);
create index gorgona_site_members_user on public.gorgona_site_members (user_id);

create table public.gorgona_camera_grants (
    site_id uuid not null,
    user_id uuid not null,
    camera_id text not null check (camera_id ~ '^[a-z0-9][a-z0-9_-]{0,63}$'),
    created_at timestamptz not null default now(),
    primary key (site_id, user_id, camera_id),
    foreign key (site_id, user_id)
        references public.gorgona_site_members (site_id, user_id) on delete cascade
);
create index gorgona_camera_grants_user on public.gorgona_camera_grants (user_id);

-- A PC that sends events. Its credential is not here: the Worker keeps only a SHA-256 of it and
-- maps that to node_id, so a leak of this database cannot be replayed as a node.
create table public.gorgona_nodes (
    node_id uuid primary key default gen_random_uuid(),
    site_id uuid not null references public.gorgona_sites (site_id) on delete cascade,
    name text not null default 'GORGONA PC' check (char_length(name) between 1 and 100),
    enabled boolean not null default true,
    last_seen_at timestamptz,
    pending integer check (pending >= 0),
    oldest_pending_s real check (oldest_pending_s >= 0),
    created_at timestamptz not null default now()
);
create index gorgona_nodes_site on public.gorgona_nodes (site_id);

create table public.gorgona_cameras (
    site_id uuid not null references public.gorgona_sites (site_id) on delete cascade,
    camera_id text not null check (camera_id ~ '^[a-z0-9][a-z0-9_-]{0,63}$'),
    first_seen_at timestamptz not null default now(),
    primary key (site_id, camera_id)
);

-- One row per event and node. A deletion on the PC leaves a tombstone (deleted, data cleared)
-- with its revision, so a late, older upload can never bring the event back.
create table public.gorgona_events (
    node_id uuid not null references public.gorgona_nodes (node_id) on delete cascade,
    event_id text not null check (event_id ~ '^[A-Za-z0-9_-]{8,64}$'),
    site_id uuid not null,
    camera_id text not null,
    revision bigint not null check (revision > 0),
    deleted boolean not null default false,
    type text check (type ~ '^[a-z][a-z_]{2,39}$'),
    severity text check (severity in ('info', 'warning', 'high', 'critical')),
    status text check (status in ('active', 'closed')),
    started_wall_ms bigint check (started_wall_ms > 0),
    ended_wall_ms bigint check (ended_wall_ms > 0),
    confidence real check (confidence between 0 and 1),
    object_class text check (object_class ~ '^[a-z][a-z ]{0,31}$'),
    objects jsonb not null default '[]'::jsonb
        check (jsonb_typeof(objects) = 'array' and jsonb_array_length(objects) <= 100),
    threat_level text check (threat_level in ('none', 'low', 'medium', 'high', 'critical')),
    has_snapshot boolean not null default false,
    has_clip boolean not null default false,
    updated_at timestamptz not null default now(),
    primary key (node_id, event_id),
    foreign key (site_id, camera_id)
        references public.gorgona_cameras (site_id, camera_id) on delete cascade,
    check (deleted or (type is not null and severity is not null and status is not null
                       and started_wall_ms is not null))
);
create index gorgona_events_feed on public.gorgona_events (site_id, started_wall_ms desc);
create index gorgona_events_camera
    on public.gorgona_events (site_id, camera_id, started_wall_ms desc);

-- -- who may see what ------------------------------------------------------------------------------
-- security definer: the policies below ask about membership without being subject to the
-- membership table's own policy (which would recurse). Each answers only about the caller.
create function public.gorgona_is_site_member(p_site uuid)
returns boolean
language sql stable security definer
set search_path = ''
as $$
    select exists (
        select 1 from public.gorgona_site_members m
        where m.site_id = p_site and m.user_id = (select auth.uid()));
$$;

create function public.gorgona_is_site_owner(p_site uuid)
returns boolean
language sql stable security definer
set search_path = ''
as $$
    select exists (
        select 1 from public.gorgona_site_members m
        where m.site_id = p_site and m.user_id = (select auth.uid()) and m.role = 'owner');
$$;

create function public.gorgona_can_view_camera(p_site uuid, p_camera text)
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

alter table public.gorgona_sites enable row level security;
alter table public.gorgona_site_members enable row level security;
alter table public.gorgona_camera_grants enable row level security;
alter table public.gorgona_nodes enable row level security;
alter table public.gorgona_cameras enable row level security;
alter table public.gorgona_events enable row level security;

create policy "members read their sites" on public.gorgona_sites
    for select to authenticated using (public.gorgona_is_site_member(site_id));
create policy "own membership, or the owner reads all" on public.gorgona_site_members
    for select to authenticated
    using (user_id = (select auth.uid()) or public.gorgona_is_site_owner(site_id));
create policy "own grants, or the owner reads all" on public.gorgona_camera_grants
    for select to authenticated
    using (user_id = (select auth.uid()) or public.gorgona_is_site_owner(site_id));
create policy "owners read their nodes" on public.gorgona_nodes
    for select to authenticated using (public.gorgona_is_site_owner(site_id));
create policy "cameras the reader may see" on public.gorgona_cameras
    for select to authenticated using (public.gorgona_can_view_camera(site_id, camera_id));
create policy "events of cameras the reader may see" on public.gorgona_events
    for select to authenticated using (public.gorgona_can_view_camera(site_id, camera_id));

-- Supabase's defaults grant everything on new public tables to anon and authenticated; RLS
-- would already refuse the writes, but nothing should even be attempted.
revoke all on table public.gorgona_sites, public.gorgona_site_members,
    public.gorgona_camera_grants, public.gorgona_nodes, public.gorgona_cameras,
    public.gorgona_events from anon, authenticated;
grant select on table public.gorgona_sites, public.gorgona_site_members,
    public.gorgona_camera_grants, public.gorgona_nodes, public.gorgona_cameras,
    public.gorgona_events to authenticated;

revoke all on function public.gorgona_is_site_member(uuid),
    public.gorgona_is_site_owner(uuid),
    public.gorgona_can_view_camera(uuid, text) from public, anon;
grant execute on function public.gorgona_is_site_member(uuid),
    public.gorgona_is_site_owner(uuid),
    public.gorgona_can_view_camera(uuid, text) to authenticated;

-- -- ingestion (the Worker only) ------------------------------------------------------------------
-- Applies a batch from one node. Each item is answered: "applied", "stale" (a newer revision is
-- already here - the node may forget it too) or "invalid" (it can never be accepted). An
-- unknown or disabled node is refused as a whole.
create function public.gorgona_ingest(p_node_id uuid, p_items jsonb,
                                      p_backlog jsonb default '{}'::jsonb)
returns jsonb
language plpgsql
set search_path = ''
as $$
declare
    v_site uuid;
    v_item jsonb;
    v_payload jsonb;
    v_event text;
    v_camera text;
    v_revision bigint;
    v_objects jsonb;
    v_status text;
    v_rows integer;
    v_results jsonb := '[]'::jsonb;
begin
    select n.site_id into v_site
    from public.gorgona_nodes n where n.node_id = p_node_id and n.enabled;
    if v_site is null then
        raise exception 'unknown or disabled node' using errcode = '42501';
    end if;
    if jsonb_typeof(p_items) is distinct from 'array' or jsonb_array_length(p_items) > 100 then
        raise exception 'items must be an array of at most 100' using errcode = '22023';
    end if;

    update public.gorgona_nodes set
        last_seen_at = now(),
        pending = case when jsonb_typeof(p_backlog -> 'pending') = 'number'
            then least(greatest((p_backlog ->> 'pending')::numeric, 0), 2147483647)::integer end,
        oldest_pending_s = case when jsonb_typeof(p_backlog -> 'oldest_age_s') = 'number'
            then least(greatest((p_backlog ->> 'oldest_age_s')::numeric, 0), 1e9)::real end
    where node_id = p_node_id;

    for v_item in select value from jsonb_array_elements(p_items) loop
        v_status := null;
        v_event := case when jsonb_typeof(v_item) = 'object' then v_item ->> 'event_id' end;
        begin
            if v_event is null or v_event !~ '^[A-Za-z0-9_-]{8,64}$'
               or jsonb_typeof(v_item -> 'revision') is distinct from 'number'
               or jsonb_typeof(v_item -> 'deleted') is distinct from 'boolean'
               or jsonb_typeof(v_item -> 'payload') is distinct from 'object' then
                v_status := 'invalid';
            else
                v_revision := (v_item ->> 'revision')::bigint;
                v_payload := v_item -> 'payload';
                v_camera := v_payload ->> 'camera_id';
                if v_revision <= 0 or v_camera is null
                   or v_camera !~ '^[a-z0-9][a-z0-9_-]{0,63}$' then
                    v_status := 'invalid';
                end if;
            end if;

            if v_status is null then
                insert into public.gorgona_cameras (site_id, camera_id)
                values (v_site, v_camera) on conflict do nothing;

                if (v_item ->> 'deleted')::boolean then
                    insert into public.gorgona_events as e
                        (node_id, event_id, site_id, camera_id, revision, deleted)
                    values (p_node_id, v_event, v_site, v_camera, v_revision, true)
                    on conflict (node_id, event_id) do update set
                        revision = excluded.revision, deleted = true,
                        camera_id = excluded.camera_id, type = null, severity = null,
                        status = null, started_wall_ms = null, ended_wall_ms = null,
                        confidence = null, object_class = null, objects = '[]'::jsonb,
                        threat_level = null, has_snapshot = false, has_clip = false,
                        updated_at = now()
                    where e.revision < excluded.revision;
                else
                    if jsonb_typeof(v_payload -> 'objects') is distinct from 'array' then
                        raise exception 'objects must be an array' using errcode = '22023';
                    end if;
                    -- Rebuilt, not copied: only a label and a confidence survive.
                    select coalesce(jsonb_agg(jsonb_build_object(
                               'label', o ->> 'label',
                               'confidence', least(greatest((o ->> 'confidence')::numeric, 0), 1))),
                           '[]'::jsonb)
                    into v_objects
                    from (select value as o from jsonb_array_elements(v_payload -> 'objects')
                          limit 101) objs;
                    if jsonb_array_length(v_objects) > 100 or exists (
                        select 1 from jsonb_array_elements(v_objects) x
                        where x ->> 'label' is null or x ->> 'label' !~ '^[a-z][a-z ]{0,31}$') then
                        raise exception 'bad objects' using errcode = '22023';
                    end if;

                    insert into public.gorgona_events as e
                        (node_id, event_id, site_id, camera_id, revision, deleted, type, severity,
                         status, started_wall_ms, ended_wall_ms, confidence, object_class,
                         objects, threat_level, has_snapshot, has_clip)
                    values (p_node_id, v_event, v_site, v_camera, v_revision, false,
                            v_payload ->> 'type', v_payload ->> 'severity',
                            v_payload ->> 'status', (v_payload ->> 'started_wall_ms')::bigint,
                            (v_payload ->> 'ended_wall_ms')::bigint,
                            (v_payload ->> 'confidence')::real, v_payload ->> 'object_class',
                            v_objects, v_payload ->> 'threat_level',
                            coalesce((v_payload ->> 'has_snapshot')::boolean, false),
                            coalesce((v_payload ->> 'has_clip')::boolean, false))
                    on conflict (node_id, event_id) do update set
                        revision = excluded.revision, deleted = false,
                        camera_id = excluded.camera_id, type = excluded.type,
                        severity = excluded.severity, status = excluded.status,
                        started_wall_ms = excluded.started_wall_ms,
                        ended_wall_ms = excluded.ended_wall_ms, confidence = excluded.confidence,
                        object_class = excluded.object_class, objects = excluded.objects,
                        threat_level = excluded.threat_level,
                        has_snapshot = excluded.has_snapshot, has_clip = excluded.has_clip,
                        updated_at = now()
                    where e.revision < excluded.revision;
                end if;
                get diagnostics v_rows = row_count;
                v_status := case when v_rows > 0 then 'applied' else 'stale' end;
            end if;
        exception when others then
            -- A failed check or cast: this item can never be accepted as it is.
            v_status := 'invalid';
        end;
        v_results := v_results || jsonb_build_array(jsonb_build_object(
            'event_id', v_event, 'revision', v_item -> 'revision', 'status', v_status));
    end loop;
    return jsonb_build_object('results', v_results);
end;
$$;

revoke all on function public.gorgona_ingest(uuid, jsonb, jsonb) from public, anon, authenticated;
grant execute on function public.gorgona_ingest(uuid, jsonb, jsonb) to service_role;

-- -- setting up a house (SQL editor / service role only) ------------------------------------------
-- Creates the site, makes an existing Supabase Auth user its owner and registers one node.
-- Returns the node_id to put next to the credential's fingerprint in the Worker's NODE_KEYS.
create function public.gorgona_setup_site(p_site_name text, p_owner_email text,
                                          p_node_name text default 'GORGONA PC')
returns jsonb
language plpgsql
-- Definer: it reads auth.users, which the service role may not. Only the service role may
-- execute it (below).
security definer
set search_path = ''
as $$
declare
    v_user uuid;
    v_site uuid;
    v_node uuid;
begin
    select u.id into v_user from auth.users u where lower(u.email) = lower(p_owner_email);
    if v_user is null then
        raise exception 'no Supabase Auth user with that e-mail; invite them first'
            using errcode = '22023';
    end if;
    insert into public.gorgona_sites (name) values (p_site_name) returning site_id into v_site;
    insert into public.gorgona_site_members (site_id, user_id, role)
    values (v_site, v_user, 'owner');
    insert into public.gorgona_nodes (site_id, name) values (v_site, p_node_name)
    returning node_id into v_node;
    return jsonb_build_object('site_id', v_site, 'node_id', v_node);
end;
$$;

revoke all on function public.gorgona_setup_site(text, text, text)
    from public, anon, authenticated;
grant execute on function public.gorgona_setup_site(text, text, text) to service_role;

-- -- live feed ------------------------------------------------------------------------------------
-- Postgres Changes deliver an insert or update to a subscriber only if the select policy lets
-- that user see the new row; tombstones stay visible so an open feed can drop the event.
do $$
begin
    if exists (select 1 from pg_publication where pubname = 'supabase_realtime') then
        alter publication supabase_realtime add table public.gorgona_events;
    end if;
end;
$$;
