// The Drive archive information site: a static page that must carry a policy allowing nothing
// but its own inline style block.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";
import site, { STYLE } from "../../drive-archive-site/worker.js";

test("every page carries a CSP that allows only its own style block", async () => {
  for (const path of ["/", "/privacy", "/terms"]) {
    const res = await site.fetch(new Request(`https://archive.example${path}`));
    assert.equal(res.status, 200, path);
    const csp = res.headers.get("content-security-policy");
    const hash = createHash("sha256").update(STYLE).digest("base64");
    assert.equal(csp, `default-src 'none'; style-src 'sha256-${hash}'; base-uri 'none'; ` +
      "form-action 'none'; frame-ancestors 'none'", path);
    assert.equal(res.headers.get("x-frame-options"), "DENY");
    const html = await res.text();
    assert.ok(html.includes(`<style>${STYLE}</style>`), "the hashed text is exactly what is served");
    assert.ok(!/<script|\son[a-z]+=|\sstyle=/i.test(html), "nothing inline but the style block");
  }
});
