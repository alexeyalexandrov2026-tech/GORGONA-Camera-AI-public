// What a node may send, rebuilt field by field. Anything not listed here is dropped at this
// boundary even if a newer PC build starts sending it: pictures, Windows paths, plates and free
// text never reach the database through this Worker.

// A byte order mark at the very start (written as a code point: the file stays plain ASCII).
const BOM_AT_START = new RegExp("^" + String.fromCharCode(0xfeff));

export const MAX_BODY = 256 * 1024;
export const MAX_ITEMS = 100;
export const MAX_OBJECTS = 100;

const EVENT_ID = /^[A-Za-z0-9_-]{8,64}$/;
const CAMERA_ID = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const TYPE = /^[a-z][a-z_]{2,39}$/;
const LABEL = /^[a-z][a-z ]{0,31}$/;
const SEVERITIES = new Set(["info", "warning", "high", "critical"]);
const STATUSES = new Set(["active", "closed"]);
const THREATS = new Set(["none", "low", "medium", "high", "critical"]);
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

const isObject = (v) => typeof v === "object" && v !== null && !Array.isArray(v);
const isTime = (v) => Number.isSafeInteger(v) && v > 0;
const isFraction = (v) => typeof v === "number" && Number.isFinite(v) && v >= 0 && v <= 1;

/** One item as the database will get it, or null if it can never be accepted. */
export function cleanItem(item) {
  if (!isObject(item) || typeof item.event_id !== "string" || !EVENT_ID.test(item.event_id)
      || !Number.isSafeInteger(item.revision) || item.revision <= 0
      || typeof item.deleted !== "boolean" || !isObject(item.payload)) {
    return null;
  }
  const p = item.payload;
  if (typeof p.camera_id !== "string" || !CAMERA_ID.test(p.camera_id)) return null;
  const base = { event_id: item.event_id, revision: item.revision, deleted: item.deleted };
  if (item.deleted) return { ...base, payload: { camera_id: p.camera_id } };

  if (typeof p.type !== "string" || !TYPE.test(p.type)) return null;
  if (!SEVERITIES.has(p.severity) || !STATUSES.has(p.status)) return null;
  if (!isTime(p.started_wall_ms)) return null;
  if (p.ended_wall_ms != null && (!isTime(p.ended_wall_ms)
      || p.ended_wall_ms < p.started_wall_ms)) return null;
  if (!isFraction(p.confidence)) return null;
  if (p.object_class != null && (typeof p.object_class !== "string" || !LABEL.test(p.object_class)))
    return null;
  if (p.threat_level != null && !THREATS.has(p.threat_level)) return null;
  if (!Array.isArray(p.objects) || p.objects.length > MAX_OBJECTS) return null;
  const objects = [];
  for (const o of p.objects) {
    if (!isObject(o) || typeof o.label !== "string" || !LABEL.test(o.label)
        || !isFraction(o.confidence)) {
      return null;
    }
    objects.push({ label: o.label, confidence: o.confidence });
  }
  return {
    ...base,
    payload: {
      camera_id: p.camera_id, type: p.type, severity: p.severity, status: p.status,
      started_wall_ms: p.started_wall_ms, ended_wall_ms: p.ended_wall_ms ?? null,
      confidence: p.confidence, object_class: p.object_class ?? null, objects,
      threat_level: p.threat_level ?? null,
      has_snapshot: p.has_snapshot === true, has_clip: p.has_clip === true,
    },
  };
}

/** The backlog numbers the PC reports with every batch; anything odd becomes absent. */
export function cleanBacklog(backlog) {
  if (!isObject(backlog)) return {};
  const out = {};
  if (Number.isSafeInteger(backlog.pending) && backlog.pending >= 0) out.pending = backlog.pending;
  if (typeof backlog.oldest_age_s === "number" && Number.isFinite(backlog.oldest_age_s)
      && backlog.oldest_age_s >= 0) {
    out.oldest_age_s = backlog.oldest_age_s;
  }
  return out;
}

/**
 * Split a request into what goes to the database and what is answered "invalid" here.
 * Returns null when the envelope itself is wrong (the node narrows its batch on a 400).
 */
export function splitBatch(body) {
  if (!isObject(body) || !Array.isArray(body.items) || body.items.length > MAX_ITEMS) return null;
  const valid = [];
  const invalid = [];
  for (const item of body.items) {
    const clean = cleanItem(item);
    if (clean) valid.push(clean);
    else if (isObject(item) && typeof item.event_id === "string"
             && Number.isSafeInteger(item.revision)) {
      invalid.push({ event_id: item.event_id, revision: item.revision, status: "invalid" });
    } else {
      return null; // not even answerable: the whole request is malformed
    }
  }
  return { valid, invalid, backlog: cleanBacklog(body.backlog) };
}

/**
 * NODE_KEYS: {"<sha256 of the credential>": "<node uuid>"} - an optional early allowlist; the
 * database decides in the end (gorgona_node_ingest compares the node's stored digest).
 */
export function parseNodeKeys(raw) {
  let map;
  try {
    // A secret piped from Windows PowerShell 5.1 arrives with a UTF-8 byte order mark.
    map = JSON.parse(String(raw || "{}").replace(BOM_AT_START, "").trim() || "{}");
  } catch {
    return new Map();
  }
  const keys = new Map();
  if (!isObject(map)) return keys;
  for (const [digest, node] of Object.entries(map)) {
    if (/^[0-9a-f]{64}$/.test(digest) && typeof node === "string" && UUID.test(node)) {
      keys.set(digest, node);
    }
  }
  return keys;
}

export async function sha256Hex(text) {
  const bytes = new TextEncoder().encode(text);
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}
