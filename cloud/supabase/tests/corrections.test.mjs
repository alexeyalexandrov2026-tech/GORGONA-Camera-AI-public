import { test, before } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { asRole, loadPGlite, supabaseLike } from "./supabase-shim.mjs";

const PGlite = await loadPGlite();
const TOKEN_A = "A".repeat(43);
const TOKEN_B = "B".repeat(43);
const OWNER_A = "00000000-0000-4000-8000-00000000000a";
const OWNER_B = "00000000-0000-4000-8000-00000000000b";
const ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee";
const digest = (value) => createHash("sha256").update(value).digest("hex");
const image = Buffer.from([0xff, 0xd8, 0xff, 0xd9]);

let db, siteA, siteB, nodeA, nodeB;
const skip = () => PGlite ? false : "PGlite is unavailable";
const rpc = (token, items) => asRole(db, "anon", null,
  "select public.gorgona_node_corrections($1, $2) as result",
  [token, JSON.stringify(items)], { commit: true });

const item = (id = ID, overrides = {}) => ({
  correction_id: id, decision_id: "11111111-2222-4333-8444-555555555555",
  event_id: "aaaaaaaaaaaa0001", camera_id: "driveway", kind: "event",
  original_label: "person", corrected_label: "animal", note: "dog", actor: "owner",
  original_confidence: 0.9, evidence_sha256: "a".repeat(64),
  crop_sha256: digest(image), crop_jpeg_b64: image.toString("base64"),
  model_version: "model-1", rules_version: "rules-1", agent_version: "agent-1",
  created_wall_ms: 1790000000000, ...overrides,
});

before(async () => {
  if (!PGlite) return;
  db = await supabaseLike(PGlite);
  await db.query("insert into auth.users (id, email) values ($1, $2), ($3, $4)",
    [OWNER_A, "owner-a@example.org", OWNER_B, "owner-b@example.org"]);
  const setup = async (name, email) => (await db.query(
    "select public.gorgona_setup_site($1, $2) as result", [name, email])).rows[0].result;
  ({ site_id: siteA, node_id: nodeA } = await setup("House A", "owner-a@example.org"));
  ({ site_id: siteB, node_id: nodeB } = await setup("House B", "owner-b@example.org"));
  await db.query("select public.gorgona_set_node_token($1, $2)", [nodeA, digest(TOKEN_A)]);
  await db.query("select public.gorgona_set_node_token($1, $2)", [nodeB, digest(TOKEN_B)]);
});

test("SQL accepts only typed, nonblank version strings", { skip: skip() }, async () => {
  for (const field of ["model_version", "agent_version", "rules_version"]) {
    for (const value of [undefined, null, 9, "", "   ", "v".repeat(101)]) {
      const [row] = await rpc(TOKEN_A, [item(ID, { [field]: value })]);
      assert.equal(row.result.results[0].status, "invalid");
    }
  }
});

test("corrections are consented, site-bound and idempotent", { skip: skip() }, async () => {
  const [first] = await rpc(TOKEN_A, [item()]);
  assert.deepEqual(first.result.results, [{ correction_id: ID, status: "applied" }]);
  const [retry] = await rpc(TOKEN_A, [item()]);
  assert.equal(retry.result.results[0].status, "duplicate");
  const [changed] = await rpc(TOKEN_A, [item(ID, { corrected_label: "vehicle" })]);
  assert.equal(changed.result.results[0].status, "conflict");
  const [noteChanged] = await rpc(TOKEN_A, [item(ID, { note: "new claim" })]);
  assert.equal(noteChanged.result.results[0].status, "conflict");
  const [other] = await rpc(TOKEN_B, [item()]);
  assert.equal(other.result.results[0].status, "applied");
  const rows = (await db.query(
    "select node_id, site_id, corrected_label, validation_status from public.gorgona_corrections " +
    "where correction_id = $1 order by node_id", [ID])).rows;
  assert.equal(rows.length, 2);
  assert.deepEqual(new Set(rows.map((row) => row.site_id)), new Set([siteA, siteB]));
  assert.ok(rows.every((row) => row.corrected_label === "animal"));
  assert.ok(rows.every((row) => row.validation_status === "unreviewed"));
  const totals = (await db.query("select node_id, total_bytes from public.gorgona_correction_usage"))
    .rows;
  assert.equal(Number(totals.find((row) => row.node_id === nodeA).total_bytes), 4);
});

test("bad evidence is rejected, storage cap pauses new uploads", { skip: skip() }, async () => {
  const badId = "bbbbbbbb-bbbb-4ccc-8ddd-eeeeeeeeeeee";
  const [bad] = await rpc(TOKEN_A, [item(badId, { crop_sha256: "0".repeat(64) })]);
  assert.equal(bad.result.results[0].status, "invalid");
  const [badBase64] = await rpc(TOKEN_A, [item(badId, { crop_jpeg_b64: "AAAA=AAA" })]);
  assert.equal(badBase64.result.results[0].status, "invalid");
  await db.query("update public.gorgona_correction_usage set total_bytes = 67108864 " +
    "where node_id = $1", [nodeA]);
  const [full] = await rpc(TOKEN_A, [item(badId)]);
  assert.equal(full.result.results[0].status, "quota_total");
  await db.query("update public.gorgona_correction_usage set total_bytes = 8388608, " +
    "daily_bytes = 8388608 where node_id = $1", [nodeA]);
  const [daily] = await rpc(TOKEN_A, [item(badId)]);
  assert.equal(daily.result.results[0].status, "quota_daily");
  const [retry] = await rpc(TOKEN_A, [item()]);
  assert.equal(retry.result.results[0].status, "duplicate",
    "already delivered records remain idempotent after the cap is reached");
  assert.equal((await db.query("select count(*)::integer as n from public.gorgona_corrections " +
    "where node_id = $1", [nodeA])).rows[0].n, 1);
});

test("browser roles cannot read or write private crops", { skip: skip() }, async () => {
  for (const role of ["anon", "authenticated"]) {
    await assert.rejects(asRole(db, role, OWNER_A,
      "select * from public.gorgona_corrections"), /permission denied/);
    await assert.rejects(asRole(db, role, OWNER_A,
      "update public.gorgona_corrections set note = 'changed'"), /permission denied/);
  }
  await assert.rejects(rpc("wrong".repeat(10), [item()]), /unknown or disabled node/);
});
