-- Consented, selected JPEG crops and immutable operator corrections.
-- No continuous video and no browser access to private notes or image bytes.
create table public.gorgona_corrections (
    node_id uuid not null references public.gorgona_nodes (node_id) on delete cascade,
    correction_id uuid not null,
    site_id uuid not null references public.gorgona_sites (site_id) on delete cascade,
    decision_id uuid not null,
    event_id text not null check (event_id ~ '^[A-Za-z0-9_-]{8,64}$'),
    camera_id text not null check (camera_id ~ '^[a-z0-9][a-z0-9_-]{0,63}$'),
    kind text not null check (kind in ('event', 'threat')),
    original_label text not null check (char_length(original_label) between 1 and 64),
    corrected_label text not null check (char_length(corrected_label) between 1 and 64),
    note text not null check (char_length(note) <= 500),
    actor text not null check (actor = 'owner'),
    original_confidence real not null check (original_confidence between 0 and 1),
    evidence_sha256 text check (evidence_sha256 ~ '^[0-9a-f]{64}$'),
    crop_sha256 text not null check (crop_sha256 ~ '^[0-9a-f]{64}$'),
    crop_jpeg bytea not null check (octet_length(crop_jpeg) between 1 and 98304),
    model_version text not null check (char_length(model_version) between 1 and 100),
    rules_version text not null check (char_length(rules_version) between 1 and 100),
    agent_version text not null check (char_length(agent_version) between 1 and 100),
    created_wall_ms bigint not null check (created_wall_ms > 0),
    validation_status text not null default 'unreviewed'
        check (validation_status = 'unreviewed'),
    received_at timestamptz not null default now(),
    primary key (node_id, correction_id)
);
create index gorgona_corrections_site_time
    on public.gorgona_corrections (site_id, received_at desc);

-- Permanent 64 MiB cap per node, and 8 MiB/day for the home pilot. It intentionally stops
-- accepting new crops rather than silently turning on paid storage.
create table public.gorgona_correction_usage (
    node_id uuid primary key references public.gorgona_nodes (node_id) on delete cascade,
    total_bytes bigint not null default 0 check (total_bytes between 0 and 67108864),
    day date not null default (now() at time zone 'UTC')::date,
    daily_bytes bigint not null default 0 check (daily_bytes between 0 and 8388608)
);

alter table public.gorgona_corrections enable row level security;
alter table public.gorgona_correction_usage enable row level security;
revoke all on public.gorgona_corrections, public.gorgona_correction_usage
    from public, anon, authenticated;

-- This RPC is the only write path. The publishable key merely invokes it; the database checks
-- the same high-entropy node token used by /v1/sync and derives site_id from that node.
create function public.gorgona_node_corrections(p_token text, p_items jsonb)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_node uuid;
    v_site uuid;
    v_item jsonb;
    v_id uuid;
    v_crop bytea;
    v_existing public.gorgona_corrections%rowtype;
    v_total bigint;
    v_daily bigint;
    v_status text;
    v_results jsonb := '[]'::jsonb;
begin
    if p_token is null or p_token !~ '^[A-Za-z0-9_-]{32,128}$' then
        raise exception 'unknown or disabled node' using errcode = '42501';
    end if;
    select n.node_id, n.site_id into v_node, v_site
    from public.gorgona_nodes n
    where n.token_sha256 = encode(sha256(convert_to(p_token, 'UTF8')), 'hex') and n.enabled;
    if v_node is null then
        raise exception 'unknown or disabled node' using errcode = '42501';
    end if;
    if jsonb_typeof(p_items) is distinct from 'array' or jsonb_array_length(p_items) > 10 then
        raise exception 'items must be an array of at most 10' using errcode = '22023';
    end if;
    insert into public.gorgona_correction_usage (node_id) values (v_node)
    on conflict (node_id) do nothing;

    for v_item in select value from jsonb_array_elements(p_items) loop
        -- Bad client data receives a per-item status. Other SQL failures abort the request,
        -- leaving the node's local queue untouched for a retry.
        if jsonb_typeof(v_item) is distinct from 'object'
           or coalesce(v_item ->> 'correction_id', '') !~
               '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
           or coalesce(v_item ->> 'decision_id', '') !~
               '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
           or coalesce(v_item ->> 'event_id', '') !~ '^[A-Za-z0-9_-]{8,64}$'
           or coalesce(v_item ->> 'camera_id', '') !~ '^[a-z0-9][a-z0-9_-]{0,63}$'
           or coalesce(v_item ->> 'kind', '') not in ('event', 'threat')
           or coalesce(v_item ->> 'original_label', '') !~ '^[a-z][a-z0-9_ -]{0,63}$'
           or coalesce(v_item ->> 'corrected_label', '') !~ '^[a-z][a-z0-9_ -]{0,63}$'
           or char_length(coalesce(v_item ->> 'note', '')) > 500
           or coalesce(v_item ->> 'actor', '') <> 'owner'
           or coalesce(v_item ->> 'crop_sha256', '') !~ '^[0-9a-f]{64}$'
           or (v_item ->> 'evidence_sha256') is not null
              and (v_item ->> 'evidence_sha256') !~ '^[0-9a-f]{64}$'
           or coalesce(v_item ->> 'crop_jpeg_b64', '') !~ '^[A-Za-z0-9+/]+={0,2}$'
           or char_length(v_item ->> 'crop_jpeg_b64') > 131072
           or coalesce(v_item ->> 'model_version', '') = ''
           or coalesce(v_item ->> 'rules_version', '') = ''
           or coalesce(v_item ->> 'agent_version', '') = ''
           or greatest(char_length(v_item ->> 'model_version'),
                       char_length(v_item ->> 'rules_version'),
                       char_length(v_item ->> 'agent_version')) > 100
           or jsonb_typeof(v_item -> 'original_confidence') is distinct from 'number'
           or jsonb_typeof(v_item -> 'created_wall_ms') is distinct from 'number'
        then
            v_status := 'invalid';
        else
            v_status := null;
            begin
                v_crop := decode(v_item ->> 'crop_jpeg_b64', 'base64');
                if octet_length(v_crop) not between 1 and 98304
                   or substring(v_crop from 1 for 3) <> decode('ffd8ff', 'hex')
                   or encode(sha256(v_crop), 'hex') <> v_item ->> 'crop_sha256'
                   or (v_item ->> 'original_confidence')::real not between 0 and 1
                   or (v_item ->> 'created_wall_ms')::bigint <= 0
                then
                    v_status := 'invalid';
                end if;
            exception when invalid_text_representation or numeric_value_out_of_range
                           or invalid_parameter_value then
                v_status := 'invalid';
            end;
        end if;
        if v_status is null then
            v_id := (v_item ->> 'correction_id')::uuid;
            -- All writes from one node serialize here; the duplicate decision is race-free.
            select u.total_bytes,
                case when u.day = (now() at time zone 'UTC')::date then u.daily_bytes else 0 end
                into v_total, v_daily
            from public.gorgona_correction_usage u where u.node_id = v_node for update;
            select * into v_existing from public.gorgona_corrections
            where node_id = v_node and correction_id = v_id;
            if found then
                v_status := case when
                    v_existing.decision_id = (v_item ->> 'decision_id')::uuid
                    and v_existing.event_id = v_item ->> 'event_id'
                    and v_existing.camera_id = v_item ->> 'camera_id'
                    and v_existing.kind = v_item ->> 'kind'
                    and v_existing.original_label = v_item ->> 'original_label'
                    and v_existing.corrected_label = v_item ->> 'corrected_label'
                    and v_existing.note = v_item ->> 'note'
                    and v_existing.actor = v_item ->> 'actor'
                    and v_existing.original_confidence = (v_item ->> 'original_confidence')::real
                    and v_existing.evidence_sha256 is not distinct from
                        (v_item ->> 'evidence_sha256')
                    and v_existing.crop_sha256 = v_item ->> 'crop_sha256'
                    and v_existing.crop_jpeg = v_crop
                    and v_existing.model_version = v_item ->> 'model_version'
                    and v_existing.rules_version = v_item ->> 'rules_version'
                    and v_existing.agent_version = v_item ->> 'agent_version'
                    and v_existing.created_wall_ms = (v_item ->> 'created_wall_ms')::bigint
                    then 'duplicate' else 'conflict' end;
            else
                if v_total + octet_length(v_crop) > 67108864
                   or v_daily + octet_length(v_crop) > 8388608 then
                    v_status := 'quota';
                else
                    insert into public.gorgona_corrections (
                        node_id, correction_id, site_id, decision_id, event_id, camera_id,
                        kind, original_label, corrected_label, note, actor, original_confidence,
                        evidence_sha256, crop_sha256, crop_jpeg, model_version, rules_version,
                        agent_version, created_wall_ms)
                    values (
                        v_node, v_id, v_site, (v_item ->> 'decision_id')::uuid,
                        v_item ->> 'event_id', v_item ->> 'camera_id', v_item ->> 'kind',
                        v_item ->> 'original_label', v_item ->> 'corrected_label',
                        v_item ->> 'note', v_item ->> 'actor',
                        (v_item ->> 'original_confidence')::real,
                        v_item ->> 'evidence_sha256', v_item ->> 'crop_sha256', v_crop,
                        v_item ->> 'model_version', v_item ->> 'rules_version',
                        v_item ->> 'agent_version', (v_item ->> 'created_wall_ms')::bigint);
                    update public.gorgona_correction_usage set
                        total_bytes = total_bytes + octet_length(v_crop),
                        daily_bytes = v_daily + octet_length(v_crop),
                        day = (now() at time zone 'UTC')::date
                    where node_id = v_node;
                    v_status := 'applied';
                end if;
            end if;
        end if;
        v_results := v_results || jsonb_build_array(jsonb_build_object(
            'correction_id', v_item ->> 'correction_id', 'status', v_status));
    end loop;
    return jsonb_build_object('results', v_results);
end;
$$;

revoke all on function public.gorgona_node_corrections(text, jsonb)
    from public, authenticated;
grant execute on function public.gorgona_node_corrections(text, jsonb)
    to anon, service_role;
