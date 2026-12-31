import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { basename } from "node:path";
import { MIGRATION_FILES, loadPGlite, supabaseLike } from "./supabase-shim.mjs";

const instructions = readFileSync(new URL("../../../docs/CLOUD_SETUP_RU.md", import.meta.url), "utf8");
const PGlite = await loadPGlite();

test("setup instructions follow the exact migration order used in PGlite", () => {
  const files = [...instructions.matchAll(/`([0-9]{14}_[a-z_0-9]+\.sql)`/g)].map(m => m[1]);
  assert.deepEqual(files, MIGRATION_FILES.map(path => basename(path)));
  assert.doesNotMatch(instructions, /не покидает ПК/);
});

test("documented setup SQL requires confirmation for existing and invited members",
  { skip: !PGlite }, async () => {
    const db = await supabaseLike(PGlite);
    const sql = [...instructions.matchAll(/```sql\s*([\s\S]*?)\s*```/g)].map(m => m[1]);
    const owner = sql.find(q => q.includes("gorgona_setup_site("));
    const member = sql.find(q => q.includes("insert into public.gorgona_site_members"));
    const pending = sql.find(q => q.includes("insert into gorgona_private.gorgona_pending_members"));
    const token = sql.find(q => q.includes("select public.gorgona_set_node_token"));
    try {
      await db.exec("insert into auth.users(id,email) values " +
        "(gen_random_uuid(),'owner@example.org'), (gen_random_uuid(),'guard@example.org')");
      assert.equal((await db.query(owner)).rows.length, 0);
      await db.exec("update auth.users set email_confirmed_at=now() where email='owner@example.org'");
      const [result] = (await db.query(owner)).rows;
      const { site_id, node_id } = Object.values(result)[0];
      await db.exec(token.replaceAll("<node_id>", node_id).replaceAll("<отпечаток>", "a".repeat(64)));
      const grant = member.replaceAll("<site_id>", site_id);
      const grants = async () => (await db.query("select * from public.gorgona_camera_grants")).rows;
      await db.exec(grant);
      assert.equal((await grants()).length, 0);
      await db.exec("update auth.users set email_confirmed_at=now() where email='guard@example.org'");
      await db.exec(grant);
      assert.equal((await grants()).length, 1);
      await db.exec(pending.replaceAll("<site_id>", site_id));
      await db.exec("insert into auth.users(id,email) values (gen_random_uuid(),'new@example.org')");
      assert.equal((await grants()).length, 1);
      await db.exec("update auth.users set email_confirmed_at=now() where email='new@example.org'");
      assert.equal((await grants()).length, 2);
    } finally {
      await db.close();
    }
});
