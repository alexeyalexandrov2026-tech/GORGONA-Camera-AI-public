"""Strict local queue codec; deserialization never opens evidence paths or executes code."""

from __future__ import annotations

import json
import math
from typing import Any

from ..core.types import BBox, Event, EventType, Severity
from .base import AlertPayload


def decode_event(value: Any) -> Event:
    if not isinstance(value, dict):
        raise ValueError('invalid event')
    for key in ('event_id', 'camera_id', 'camera_name', 'status'):
        if not isinstance(value.get(key), str) or len(value[key]) > 512:
            raise ValueError('invalid event identifier')
    if not isinstance(value.get('metadata'), dict):
        raise ValueError('invalid event metadata')
    if type(value.get('started_wall_ms')) is not int:
        raise ValueError('invalid observation time')
    confidence = value.get('confidence', 0)
    if not isinstance(confidence, int | float) or not math.isfinite(confidence):
        raise ValueError('invalid confidence')
    fields = dict(value)
    fields['type'] = EventType(fields['type'])
    fields['severity'] = Severity(fields['severity'])
    box = fields.get('bbox')
    if box is not None:
        if (not isinstance(box, list) or len(box) != 4
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in box)):
            raise ValueError('invalid box')
        fields['bbox'] = BBox(*box)
    return Event(**fields)


def decode_payload(raw: str, snapshot: bytes | None) -> AlertPayload:
    if len(raw) > 256_000:
        raise ValueError('payload limit')
    value = json.loads(raw)
    if not isinstance(value, dict) or value.get('schema_version') != 1:
        raise ValueError('unsupported alert schema')
    if not isinstance(value.get('title'), str) or not isinstance(value.get('body'), str):
        raise ValueError('invalid alert text')
    return AlertPayload(decode_event(value['event']), snapshot, value['title'], value['body'])
