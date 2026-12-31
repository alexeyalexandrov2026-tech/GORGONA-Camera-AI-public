-- Preserve the existing function signatures and grants on installed databases.
create or replace function public.gorgona_ingest(p_node_id uuid, p_items jsonb,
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
                    if (v_payload ->> 'ended_wall_ms')::bigint <
                       (v_payload ->> 'started_wall_ms')::bigint then
                        raise exception 'end precedes start' using errcode = '22023';
                    end if;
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
        exception when invalid_parameter_value or invalid_text_representation
                     or numeric_value_out_of_range or check_violation or not_null_violation then
            -- A failed check or cast: this item can never be accepted as it is.
            v_status := 'invalid';
        end;
        v_results := v_results || jsonb_build_array(jsonb_build_object(
            'event_id', v_event, 'revision', v_item -> 'revision', 'status', v_status));
    end loop;
    return jsonb_build_object('results', v_results);
end;
$$;

create or replace function public.gorgona_node_corrections(p_token text, p_items jsonb)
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
           or exists (
               select 1 from unnest(array['model_version','rules_version','agent_version']) as f
                where jsonb_typeof(v_item -> f) is distinct from 'string'
                   or char_length(v_item ->> f) not between 1 and 100
                   or (v_item ->> f) !~ '[^[:space:]]'
                   or (v_item ->> f) ~ '[[:cntrl:]]')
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
                then
                    v_status := 'quota_total';
                elsif v_daily + octet_length(v_crop) > 8388608 then
                    v_status := 'quota_daily';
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

-- Upgrade in place without changing the legacy two-argument RPC or its grants.
-- A current gateway sends the cumulative count of acknowledged rows. Compare it under
-- the same node lock as the original finish, including idempotent page retries.
create function public.gorgona_node_reconcile_finish(
    p_token text, p_epoch uuid, p_expected bigint)
returns jsonb language plpgsql security definer set search_path = ''
as $$
declare
    v_node public.gorgona_nodes%rowtype;
begin
    if p_token is null or p_token !~ '^[A-Za-z0-9_-]{32,128}$' then
        raise exception 'unknown or disabled node' using errcode = '42501';
    end if;
    select * into v_node from public.gorgona_nodes n
      where n.token_sha256 = encode(sha256(convert_to(p_token, 'UTF8')), 'hex')
        and n.enabled for update;
    if v_node.node_id is null then
        raise exception 'unknown or disabled node' using errcode = '42501';
    end if;
    if p_epoch is null or v_node.reconcile_epoch is distinct from p_epoch then
        raise exception 'reconciliation epoch mismatch' using errcode = '57014';
    end if;
    if v_node.reconcile_state = 'snapshot' and
       (p_expected is null or p_expected < 0 or p_expected <> (
          select count(*) from public.gorgona_events
            where node_id = v_node.node_id and seen_epoch = p_epoch and not deleted)) then
        -- A committed but unacknowledged page can contain a now-deleted local row.
        -- Leave the mirror untouched and ask the sender to start a fresh epoch.
        return jsonb_build_object('state', 'incomplete');
    end if;
    return public.gorgona_node_reconcile_finish(p_token, p_epoch);
end;
$$;
revoke all on function public.gorgona_node_reconcile_finish(text,uuid,bigint)
    from public, anon, authenticated;
grant execute on function public.gorgona_node_reconcile_finish(text,uuid,bigint)
    to anon, service_role;

-- Failure counters remain in the private schema. Isolate each site in a subtransaction.
alter table gorgona_private.gorgona_pending_members
    add column failed_attempts bigint not null default 0;

create function gorgona_private.claim_confirmed_sites(p_user uuid, p_email text)
returns void language plpgsql set search_path = ''
as $$
declare
    invitation gorgona_private.gorgona_pending_members%rowtype;
begin
    for invitation in select * from gorgona_private.gorgona_pending_members
                      where email = lower(p_email) order by site_id for update
    loop
        begin
            insert into public.gorgona_site_members (site_id, user_id, role)
            values (invitation.site_id, p_user, invitation.role)
            on conflict (site_id, user_id) do nothing;
            if invitation.role = 'operator' then
                insert into public.gorgona_camera_grants (site_id, user_id, camera_id)
                select invitation.site_id, p_user, c from unnest(invitation.cameras) as c
                on conflict do nothing;
            end if;
            delete from gorgona_private.gorgona_pending_members
             where site_id = invitation.site_id and email = invitation.email;
        exception when others then
            update gorgona_private.gorgona_pending_members
               set failed_attempts = failed_attempts + 1
             where site_id = invitation.site_id and email = invitation.email;
        end;
    end loop;
end;
$$;

create or replace function gorgona_private.claim_pending_membership()
returns trigger language plpgsql security definer set search_path = ''
as $$
begin
    if new.email is not null and new.email_confirmed_at is not null then
        perform gorgona_private.claim_confirmed_sites(new.id, new.email);
    end if;
    return new;
exception when others then
    -- Site bookkeeping must never prevent creation of the Auth account.
    raise warning 'pending membership processing deferred (%)', sqlstate;
    return new;
end;
$$;

create function gorgona_private.retry_corrected_invitation()
returns trigger language plpgsql security definer set search_path = ''
as $$
declare
    v_user uuid;
begin
    select id into strict v_user from auth.users
      where lower(email) = new.email and email_confirmed_at is not null;
    perform gorgona_private.claim_confirmed_sites(v_user, new.email);
    return new;
exception when no_data_found or too_many_rows then
    -- Do not grant before confirmation or when the identity is ambiguous.
    return new;
end;
$$;
revoke all on function gorgona_private.claim_confirmed_sites(uuid,text),
    gorgona_private.retry_corrected_invitation()
    from public, anon, authenticated;
create trigger gorgona_retry_corrected_invitation
    after update of role, cameras on gorgona_private.gorgona_pending_members
    for each row execute function gorgona_private.retry_corrected_invitation();
