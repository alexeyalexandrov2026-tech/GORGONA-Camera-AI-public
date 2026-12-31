-- The database checks the node credential itself, so the Worker needs no secret key.
--
-- Before, the Worker held the project's secret (service role) key: whoever obtained the Worker's
-- configuration could read and change everything. Now each node stores only the SHA-256 of its
-- credential, and gorgona_node_ingest() - callable with the public (publishable) key - accepts a
-- batch only with a credential whose digest a node has. It can do exactly one thing: apply that
-- node's own events, through the same checks as before. The credential is 256 random bits; its
-- digest cannot be turned back into it.
--
-- Supabase's advisor reports anon-executable security definer functions (lint 0028). This one is
-- meant to be: without a valid node credential it refuses everything.

alter table public.gorgona_nodes
    add column token_sha256 text unique check (token_sha256 ~ '^[0-9a-f]{64}$');

create function public.gorgona_node_ingest(p_token text, p_items jsonb,
                                           p_backlog jsonb default '{}'::jsonb)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_node uuid;
begin
    if p_token is null or p_token !~ '^[A-Za-z0-9_-]{32,128}$' then
        raise exception 'unknown or disabled node' using errcode = '42501';
    end if;
    select n.node_id into v_node
    from public.gorgona_nodes n
    where n.token_sha256 = encode(sha256(convert_to(p_token, 'UTF8')), 'hex') and n.enabled;
    if v_node is null then
        raise exception 'unknown or disabled node' using errcode = '42501';
    end if;
    return public.gorgona_ingest(v_node, p_items, p_backlog);
end;
$$;

revoke all on function public.gorgona_node_ingest(text, jsonb, jsonb) from public, authenticated;
grant execute on function public.gorgona_node_ingest(text, jsonb, jsonb) to anon, service_role;

-- Registering a PC's credential (SQL editor): the digest is what `gorgona cloud-token` prints.
create function public.gorgona_set_node_token(p_node_id uuid, p_token_sha256 text)
returns void
language sql
security definer
set search_path = ''
as $$
    update public.gorgona_nodes set token_sha256 = lower(p_token_sha256) where node_id = p_node_id;
$$;

revoke all on function public.gorgona_set_node_token(uuid, text) from public, anon, authenticated;
grant execute on function public.gorgona_set_node_token(uuid, text) to service_role;
