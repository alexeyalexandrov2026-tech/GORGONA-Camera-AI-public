import { test, before } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { asRole, loadPGlite, supabaseLike } from "./supabase-shim.mjs";

const PGlite = await loadPGlite();
const TOKEN_A = "A".repeat(43);
const TOKEN_B = "B".repeat(43);
const EPOCH = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee";
const OWNER_A = "00000000-0000-4000-8000-00000000000a";
const OWNER_B = "00000000-0000-4000-8000-00000000000b";
const digest = (value) => createHash("sha256").update(value).digest("hex");
const skip = () => PGlite ? false : "PGlite is unavailable";
let db, nodeA, nodeB;

const event = (eventId, revision) => ({
  event_id: eventId, revision, deleted: false,
  payload: { camera_id: "driveway", type: "person_detected", severity: "warning",
    status: "closed", started_wall_ms: 1790000000000, ended_wall_ms: null,
    confidence: 0.9, object_class: "person", objects: [], threat_level: "low",
    has_snapshot: false, has_clip: false },
});

const rpc = async (name, args, role = "anon") => {
  const placeholders = args.map((_, n) => `$${n + 1}`).join(", ");
  const [row] = await asRole(db, role, null,
    `select public.${name}(${placeholders}) as result`, args, { commit: true });
  return row.result;
};

before(async () => {
  if (!PGlite) return;
  db = await supabaseLike(PGlite);
  await db.query("insert into auth.users (id, email) values ($1, $2), ($3, $4)",
    [OWNER_A, "a@example.org", OWNER_B, "b@example.org"]);
  const setup = async (name, email) => (await db.query(
    "select public.gorgona_setup_site($1, $2) as result", [name, email])).rows[0].result;
  ({ node_id: nodeA } = await setup("A", "a@example.org"));
  ({ node_id: nodeB } = await setup("B", "b@example.org"));
  await db.query("select public.gorgona_set_node_token($1, $2)", [nodeA, digest(TOKEN_A)]);
  await db.query("select public.gorgona_set_node_token($1, $2)", [nodeB, digest(TOKEN_B)]);
});

test("an interrupted insert remains retryable and reversed dates are rejected", { skip: skip() },
  async () => {
    const e = event("transient_insert", 1);
    const ingest = () => rpc("gorgona_node_ingest", [TOKEN_A, JSON.stringify([e]), "{}"]);
    e.payload.ended_wall_ms = e.payload.started_wall_ms - 1;
    assert.equal((await ingest()).results[0].status, "invalid");
    e.payload.ended_wall_ms++;
    await db.exec(`create function lab_retry() returns trigger language plpgsql as $$
      begin raise exception 'transient' using errcode='40001'; end $$;
      create trigger lab_fault before insert on public.gorgona_events
      for each row execute function lab_retry();`);
    try {
      await assert.rejects(ingest(), /transient/);
    } finally {
      await db.exec("drop trigger lab_fault on public.gorgona_events");
    }
    assert.equal((await ingest()).results[0].status, "applied");
    assert.equal((await ingest()).results[0].status, "stale");
    await db.query("delete from public.gorgona_events where event_id=$1", [e.event_id]);
  });

test("snapshot fences old requests, removes absences and keeps another site", { skip: skip() },
  async () => {
    const old = event("aaaaaaaaaaaa0001", 1);
    const kept = event("aaaaaaaaaaaa0002", 2);
    const other = event("bbbbbbbbbbbb0001", 1);
    await rpc("gorgona_node_ingest", [TOKEN_A, JSON.stringify([old, kept]), "{}"]);
    await rpc("gorgona_node_ingest", [TOKEN_B, JSON.stringify([other]), "{}"]);
    assert.equal((await rpc("gorgona_node_reconcile_begin", [TOKEN_A, EPOCH, 10])).state,
      "snapshot");
    assert.equal((await rpc("gorgona_node_reconcile_begin", [TOKEN_A, EPOCH, 10])).state,
      "snapshot", "begin can be retried after a lost response");
    await assert.rejects(rpc("gorgona_node_ingest", [TOKEN_A,
      JSON.stringify([event("aaaaaaaaaaaa0003", 4)]), "{}"]), /snapshot in progress/);
    const page = await rpc("gorgona_node_reconcile_page",
      [TOKEN_A, EPOCH, JSON.stringify([event(kept.event_id, 10)])]);
    assert.equal(page.results[0].status, "applied");
    const repeat = await rpc("gorgona_node_reconcile_page",
      [TOKEN_A, EPOCH, JSON.stringify([event(kept.event_id, 10)])]);
    assert.equal(repeat.results[0].status, "stale", "page retry is idempotent");
    for (const count of [0, 2]) {
      assert.deepEqual(await rpc("gorgona_node_reconcile_finish", [TOKEN_A, EPOCH, count]),
        { state: "incomplete" });
    }
    assert.equal((await db.query("select deleted from public.gorgona_events " +
      "where node_id = $1 and event_id = $2", [nodeA, old.event_id])).rows[0].deleted, false);
    const finished = await rpc("gorgona_node_reconcile_finish", [TOKEN_A, EPOCH, 1]);
    assert.equal(finished.state, "normal");
    assert.equal(finished.tombstoned, 1);
    assert.equal((await rpc("gorgona_node_reconcile_finish", [TOKEN_A, EPOCH])).state,
      "normal", "finish can be retried after a lost response");
    const rows = (await db.query(
      "select node_id, event_id, revision, deleted from public.gorgona_events order by event_id"
    )).rows;
    assert.deepEqual(rows.map((row) => [row.event_id, row.deleted]), [
      [old.event_id, true], [kept.event_id, false], [other.event_id, false]]);
    assert.equal(rows.find((row) => row.event_id === old.event_id).revision, 10);
    const late = await rpc("gorgona_node_ingest", [TOKEN_A, JSON.stringify([old]), "{}"]);
    assert.equal(late.results[0].status, "stale", "late old request cannot revive a deletion");
    const delta = await rpc("gorgona_node_ingest", [TOKEN_A,
      JSON.stringify([event("aaaaaaaaaaaa0003", 11)]), "{}"]);
    assert.equal(delta.results[0].status, "applied");
    assert.equal(rows.find((row) => row.event_id === other.event_id).node_id, nodeB);
  });

test("another token cannot finish or replace this node's snapshot", { skip: skip() },
  async () => {
    await assert.rejects(rpc("gorgona_node_reconcile_finish", [TOKEN_B, EPOCH]),
      /reconciliation epoch mismatch/);
    await assert.rejects(rpc("gorgona_node_reconcile_begin", [TOKEN_A,
      "bbbbbbbb-bbbb-4ccc-8ddd-eeeeeeeeeeee", 9]), /floor must increase/);
  });

test("a remote revision above the snapshot floor stops pruning", { skip: skip() }, async () => {
  const ahead = "aaaaaaaaaaaa0040";
  const nextEpoch = "cccccccc-bbbb-4ccc-8ddd-eeeeeeeeeeee";
  await rpc("gorgona_node_ingest", [TOKEN_A, JSON.stringify([event(ahead, 40)]), "{}"]);
  await rpc("gorgona_node_reconcile_begin", [TOKEN_A, nextEpoch, 20]);
  await assert.rejects(rpc("gorgona_node_reconcile_page", [TOKEN_A, nextEpoch,
    JSON.stringify([event(ahead, 20)])]), /remote revision exceeds snapshot floor/);
  await assert.rejects(rpc("gorgona_node_reconcile_finish", [TOKEN_A, nextEpoch]),
    /remote revision exceeds snapshot floor/);
  const [row] = (await db.query("select revision, deleted from public.gorgona_events " +
    "where node_id = $1 and event_id = $2", [nodeA, ahead])).rows;
  assert.equal(row.revision, 40);
  assert.equal(row.deleted, false);
});
