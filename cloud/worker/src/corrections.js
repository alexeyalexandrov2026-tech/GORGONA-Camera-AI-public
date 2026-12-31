// Exact, consented correction payload accepted from the local gateway.
// Site identity comes only from the node credential in Postgres, never this JSON body.
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const EVENT = /^[A-Za-z0-9_-]{8,64}$/;
const CAMERA = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const LABEL = /^[a-z][a-z0-9_ -]{0,63}$/;
const HASH = /^[0-9a-f]{64}$/;
const BASE64 = /^[A-Za-z0-9+/]+={0,2}$/;
const VERSION = /^[^\x00-\x1f\x7f]{1,100}$/u;
const version = (v) => typeof v === "string" && v.trim().length > 0 && VERSION.test(v);
const object = (v) => v !== null && typeof v === "object" && !Array.isArray(v);

export function cleanCorrection(value) {
  if (!object(value) || !UUID.test(value.correction_id) || !UUID.test(value.decision_id)
      || !EVENT.test(value.event_id) || !CAMERA.test(value.camera_id)
      || !["event", "threat"].includes(value.kind)
      || !LABEL.test(value.original_label) || !LABEL.test(value.corrected_label)
      || typeof value.note !== "string" || value.note.length > 500
      || value.actor !== "owner"
      || typeof value.original_confidence !== "number"
      || !Number.isFinite(value.original_confidence)
      || value.original_confidence < 0 || value.original_confidence > 1
      || (value.evidence_sha256 !== null && !HASH.test(value.evidence_sha256))
      || !HASH.test(value.crop_sha256)
      || typeof value.crop_jpeg_b64 !== "string"
      || value.crop_jpeg_b64.length > 131072
      || value.crop_jpeg_b64.length % 4 !== 0
      || !BASE64.test(value.crop_jpeg_b64)
      || !version(value.model_version) || !version(value.rules_version)
      || !version(value.agent_version)
      || !Number.isSafeInteger(value.created_wall_ms) || value.created_wall_ms <= 0) return null;
  return {
    correction_id: value.correction_id, decision_id: value.decision_id,
    event_id: value.event_id, camera_id: value.camera_id, kind: value.kind,
    original_label: value.original_label, corrected_label: value.corrected_label,
    note: value.note, actor: value.actor,
    original_confidence: value.original_confidence,
    evidence_sha256: value.evidence_sha256, crop_sha256: value.crop_sha256,
    crop_jpeg_b64: value.crop_jpeg_b64,
    model_version: value.model_version, rules_version: value.rules_version,
    agent_version: value.agent_version, created_wall_ms: value.created_wall_ms,
  };
}

export function splitCorrections(body) {
  if (!object(body) || !Array.isArray(body.items) || body.items.length > 10) return null;
  const valid = [];
  const invalid = [];
  for (const item of body.items) {
    const cleaned = cleanCorrection(item);
    if (cleaned) valid.push(cleaned);
    else if (object(item) && UUID.test(item.correction_id)) {
      invalid.push({ correction_id: item.correction_id, status: "invalid" });
    } else return null;
  }
  return { valid, invalid };
}
