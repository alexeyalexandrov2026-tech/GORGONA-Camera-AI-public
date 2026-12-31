// The parts of a Supabase project the migration relies on, recreated on PGlite (Postgres 17):
// the API roles, auth.users and auth.uid() from the JWT claims, Supabase's permissive default
// grants on the public schema and the realtime publication. Used by the RLS tests and by the
// local end-to-end check (fake-postgrest.mjs).

import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const MIGRATIONS = fileURLToPath(new URL("../migrations/", import.meta.url));

/** Every migration, in the order Supabase applies them (by file name). */
export const MIGRATION_FILES = readdirSync(MIGRATIONS).filter((f) => f.endsWith(".sql")).sort()
  .map((f) => join(MIGRATIONS, f));

export const SUPABASE = `
  create role anon nologin noinherit;
  create role authenticated nologin noinherit;
  create role service_role nologin noinherit bypassrls;
  create schema auth;
  create table auth.users (id uuid primary key, email text unique, email_confirmed_at timestamptz);
  create function auth.uid() returns uuid language sql stable as $$
    select nullif(current_setting('request.jwt.claims', true)::json ->> 'sub', '')::uuid $$;
  grant usage on schema auth to anon, authenticated, service_role;
  grant usage on schema public to anon, authenticated, service_role;
  alter default privileges in schema public grant all on tables to anon, authenticated, service_role;
  alter default privileges in schema public grant all on functions to anon, authenticated, service_role;
  alter default privileges in schema public grant all on sequences to anon, authenticated, service_role;
  create publication supabase_realtime;
`;

export async function loadPGlite() {
  try {
    return (await import("@electric-sql/pglite")).PGlite;
  } catch {
    if (process.env.PGLITE_URL) return (await import(process.env.PGLITE_URL)).PGlite;
    return null;
  }
}

/** A fresh database with the Supabase basics and the GORGONA migrations applied. */
export async function supabaseLike(PGlite) {
  const db = new PGlite();
  await db.exec(SUPABASE);
  for (const file of MIGRATION_FILES) await db.exec(readFileSync(file, "utf8"));
  return db;
}

/** Run one statement as an API role with the given user's claims, like PostgREST does. */
export async function asRole(db, role, user, sql, params = [], { commit = false } = {}) {
  await db.exec("begin");
  try {
    await db.query("select set_config('role', $1, true)", [role]);
    await db.query("select set_config('request.jwt.claims', $1, true)",
      [JSON.stringify(user ? { sub: user, role } : { role })]);
    const rows = (await db.query(sql, params)).rows;
    await db.exec(commit ? "commit" : "rollback");
    return rows;
  } catch (e) {
    await db.exec("rollback");
    throw e;
  }
}
