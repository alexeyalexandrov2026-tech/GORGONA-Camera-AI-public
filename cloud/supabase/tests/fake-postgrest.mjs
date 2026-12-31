// A stand-in for the hosted REST API, for the local end-to-end check only (scripts/cloud_e2e.py).
// It answers the Worker's node RPCs with the publishable key
// against the real migrations on PGlite, the way PostgREST would (anon role, one transaction, SQL
// errors as HTTP codes), and lets the check read the result back through RLS as the house's
// owner. Never deployed.

import { createServer } from "node:http";
import { asRole, loadPGlite, supabaseLike } from "./supabase-shim.mjs";

const PORT = Number(process.env.FAKE_PORT || 54321);
const PUBLISHABLE = process.env.FAKE_PUBLISHABLE || "";
const TOKEN_SHA256 = process.env.FAKE_TOKEN_SHA256 || "";
const OWNER = "00000000-0000-4000-8000-0000000000aa";

const PGlite = await loadPGlite();
if (!PGlite || !PUBLISHABLE || !TOKEN_SHA256) {
  console.error("needs PGlite, FAKE_PUBLISHABLE and FAKE_TOKEN_SHA256");
  process.exit(2);
}
const db = await supabaseLike(PGlite);
await db.query("insert into auth.users (id, email) values ($1, 'owner@example.org')", [OWNER]);
const { node_id: nodeId } = (await db.query(
  "select public.gorgona_setup_site('Test house', 'owner@example.org') as r")).rows[0].r;
await db.query("select public.gorgona_set_node_token($1, $2)", [nodeId, TOKEN_SHA256]);

// PGlite is one connection: requests take turns, like transactions would.
let turn = Promise.resolve();
const serial = (work) => (turn = turn.then(work, work));

function reply(res, status, body) {
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify(body));
}

const server = createServer((req, res) => {
  let body = "";
  req.on("data", (chunk) => { body += chunk; });
  req.on("end", () => serial(async () => {
    try {
      if (req.method === "POST" && req.url === "/rest/v1/rpc/gorgona_node_ingest") {
        // The Worker presents only the publishable key, and a new-style key only as apikey.
        if (req.headers.apikey !== PUBLISHABLE || req.headers.authorization) {
          return reply(res, 401, { message: "bad key" });
        }
        const args = JSON.parse(body);
        try {
          const [row] = await asRole(db, "anon", null,
            "select public.gorgona_node_ingest($1, $2, $3) as r",
            [args.p_token, JSON.stringify(args.p_items), JSON.stringify(args.p_backlog ?? {})],
            { commit: true });
          return reply(res, 200, row.r);
        } catch (e) {
          const status = e.code === "42501" ? 401 : e.code === "22023" ? 400 : 500;
          return reply(res, status, { code: e.code, message: e.message });
        }
      }
      const reconcile = /^\/rest\/v1\/rpc\/gorgona_node_reconcile_(begin|page|finish)$/.exec(
        req.url || "");
      if (req.method === "POST" && reconcile) {
        if (req.headers.apikey !== PUBLISHABLE || req.headers.authorization) {
          return reply(res, 401, { message: "bad key" });
        }
        const args = JSON.parse(body);
        const action = reconcile[1];
        const values = action === "begin"
          ? [args.p_token, args.p_epoch, args.p_floor]
          : action === "page"
            ? [args.p_token, args.p_epoch, JSON.stringify(args.p_items)]
            : [args.p_token, args.p_epoch, ...("p_expected" in args ? [args.p_expected] : [])];
        const placeholders = values.map((_, index) => `$${index + 1}`).join(", ");
        try {
          const [row] = await asRole(db, "anon", null,
            `select public.gorgona_node_reconcile_${action}(${placeholders}) as r`,
            values, { commit: true });
          return reply(res, 200, row.r);
        } catch (e) {
          const status = e.code === "42501" ? 401 : e.code === "22023" ? 400 : 500;
          return reply(res, status, { code: e.code, message: e.message });
        }
      }
      if (req.method === "GET" && req.url === "/debug/events") {
        return reply(res, 200, await asRole(db, "authenticated", OWNER,
          "select * from public.gorgona_events order by started_wall_ms nulls last, event_id"));
      }
      if (req.method === "GET" && req.url === "/debug/node") {
        return reply(res, 200, await asRole(db, "authenticated", OWNER,
          "select node_id, pending, oldest_pending_s, last_seen_at from public.gorgona_nodes"));
      }
      return reply(res, 404, { message: "not found" });
    } catch (e) {
      return reply(res, 500, { message: String(e) });
    }
  }));
});

server.listen(PORT, "127.0.0.1", () => {
  console.log(JSON.stringify({ ready: true, node_id: nodeId, port: PORT }));
});
