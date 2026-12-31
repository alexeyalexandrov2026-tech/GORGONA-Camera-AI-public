// Bundles the feed page's script with supabase-js into public/feed.bundle.js.
// Runs before every `wrangler dev` / `wrangler deploy` ([build] in wrangler.toml).
// GORGONA_NODE_PATHS (optional, ;-separated on Windows) adds module folders to resolve from.

import { build } from "esbuild";
import { delimiter, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const extra = (process.env.GORGONA_NODE_PATHS || "").split(delimiter).filter(Boolean);

await build({
  entryPoints: [join(here, "feed", "feed.js")],
  outfile: join(here, "public", "feed.bundle.js"),
  bundle: true,
  format: "esm",
  platform: "browser",
  target: "es2022",
  minify: true,
  legalComments: "none",
  nodePaths: extra,
  logLevel: "warning",
});
