// The cloud feed's database, run for real: the migration on Postgres 17 (PGlite) with the parts
// of Supabase it relies on - the anon/authenticated/service_role roles, auth.users, auth.uid()
// from the JWT claims, Supabase's permissive default grants and the realtime publication.
//
//   npm test            (in cloud/, after npm install)
//
// What is proven here: who sees which events (owner, operator, another house, a stranger,
// anonymous), that nobody writes from a browser, and how ingestion treats newer, older, deleted
// and malformed items. What is not: the hosted project's settings - checked there after deploy.

import { test, before } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { asRole, loadPGlite, supabaseLike } from "./supabase-shim.mjs";

const PGlite = await loadPGlite();
// What `gorgona cloud-token` makes: 43 URL-safe characters; the database keeps only the digest.
const TOKEN_A = "A".repeat(11) + "abcdefghijklmnopqrstuvwxyz_-0123";
const TOKEN_B = "B".repeat(11) + "abcdefghijklmnopqrstuvwxyz_-0123";
const digest = (t) => createHash("sha256").update(t, "utf8").digest("hex");

const USERS = {
  ownerA: "00000000-0000-4000-8000-00000000000a",
  operator: "00000000-0000-4000-8000-00000000000b",
  ownerB: "00000000-0000-4000-8000-00000000000c",
  stranger: "00000000-0000-4000-8000-00000000000d",
};

let db;
let siteA, siteB, nodeA, nodeB;

// One transaction per question, like PostgREST: role and claims are local to it.
const as = (role, user, sql, params = []) => asRole(db, role, user, sql, params);

async function ingest(node, items, backlog = {}) {
  const [row] = await asRole(db, "service_role", null,
    "select public.gorgona_ingest($1, $2, $3) as r",
    [node, JSON.stringify(items), JSON.stringify(backlog)], { commit: true });
  return row.r.results;
}

function event(id, revision, payload = {}, deleted = false) {
  return {
    event_id: id, revision, deleted,
    payload: deleted ? { camera_id: payload.camera_id ?? "driveway" } : {
      camera_id: "driveway", type: "person_detected", severity: "warning", status: "closed",
      started_wall_ms: 1790000000000, ended_wall_ms: 1790000010000, confidence: 0.91,
      object_class: "person", objects: [{ label: "person", confidence: 0.91 }],
      threat_level: "medium", has_snapshot: true, has_clip: true, ...payload,
    },
  };
}

const ids = (rows) => rows.map((r) => r.event_id).sort();

before(async () => {
  if (!PGlite) return;
  db = await supabaseLike(PGlite);
  for (const [name, id] of Object.entries(USERS)) {
    await db.query("insert into auth.users (id, email) values ($1, $2)", [id, `${name}@example.org`]);
  }
  const setup = async (site, email) => (await db.query(
    "select public.gorgona_setup_site($1, $2) as r", [site, email])).rows[0].r;
  ({ site_id: siteA, node_id: nodeA } = await setup("House A", "ownerA@example.org"));
  ({ site_id: siteB, node_id: nodeB } = await setup("House B", "OWNERB@example.org"));
  await db.query("insert into public.gorgona_site_members values ($1, $2, 'operator')",
    [siteA, USERS.operator]);
  await db.query("insert into public.gorgona_camera_grants (site_id, user_id, camera_id) " +
    "values ($1, $2, 'driveway')", [siteA, USERS.operator]);
  await db.query("select public.gorgona_set_node_token($1, $2)", [nodeA, digest(TOKEN_A)]);
  await db.query("select public.gorgona_set_node_token($1, $2)", [nodeB, digest(TOKEN_B)]);

  await ingest(nodeA, [
    event("aaaaaaaaaaaaaaaa0001", 1),
    event("aaaaaaaaaaaaaaaa0002", 2, { camera_id: "backyard" }),
    event("aaaaaaaaaaaaaaaa0003", 3, { camera_id: "system", type: "daily_report",
      severity: "info", object_class: null, objects: [], threat_level: null }),
  ]);
  await ingest(nodeB, [event("bbbbbbbbbbbbbbbb0001", 1)]);
});

const skip = () => (PGlite ? false : "PGlite is not installed (npm install in cloud/)");

test("the owner sees every camera of the house and nothing of another", { skip: skip() },
  async () => {
    const rows = await as("authenticated", USERS.ownerA, "select event_id from gorgona_events");
    assert.deepEqual(ids(rows),
      ["aaaaaaaaaaaaaaaa0001", "aaaaaaaaaaaaaaaa0002", "aaaaaaaaaaaaaaaa0003"]);
    const other = await as("authenticated", USERS.ownerB, "select event_id from gorgona_events");
    assert.deepEqual(ids(other), ["bbbbbbbbbbbbbbbb0001"]);
  });

test("an operator sees only the cameras granted", { skip: skip() }, async () => {
  const rows = await as("authenticated", USERS.operator,
    "select event_id, camera_id from gorgona_events");
  assert.deepEqual(rows, [{ event_id: "aaaaaaaaaaaaaaaa0001", camera_id: "driveway" }]);
  const cams = await as("authenticated", USERS.operator, "select camera_id from gorgona_cameras");
  assert.deepEqual(cams, [{ camera_id: "driveway" }]);
  assert.deepEqual(await as("authenticated", USERS.operator, "select * from gorgona_nodes"), []);
  const members = await as("authenticated", USERS.operator,
    "select user_id from gorgona_site_members");
  assert.deepEqual(members, [{ user_id: USERS.operator }], "only their own membership");
  const all = await as("authenticated", USERS.ownerA, "select user_id from gorgona_site_members");
  assert.equal(all.length, 2, "the owner sees who else is let in");
});

test("a stranger sees nothing and anonymous may not even ask", { skip: skip() }, async () => {
  for (const table of ["gorgona_events", "gorgona_sites", "gorgona_cameras", "gorgona_nodes",
                       "gorgona_site_members", "gorgona_camera_grants"]) {
    assert.deepEqual(await as("authenticated", USERS.stranger, `select * from ${table}`), []);
    await assert.rejects(as("anon", null, `select * from ${table}`), /permission denied/);
  }
});

test("nobody writes from a browser, not even the owner", { skip: skip() }, async () => {
  const attempts = [
    ["update gorgona_events set severity = 'info'"],
    ["delete from gorgona_events"],
    ["insert into gorgona_site_members values ($1, $2, 'owner')", [siteA, USERS.stranger]],
    ["insert into gorgona_camera_grants (site_id, user_id, camera_id) values ($1, $2, 'garden')",
      [siteA, USERS.operator]],
    ["update gorgona_nodes set enabled = false"],
    ["select public.gorgona_ingest($1, '[]'::jsonb)", [nodeA]],
    ["select public.gorgona_setup_site('x', 'stranger@example.org')"],
  ];
  for (const [sql, params] of attempts) {
    await assert.rejects(as("authenticated", USERS.ownerA, sql, params), /permission denied/, sql);
    await assert.rejects(as("anon", null, sql, params), /permission denied/, sql);
  }
});

test("the policies' helpers are out of the API's reach", { skip: skip() }, async () => {
  // Not in public: PostgREST exposes only public, so there is no /rest/v1/rpc/ for them.
  const exposed = (await db.query("select proname from pg_proc where pronamespace = " +
    "'public'::regnamespace and proname in ('gorgona_is_site_member', 'gorgona_is_site_owner', " +
    "'gorgona_can_view_camera')")).rows;
  assert.deepEqual(exposed, []);
  await assert.rejects(as("anon", null, "select gorgona_private.is_site_owner($1)", [siteA]),
    /permission denied/);
  // A signed-in user may run them (the policies need it) but they answer only about the caller.
  const [mine] = await as("authenticated", USERS.stranger,
    "select gorgona_private.is_site_owner($1) as owner", [siteA]);
  assert.equal(mine.owner, false);
});

test("a newer revision replaces, an older one is stale", { skip: skip() }, async () => {
  const id = "aaaaaaaaaaaaaaaa0010";
  assert.equal((await ingest(nodeA, [event(id, 10)]))[0].status, "applied");
  const [newer] = await ingest(nodeA, [event(id, 12, { threat_level: "high" })]);
  assert.equal(newer.status, "applied");
  const [older] = await ingest(nodeA, [event(id, 11, { threat_level: "low" })]);
  assert.equal(older.status, "stale");
  const [same] = await ingest(nodeA, [event(id, 12, { threat_level: "low" })]);
  assert.equal(same.status, "stale", "a repeated delivery changes nothing");
  const [row] = await as("authenticated", USERS.ownerA,
    "select threat_level, revision::text as revision from gorgona_events where event_id = $1",
    [id]);
  assert.deepEqual(row, { threat_level: "high", revision: "12" });
});

test("a deletion leaves a tombstone an old upload cannot revive", { skip: skip() }, async () => {
  const id = "aaaaaaaaaaaaaaaa0020";
  await ingest(nodeA, [event(id, 20)]);
  assert.equal((await ingest(nodeA, [event(id, 22, {}, true)]))[0].status, "applied");
  assert.equal((await ingest(nodeA, [event(id, 21)]))[0].status, "stale");
  const [row] = await as("authenticated", USERS.ownerA,
    "select deleted, type, objects, has_clip from gorgona_events where event_id = $1", [id]);
  assert.deepEqual(row, { deleted: true, type: null, objects: [], has_clip: false });
  // A tombstone for an event the cloud never saw is still recorded.
  assert.equal((await ingest(nodeA, [event("aaaaaaaaaaaaaaaa0021", 23, {}, true)]))[0].status,
    "applied");
});

test("malformed items are refused one by one, the rest still land", { skip: skip() },
  async () => {
    const bad = [
      event("short", 30),
      { ...event("aaaaaaaaaaaaaaaa0031", 31), revision: "31" },
      event("aaaaaaaaaaaaaaaa0032", 32, { camera_id: "Bad Camera" }),
      event("aaaaaaaaaaaaaaaa0033", 33, { severity: "extreme" }),
      event("aaaaaaaaaaaaaaaa0034", 34, { objects: [{ label: "DROP TABLE", confidence: 1 }] }),
      event("aaaaaaaaaaaaaaaa0035", 35, { objects: Array(101).fill({ label: "person" }) }),
      event("aaaaaaaaaaaaaaaa0036", 36, { started_wall_ms: "soon" }),
      event("aaaaaaaaaaaaaaaa0037", 37, { confidence: 7 }),
      event("aaaaaaaaaaaaaaaa0038", -1),
      "not an object",
    ];
    const good = event("aaaaaaaaaaaaaaaa0039", 39, {
      objects: [{ label: "car", confidence: 3, colour: "red", box: [1, 2, 3, 4] }] });
    const results = await ingest(nodeA, [...bad, good]);
    assert.deepEqual(results.map((r) => r.status),
      [...bad.map(() => "invalid"), "applied"]);
    const [row] = await as("authenticated", USERS.ownerA,
      "select objects from gorgona_events where event_id = $1", ["aaaaaaaaaaaaaaaa0039"]);
    assert.deepEqual(row.objects, [{ label: "car", confidence: 1 }], "only label and confidence");
  });

test("an unknown or switched-off node is refused as a whole", { skip: skip() }, async () => {
  await assert.rejects(ingest("00000000-0000-4000-8000-000000000999", []), /unknown or disabled/);
  await db.query("update public.gorgona_nodes set enabled = false where node_id = $1", [nodeB]);
  await assert.rejects(ingest(nodeB, [event("bbbbbbbbbbbbbbbb0002", 2)]), /unknown or disabled/);
  await db.query("update public.gorgona_nodes set enabled = true where node_id = $1", [nodeB]);
  await assert.rejects(ingest(nodeA, Array(101).fill(event("aaaaaaaaaaaaaaaa0040", 40))),
    /at most 100/);
});

test("a node's heartbeat is visible to the owner", { skip: skip() }, async () => {
  await ingest(nodeA, [], { pending: 7, oldest_age_s: 12.5 });
  const [node] = await as("authenticated", USERS.ownerA,
    "select pending, oldest_pending_s, last_seen_at is not null as seen from gorgona_nodes");
  assert.deepEqual(node, { pending: 7, oldest_pending_s: 12.5, seen: true });
});

test("events reach open feeds through the realtime publication", { skip: skip() }, async () => {
  const rows = (await db.query(
    "select tablename from pg_publication_tables where pubname = 'supabase_realtime'")).rows;
  assert.deepEqual(rows, [{ tablename: "gorgona_events" }]);
});

test("setting up a house needs an existing user", { skip: skip() }, async () => {
  await assert.rejects(db.query("select public.gorgona_setup_site('C', 'nobody@example.org')"),
    /no Supabase Auth user/);
});

// -- the Worker's way in: the public key plus a node credential ---------------------------------
async function nodeIngest(role, token, items, backlog = {}) {
  const [row] = await asRole(db, role, null, "select public.gorgona_node_ingest($1, $2, $3) as r",
    [token, JSON.stringify(items), JSON.stringify(backlog)], { commit: true });
  return row.r.results;
}

test("with the public key, a node credential writes only its own node's events", { skip: skip() },
  async () => {
    const [ok] = await nodeIngest("anon", TOKEN_B, [event("bbbbbbbbbbbbbbbb0100", 100)]);
    assert.equal(ok.status, "applied");
    const [row] = await asRole(db, "authenticated", USERS.ownerB,
      "select node_id from gorgona_events where event_id = 'bbbbbbbbbbbbbbbb0100'");
    assert.equal(row.node_id, nodeB, "the credential, not the request, decides the node");
    const aSees = await as("authenticated", USERS.ownerA,
      "select 1 from gorgona_events where event_id = 'bbbbbbbbbbbbbbbb0100'");
    assert.deepEqual(aSees, [], "another house never sees it");
  });

test("a wrong, malformed or switched-off credential is refused", { skip: skip() }, async () => {
  for (const token of ["C".repeat(43), "short", "has spaces in it and is long enough 0123", null]) {
    await assert.rejects(nodeIngest("anon", token, []), /unknown or disabled node/, String(token));
  }
  await db.query("update public.gorgona_nodes set enabled = false where node_id = $1", [nodeB]);
  await assert.rejects(nodeIngest("anon", TOKEN_B, []), /unknown or disabled node/);
  await db.query("update public.gorgona_nodes set enabled = true where node_id = $1", [nodeB]);
});

test("signed-in users and anonymous callers cannot register credentials", { skip: skip() },
  async () => {
    for (const role of ["anon", "authenticated"]) {
      await assert.rejects(as(role, USERS.ownerA,
        "select public.gorgona_set_node_token($1, $2)", [nodeA, digest("x".repeat(43))]),
        /permission denied/, role);
    }
    await assert.rejects(as("authenticated", USERS.ownerA,
      "select public.gorgona_node_ingest($1, '[]'::jsonb)", [TOKEN_A]), /permission denied/,
      "a signed-in browser goes through its own policies, not the node's door");
    const [stored] = (await db.query(
      "select token_sha256 from public.gorgona_nodes where node_id = $1", [nodeA])).rows;
    assert.equal(stored.token_sha256, digest(TOKEN_A), "only the digest is kept");
  });

// -- access granted ahead of the account ----------------------------------------------------------
test("an e-mail let in ahead of time gets its access when the account appears", { skip: skip() },
  async () => {
    await db.query("insert into gorgona_private.gorgona_pending_members (site_id, email, role) " +
      "values ($1, 'late-owner@example.org', 'owner')", [siteA]);
    await db.query("insert into gorgona_private.gorgona_pending_members (site_id, email, role, cameras) " +
      "values ($1, 'guard@example.org', 'operator', '{driveway}')", [siteA]);
    const owner = "00000000-0000-4000-8000-0000000000e1";
    const guard = "00000000-0000-4000-8000-0000000000e2";
    await db.query("insert into auth.users (id, email, email_confirmed_at) " +
      "values ($1, 'Late-Owner@Example.org', now())", [owner]);
    await db.query("insert into auth.users (id, email, email_confirmed_at) " +
      "values ($1, 'guard@example.org', now())", [guard]);
    const seenByOwner = await as("authenticated", owner, "select event_id from gorgona_events");
    assert.ok(seenByOwner.length >= 3, "the owner sees the house");
    const seenByGuard = await as("authenticated", guard,
      "select distinct camera_id from gorgona_events");
    assert.deepEqual(seenByGuard, [{ camera_id: "driveway" }], "the operator only the camera");
    const left = (await db.query("select count(*)::int as n from gorgona_private.gorgona_pending_members"))
      .rows[0].n;
    assert.equal(left, 0, "a used entry is gone");
    await assert.rejects(as("authenticated", owner, "select * from gorgona_private.gorgona_pending_members"),
      /permission denied/, "invisible to browsers");
  });

test("an unconfirmed address claims nothing until Supabase confirms it", { skip: skip() },
  async () => {
    await db.query("insert into gorgona_private.gorgona_pending_members (site_id, email, role) " +
      "values ($1, 'invited@example.org', 'owner')", [siteA]);
    const squatter = "00000000-0000-4000-8000-0000000000e4";
    await db.query("insert into auth.users (id, email) values ($1, 'invited@example.org')",
      [squatter]);
    assert.deepEqual(await as("authenticated", squatter, "select event_id from gorgona_events"),
      [], "signing up with someone else's address gives no access");
    const waiting = (await db.query("select count(*)::int as n from " +
      "gorgona_private.gorgona_pending_members where email = 'invited@example.org'")).rows[0].n;
    assert.equal(waiting, 1, "the invitation is still waiting for the confirmed owner");
    await db.query("update auth.users set email_confirmed_at = now() where id = $1", [squatter]);
    const seen = await as("authenticated", squatter, "select event_id from gorgona_events");
    assert.ok(seen.length >= 3, "once the address is confirmed, the access arrives");
  });

test("one invalid camera cannot roll back another site's confirmed invitation", {skip:skip()}, async () => {
  const user = "00000000-0000-4000-8000-0000000000ea";
  await db.query(`insert into gorgona_private.gorgona_pending_members(site_id,email,role,cameras)
    values ($1,'partial@example.org','owner','{}'),
           ($2,'partial@example.org','operator','{"bad id"}')`,[siteA,siteB]);
  await db.query("insert into auth.users(id,email,email_confirmed_at) values ($1,'partial@example.org',now())",[user]);
  const sites = async () => (await db.query("select site_id from gorgona_site_members where user_id=$1",[user])).rows;
  assert.deepEqual(await sites(), [{site_id:siteA}]);
  const remaining = await db.query("select failed_attempts from gorgona_private.gorgona_pending_members where email='partial@example.org'");
  assert.equal(remaining.rows[0].failed_attempts,1);
  await db.exec("update gorgona_private.gorgona_pending_members set cameras='{driveway}' where email='partial@example.org'");
  assert.equal((await sites()).length,2);
});

test("bookkeeping trouble never blocks an account", { skip: skip() }, async () => {
  // A pending entry for a site that is then deleted leaves nothing to claim: still fine.
  const { site_id: tmp } = (await db.query(
    "select public.gorgona_setup_site('Temp', 'ownerA@example.org') as r")).rows[0].r;
  await db.query("insert into gorgona_private.gorgona_pending_members (site_id, email, role) " +
    "values ($1, 'someone@example.org', 'owner')", [tmp]);
  await db.query("delete from public.gorgona_sites where site_id = $1", [tmp]);
  await db.query("insert into auth.users (id, email) values " +
    "('00000000-0000-4000-8000-0000000000e3', 'someone@example.org')");
  const [row] = (await db.query("select count(*)::int as n from auth.users where email = " +
    "'someone@example.org'")).rows;
  assert.equal(row.n, 1);
});
