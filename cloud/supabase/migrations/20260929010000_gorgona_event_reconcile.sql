-- A bounded node outbox can be rebuilt from the PC without reviving deleted events.
-- The node row is the fence: normal ingestion and reconciliation serialize on FOR UPDATE.
alter table public.gorgona_nodes
    add column reconcile_epoch uuid,
    add column reconcile_floor bigint not null default 0 check (reconcile_floor >= 0),
    add column reconcile_state text not null default 'normal'
        check (reconcile_state in ('normal', 'snapshot'));

alter table public.gorgona_events add column seen_epoch uuid;

create or replace function public.gorgona_node_ingest(p_token text, p_items jsonb,
                                                       p_backlog jsonb default '{}'::jsonb)
returns jsonb
language plpgsql security definer set search_path = ''
as $$
declare
    v_node uuid;
    v_floor bigint;
    v_state text;
    v_item jsonb;
    v_allowed jsonb := '[]'::jsonb;
    v_old jsonb := '[]'::jsonb;
    v_answer jsonb;
begin
    if p_token is null or p_token !~ '^[A-Za-z0-9_-]{32,128}$' then
        raise exception 'unknown or disabled node' using errcode = '42501';
    end if;
    select n.node_id, n.reconcile_floor, n.reconcile_state
      into v_node, v_floor, v_state
      from public.gorgona_nodes n
     where n.token_sha256 = encode(sha256(convert_to(p_token, 'UTF8')), 'hex')
       and n.enabled for update;
    if v_node is null then
        raise exception 'unknown or disabled node' using errcode = '42501';
    end if;
    if v_state <> 'normal' then
        raise exception 'snapshot in progress' using errcode = '57014';
    end if;
    if jsonb_typeof(p_items) is distinct from 'array' or jsonb_array_length(p_items) > 100 then
        raise exception 'bad event batch' using errcode = '22023';
    end if;
    for v_item in select value from jsonb_array_elements(p_items) loop
        if jsonb_typeof(v_item -> 'revision') = 'number'
           and (v_item ->> 'revision')::bigint <= v_floor then
            v_old := v_old || jsonb_build_array(jsonb_build_object(
                'event_id', v_item ->> 'event_id',
                'revision', v_item -> 'revision', 'status', 'stale'));
        else
            v_allowed := v_allowed || jsonb_build_array(v_item);
        end if;
    end loop;
    v_answer := public.gorgona_ingest(v_node, v_allowed, p_backlog);
    return jsonb_build_object('results', (v_answer -> 'results') || v_old);
end;
$$;

create function public.gorgona_node_reconcile_begin(p_token text, p_epoch uuid,
                                                    p_floor bigint)
returns jsonb
language plpgsql security definer set search_path = ''
as $$
declare v_node public.gorgona_nodes%rowtype;
begin
    if p_epoch is null or p_token is null or p_token !~ '^[A-Za-z0-9_-]{32,128}$'
       or p_floor is null or p_floor < 1 then
        raise exception 'invalid reconciliation' using errcode = '22023';
    end if;
    select * into v_node from public.gorgona_nodes n
     where n.token_sha256 = encode(sha256(convert_to(p_token, 'UTF8')), 'hex')
       and n.enabled for update;
    if v_node.node_id is null then
        raise exception 'unknown or disabled node' using errcode = '42501';
    end if;
    if v_node.reconcile_epoch = p_epoch then
        if v_node.reconcile_floor <> p_floor then
            raise exception 'reconciliation floor changed' using errcode = '22023';
        end if;
        return jsonb_build_object('state', v_node.reconcile_state);
    end if;
    if p_floor <= v_node.reconcile_floor then
        raise exception 'reconciliation floor must increase' using errcode = '22023';
    end if;
    update public.gorgona_nodes set reconcile_epoch = p_epoch,
        reconcile_floor = p_floor, reconcile_state = 'snapshot', last_seen_at = now()
     where node_id = v_node.node_id;
    return jsonb_build_object('state', 'snapshot');
end;
$$;

create function public.gorgona_node_reconcile_page(p_token text, p_epoch uuid,
                                                   p_items jsonb)
returns jsonb
language plpgsql security definer set search_path = ''
as $$
declare
    v_node public.gorgona_nodes%rowtype;
    v_item jsonb;
    v_answer jsonb;
    v_result jsonb;
    v_rows integer;
begin
    if p_epoch is null or p_token is null or p_token !~ '^[A-Za-z0-9_-]{32,128}$' then
        raise exception 'unknown or disabled node' using errcode = '42501';
    end if;
    select * into v_node from public.gorgona_nodes n
     where n.token_sha256 = encode(sha256(convert_to(p_token, 'UTF8')), 'hex')
       and n.enabled for update;
    if v_node.node_id is null then
        raise exception 'unknown or disabled node' using errcode = '42501';
    end if;
    if v_node.reconcile_state <> 'snapshot' or v_node.reconcile_epoch is distinct from p_epoch then
        raise exception 'reconciliation epoch mismatch' using errcode = '57014';
    end if;
    if jsonb_typeof(p_items) is distinct from 'array' or jsonb_array_length(p_items) < 1
       or jsonb_array_length(p_items) > 100 then
        raise exception 'bad snapshot page' using errcode = '22023';
    end if;
    for v_item in select value from jsonb_array_elements(p_items) loop
        if jsonb_typeof(v_item -> 'revision') is distinct from 'number'
           or (v_item ->> 'revision')::bigint <> v_node.reconcile_floor
           or (v_item ->> 'deleted') is distinct from 'false' then
            raise exception 'bad snapshot item' using errcode = '22023';
        end if;
    end loop;
    v_answer := public.gorgona_ingest(v_node.node_id, p_items, '{}'::jsonb);
    for v_result in select value from jsonb_array_elements(v_answer -> 'results') loop
        if v_result ->> 'status' in ('applied', 'stale') then
            update public.gorgona_events set seen_epoch = p_epoch
             where node_id = v_node.node_id and event_id = v_result ->> 'event_id'
               and revision = v_node.reconcile_floor;
            get diagnostics v_rows = row_count;
            if v_rows <> 1 then
                raise exception 'remote revision exceeds snapshot floor' using errcode = '57014';
            end if;
        end if;
    end loop;
    return v_answer;
end;
$$;

create function public.gorgona_node_reconcile_finish(p_token text, p_epoch uuid)
returns jsonb
language plpgsql security definer set search_path = ''
as $$
declare
    v_node public.gorgona_nodes%rowtype;
    v_removed integer;
    v_deleted integer;
begin
    if p_epoch is null or p_token is null or p_token !~ '^[A-Za-z0-9_-]{32,128}$' then
        raise exception 'unknown or disabled node' using errcode = '42501';
    end if;
    select * into v_node from public.gorgona_nodes n
     where n.token_sha256 = encode(sha256(convert_to(p_token, 'UTF8')), 'hex')
       and n.enabled for update;
    if v_node.node_id is null then
        raise exception 'unknown or disabled node' using errcode = '42501';
    end if;
    if v_node.reconcile_epoch is distinct from p_epoch then
        raise exception 'reconciliation epoch mismatch' using errcode = '57014';
    end if;
    if v_node.reconcile_state = 'normal' then
        return jsonb_build_object('state', 'normal');
    end if;
    if exists (select 1 from public.gorgona_events
                where node_id = v_node.node_id and revision > v_node.reconcile_floor) then
        raise exception 'remote revision exceeds snapshot floor' using errcode = '57014';
    end if;
    delete from public.gorgona_events
     where node_id = v_node.node_id and seen_epoch is distinct from p_epoch and deleted;
    get diagnostics v_deleted = row_count;
    update public.gorgona_events set revision = v_node.reconcile_floor,
        deleted = true, type = null, severity = null, status = null,
        started_wall_ms = null, ended_wall_ms = null, confidence = null,
        object_class = null, objects = '[]'::jsonb, threat_level = null,
        has_snapshot = false, has_clip = false, seen_epoch = p_epoch, updated_at = now()
     where node_id = v_node.node_id and seen_epoch is distinct from p_epoch;
    get diagnostics v_removed = row_count;
    update public.gorgona_nodes set reconcile_state = 'normal', last_seen_at = now()
     where node_id = v_node.node_id;
    return jsonb_build_object('state', 'normal', 'tombstoned', v_removed,
                              'pruned_tombstones', v_deleted);
end;
$$;

revoke all on function public.gorgona_node_reconcile_begin(text, uuid, bigint),
    public.gorgona_node_reconcile_page(text, uuid, jsonb),
    public.gorgona_node_reconcile_finish(text, uuid) from public, authenticated;
grant execute on function public.gorgona_node_reconcile_begin(text, uuid, bigint),
    public.gorgona_node_reconcile_page(text, uuid, jsonb),
    public.gorgona_node_reconcile_finish(text, uuid) to anon, service_role;
