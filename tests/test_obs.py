"""Tests for the observability layer: logging redaction, metrics, health.

Focus areas:
  * ``RedactingFilter`` must scrub secrets **without** stringifying non-string log args
    (a real regression: turning ``(0.87,)`` into ``("0.87",)`` breaks ``%.2f`` formatting).
  * ``Metrics`` counter/gauge/labeled semantics and snapshot isolation.
  * ``HealthRegistry`` aggregation and staleness handling.

Nothing here touches the real ``data/`` tree, the network, or the camera. The few tests that
exercise ``setup_logging`` restore the root logger afterwards so other modules are unaffected.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from pathlib import Path

import pytest

from gorgona.obs import health as health_mod
from gorgona.obs import logging as obs_logging
from gorgona.obs.health import HEALTH, Component, HealthRegistry, Status
from gorgona.obs.logging import (
    CategoryLogger,
    RedactingFilter,
    _scrub,
    get_logger,
    register_secret,
    setup_logging,
)
from gorgona.obs.metrics import METRICS, Metrics

REDACTED = "***REDACTED***"


# --------------------------------------------------------------------------------------
# helpers / fixtures
# --------------------------------------------------------------------------------------


def _rec(msg: object, args: object = None, level: int = logging.INFO) -> logging.LogRecord:
    """Build a bare LogRecord the way ``Logger._log`` would."""
    return logging.LogRecord(
        name="gorgona.test",
        level=level,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=args,
        exc_info=None,
    )


@pytest.fixture
def clean_secrets():
    """Snapshot/restore the process-wide secret set so tests cannot leak into each other."""
    saved = set(obs_logging._SECRETS)
    yield obs_logging._SECRETS
    obs_logging._SECRETS.clear()
    obs_logging._SECRETS.update(saved)


@pytest.fixture
def isolated_root_logger():
    """Let a test call ``setup_logging`` and put the root logger back afterwards."""
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    saved_configured = obs_logging._configured
    obs_logging._configured = False

    yield root

    for h in list(root.handlers):
        if h not in saved_handlers:
            root.removeHandler(h)
            with contextlib.suppress(Exception):
                h.close()
    # Re-attach pre-existing app handlers that setup_logging detached. pytest's own capture
    # handlers are re-installed per phase by the logging plugin, so re-adding them would leak.
    for h in saved_handlers:
        if type(h).__module__.startswith("_pytest"):
            continue
        if h not in root.handlers:
            root.addHandler(h)
    root.setLevel(saved_level)
    obs_logging._configured = saved_configured


# --------------------------------------------------------------------------------------
# RedactingFilter — the non-stringifying-args regression
# --------------------------------------------------------------------------------------


def test_filter_keeps_float_arg_formattable() -> None:
    """REGRESSION: 'conf=%.2f' % (0.87,) must still work after the filter runs."""
    rec = _rec("conf=%.2f", (0.87,))
    filt = RedactingFilter()

    assert filt.filter(rec) is True
    assert rec.getMessage() == "conf=0.87"


def test_filter_preserves_numeric_arg_types() -> None:
    rec = _rec("n=%d fps=%.1f", (5, 9.75))
    RedactingFilter().filter(rec)

    assert rec.args == (5, 9.75)
    assert isinstance(rec.args[0], int)
    assert isinstance(rec.args[1], float)
    assert rec.getMessage() == "n=5 fps=9.8"


def test_filter_preserves_non_string_arg_objects() -> None:
    """Non-str, non-numeric args (paths, None, bools) must not be coerced to str."""
    p = Path("C:/nowhere/cam.log")
    rec = _rec("%s %s %s", (p, None, True))
    RedactingFilter().filter(rec)

    assert rec.args[0] is p
    assert rec.args[1] is None
    assert rec.args[2] is True


def test_filter_redacted_record_collapses_args_but_renders_correctly() -> None:
    """When redaction fires the record collapses to the already-scrubbed text.

    Redaction runs on the *rendered* message, because the secret normally arrives as an argument
    while the key identifying it lives in the template. Once anything is masked the arguments are
    dropped so the template and its args can never be left inconsistent.
    """
    rec = _rec("%s conf=%.2f", ("password=hunter2", 0.91))
    RedactingFilter().filter(rec)

    assert rec.getMessage() == f"password={REDACTED} conf=0.91"
    assert rec.args == ()


def test_filter_scrubs_registered_secret_in_string_arg(clean_secrets) -> None:
    register_secret("S3cr3tCamPassw0rd")
    rec = _rec("connecting to %s", ("rtsp://test-operator:S3cr3tCamPassw0rd@10.0.0.73/live",))
    RedactingFilter().filter(rec)

    out = rec.getMessage()
    assert "S3cr3tCamPassw0rd" not in out
    assert REDACTED in out


def test_filter_scrubs_msg() -> None:
    rec = _rec("login token=abc123xyz done")
    RedactingFilter().filter(rec)

    assert rec.msg == f"login token={REDACTED} done"
    assert rec.getMessage() == f"login token={REDACTED} done"


def test_filter_leaves_non_string_msg_alone() -> None:
    """A non-str msg (e.g. an exception or number) must survive untouched."""
    exc = ValueError("camera offline")
    rec = _rec(exc)
    RedactingFilter().filter(rec)

    assert rec.msg is exc
    assert rec.getMessage() == "camera offline"


def test_filter_handles_dict_args(clean_secrets) -> None:
    register_secret("T0pS3cretValue")
    rec = _rec(
        "user=%(user)s conf=%(conf).2f",
        ({"user": "T0pS3cretValue", "conf": 0.5, "extra": 7},),
    )
    # logging collapses a single non-empty mapping arg into record.args itself.
    assert isinstance(rec.args, dict)

    RedactingFilter().filter(rec)

    # The secret matched, so the record collapses to the rendered, already-scrubbed text.
    assert rec.getMessage() == f"user={REDACTED} conf=0.50"
    assert "T0pS3cretValue" not in rec.getMessage()
    assert rec.args == ()


def test_filter_with_no_args_is_noop() -> None:
    rec = _rec("plain message")
    assert RedactingFilter().filter(rec) is True
    assert rec.args in (None, ())
    assert rec.getMessage() == "plain message"


def test_filter_never_raises_on_hostile_args() -> None:
    """Redaction must never crash the app, even on args that explode when iterated."""

    class Boom:
        def __bool__(self) -> bool:
            return True

        def __iter__(self):
            raise RuntimeError("boom")

    rec = _rec("whatever")
    rec.args = Boom()  # type: ignore[assignment]

    assert RedactingFilter().filter(rec) is True


def test_filter_always_passes_the_record_through() -> None:
    filt = RedactingFilter()
    assert filt.filter(_rec("a")) is True
    assert filt.filter(_rec("password=x", ())) is True


def test_filter_on_handler_end_to_end(clean_secrets) -> None:
    """Attached to a handler, the filter scrubs while %-formatting still works."""
    register_secret("EndToEndSecret42")
    captured: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record.getMessage())

    handler = _Capture()
    handler.addFilter(RedactingFilter())
    log = logging.getLogger("gorgona.test.e2e")
    log.handlers = [handler]
    log.propagate = False
    log.setLevel(logging.DEBUG)
    try:
        log.info("cam=%s conf=%.2f url=%s", "cam1", 0.87,
                 "rtsp://test-operator:EndToEndSecret42@10.0.0.73/live")
    finally:
        log.handlers = []

    assert len(captured) == 1
    assert "cam=cam1" in captured[0]
    assert "conf=0.87" in captured[0]
    assert "EndToEndSecret42" not in captured[0]
    assert REDACTED in captured[0]


def test_filter_keeps_keyword_placeholder_message_formattable() -> None:
    """`log.info('token=%s', tok)` must redact the value, not corrupt the format string.

    Regression: the filter used to scrub the message *template*, destroying the %-placeholder and
    causing getMessage() to raise, which silently dropped the whole log line.
    """
    rec = _rec("token=%s conf=%.2f", ("abc123", 0.87))
    RedactingFilter().filter(rec)

    out = rec.getMessage()
    assert "abc123" not in out
    assert "conf=0.87" in out


# --------------------------------------------------------------------------------------
# register_secret / _scrub
# --------------------------------------------------------------------------------------


def test_register_secret_masks_literal(clean_secrets) -> None:
    register_secret("Hunter2Password")
    assert _scrub("pass is Hunter2Password ok") == f"pass is {REDACTED} ok"


def test_register_secret_masks_every_occurrence(clean_secrets) -> None:
    register_secret("AbCdEfGhIj")
    out = _scrub("AbCdEfGhIj and again AbCdEfGhIj")
    assert "AbCdEfGhIj" not in out
    assert out.count(REDACTED) == 2


def test_register_secret_ignores_none_empty_and_short(clean_secrets) -> None:
    before = set(obs_logging._SECRETS)
    register_secret(None)
    register_secret("")
    register_secret("ab")  # shorter than the 3-char minimum
    assert set(obs_logging._SECRETS) == before
    # A 2-char string must therefore survive scrubbing untouched.
    assert _scrub("value ab here") == "value ab here"


def test_register_secret_accepts_three_chars(clean_secrets) -> None:
    register_secret("abc")
    assert "abc" in obs_logging._SECRETS
    assert _scrub("xx abc yy") == f"xx {REDACTED} yy"


def test_register_secret_is_idempotent(clean_secrets) -> None:
    register_secret("RepeatedSecret")
    register_secret("RepeatedSecret")
    assert sum(1 for s in obs_logging._SECRETS if s == "RepeatedSecret") == 1


@pytest.mark.parametrize(
    "text,expected",
    [
        ("password=hunter2", f"password={REDACTED}"),
        ("Password: hunter2", f"Password: {REDACTED}"),
        ("passwd=abc123", f"passwd={REDACTED}"),
        ("pwd=abc123", f"pwd={REDACTED}"),
        ("token=abc.def-ghi", f"token={REDACTED}"),
        ("TOKEN = zzz", f"TOKEN = {REDACTED}"),
        ("secret:shh", f"secret:{REDACTED}"),
        ("api_key=K123", f"api_key={REDACTED}"),
        ("api-key=K123", f"api-key={REDACTED}"),
        ("apikey=K123", f"apikey={REDACTED}"),
    ],
)
def test_scrub_masks_secret_bearing_patterns(text: str, expected: str, clean_secrets) -> None:
    assert _scrub(text) == expected


def test_scrub_stops_at_value_delimiters(clean_secrets) -> None:
    assert _scrub("token=abc,next=1") == f"token={REDACTED},next=1"
    assert _scrub("pwd=abc;other") == f"pwd={REDACTED};other"
    assert _scrub("pwd=abc&other=2") == f"pwd={REDACTED}&other=2"


def test_scrub_masks_multiple_patterns_in_one_line(clean_secrets) -> None:
    out = _scrub("password=a1b2c3 token=d4e5f6")
    assert out == f"password={REDACTED} token={REDACTED}"


def test_scrub_masks_bearer_credential_after_auth_scheme(clean_secrets) -> None:
    """Regression: the value group stopped at whitespace, so only the scheme word 'Bearer' was
    masked and the credential itself was written to the log in clear text."""
    out = _scrub("authorization: Bearer eyJhbGciOi.payload.sig")
    assert "eyJhbGciOi.payload.sig" not in out
    assert REDACTED in out


def test_registered_secret_masks_bearer_credential(clean_secrets) -> None:
    """Registering the literal is the mitigation that does cover the Bearer-token case."""
    register_secret("eyJhbGciOi.payload.sig")
    out = _scrub("authorization: Bearer eyJhbGciOi.payload.sig")

    assert "eyJhbGciOi.payload.sig" not in out
    assert REDACTED in out


def test_scrub_leaves_innocent_text_untouched(clean_secrets) -> None:
    text = "cam1 frames=120 fps=9.8 queue=3 detections=2"
    assert _scrub(text) == text


def test_scrub_masks_credentials_in_rtsp_url(clean_secrets) -> None:
    register_secret("CamPassw0rd!")
    out = _scrub("opening rtsp://test-operator:CamPassw0rd!@10.0.0.73/Streaming/Channels/101")
    assert "CamPassw0rd!" not in out
    assert "10.0.0.73" in out  # host is not a secret, stays readable for debugging


def test_scrub_is_a_pure_function_on_empty_input(clean_secrets) -> None:
    assert _scrub("") == ""


# --------------------------------------------------------------------------------------
# get_logger / CategoryLogger / setup_logging
# --------------------------------------------------------------------------------------


def test_get_logger_returns_category_logger() -> None:
    log = get_logger("CAMERA")
    assert isinstance(log, CategoryLogger)
    assert log.extra["category"] == "CAMERA"
    assert log.logger.name == "gorgona.camera"


def test_get_logger_uppercases_category() -> None:
    assert get_logger("stream").extra["category"] == "STREAM"


def test_get_logger_falls_back_to_system_for_unknown_category() -> None:
    log = get_logger("not-a-real-category")
    assert log.extra["category"] == "SYSTEM"
    assert log.logger.name == "gorgona.system"


def test_get_logger_honours_explicit_name() -> None:
    log = get_logger("AI", name="gorgona.ai.yolo")
    assert log.logger.name == "gorgona.ai.yolo"
    assert log.extra["category"] == "AI"


def test_category_logger_injects_category_into_extra() -> None:
    log = get_logger("EVENT")
    msg, kwargs = log.process("hello", {})
    assert msg == "hello"
    assert kwargs["extra"]["category"] == "EVENT"


def test_category_logger_does_not_override_explicit_category() -> None:
    log = get_logger("EVENT")
    _msg, kwargs = log.process("hello", {"extra": {"category": "ALERT"}})
    assert kwargs["extra"]["category"] == "ALERT"


def test_setup_logging_creates_log_file_and_redacts_on_disk(
    isolated_root_logger, clean_secrets, tmp_path: Path
) -> None:
    register_secret("D1skSecretValue")
    log_dir = tmp_path / "logs" / "nested"
    setup_logging(log_dir, level="DEBUG", console=False)

    assert log_dir.is_dir()
    log_file = log_dir / "gorgona.log"
    assert log_file.exists()

    get_logger("CAMERA").info("cam=%s conf=%.2f pw=%s", "cam1", 0.87, "D1skSecretValue")
    for h in isolated_root_logger.handlers:
        h.flush()

    text = log_file.read_text(encoding="utf-8")
    assert "D1skSecretValue" not in text
    assert REDACTED in text
    assert "conf=0.87" in text  # float arg survived redaction
    assert "[CAMERA]" in text


def test_setup_logging_is_idempotent(isolated_root_logger, tmp_path: Path) -> None:
    setup_logging(tmp_path / "logs", console=False)
    count = len(isolated_root_logger.handlers)
    setup_logging(tmp_path / "logs2", console=False)

    assert len(isolated_root_logger.handlers) == count
    assert not (tmp_path / "logs2").exists()  # second call returned before touching disk


def test_setup_logging_console_handler_optional(isolated_root_logger, tmp_path: Path) -> None:
    setup_logging(tmp_path / "logs", console=True)
    kinds = [type(h).__name__ for h in isolated_root_logger.handlers]

    assert "RotatingFileHandler" in kinds
    assert "StreamHandler" in kinds


def test_setup_logging_unknown_level_falls_back_to_info(
    isolated_root_logger, tmp_path: Path
) -> None:
    setup_logging(tmp_path / "logs", level="bogus", console=False)
    assert isolated_root_logger.level == logging.INFO


def test_setup_logging_defaults_category_for_plain_loggers(
    isolated_root_logger, tmp_path: Path
) -> None:
    """A stdlib logger with no category still formats — _CategoryFilter fills SYSTEM in."""
    setup_logging(tmp_path / "logs", level="DEBUG", console=False)
    logging.getLogger("some.third.party").warning("no category here")
    for h in isolated_root_logger.handlers:
        h.flush()

    text = (tmp_path / "logs" / "gorgona.log").read_text(encoding="utf-8")
    assert "[SYSTEM]" in text
    assert "no category here" in text


# --------------------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------------------


def test_metrics_inc_accumulates() -> None:
    m = Metrics()
    m.inc("frames_received_total")
    m.inc("frames_received_total")
    m.inc("frames_received_total")
    assert m.get("frames_received_total") == 3.0


def test_metrics_inc_with_custom_amount() -> None:
    m = Metrics()
    m.inc("bytes_written_total", 512)
    m.inc("bytes_written_total", 1.5)
    assert m.get("bytes_written_total") == 513.5


def test_metrics_inc_starts_from_zero() -> None:
    m = Metrics()
    m.inc("fresh_counter", 7)
    assert m.snapshot()["counters"]["fresh_counter"] == 7.0


def test_metrics_gauge_overwrites() -> None:
    m = Metrics()
    m.gauge("capture_fps", 9.8)
    m.gauge("capture_fps", 4.2)
    assert m.get("capture_fps") == 4.2
    assert m.snapshot()["gauges"]["capture_fps"] == 4.2


def test_metrics_gauge_accepts_zero_and_negative() -> None:
    m = Metrics()
    m.gauge("queue_depth", 0)
    assert m.get("queue_depth", default=99.0) == 0.0
    m.gauge("drift", -1.5)
    assert m.get("drift") == -1.5


def test_metrics_get_returns_default_for_unknown() -> None:
    m = Metrics()
    assert m.get("nope") == 0.0
    assert m.get("nope", default=42.0) == 42.0


def test_metrics_get_prefers_counter_over_gauge() -> None:
    m = Metrics()
    m.gauge("dual", 1.0)
    m.inc("dual", 5.0)
    assert m.get("dual") == 5.0


def test_metrics_observe_labeled_keeps_values_per_label() -> None:
    m = Metrics()
    m.observe_labeled("camera_fps", "cam1", 9.8)
    m.observe_labeled("camera_fps", "cam2", 4.1)
    labeled = m.snapshot()["labeled"]

    assert labeled["camera_fps"] == {"cam1": 9.8, "cam2": 4.1}


def test_metrics_observe_labeled_overwrites_same_label() -> None:
    m = Metrics()
    m.observe_labeled("camera_fps", "cam1", 9.8)
    m.observe_labeled("camera_fps", "cam1", 1.2)
    assert m.snapshot()["labeled"]["camera_fps"] == {"cam1": 1.2}


def test_metrics_labeled_values_are_not_visible_to_get() -> None:
    """Labeled series live in their own namespace; get() only sees counters/gauges."""
    m = Metrics()
    m.observe_labeled("camera_fps", "cam1", 9.8)
    assert m.get("camera_fps", default=-1.0) == -1.0


def test_metrics_snapshot_structure() -> None:
    m = Metrics()
    m.inc("events_total", 2)
    m.gauge("capture_fps", 9.8)
    m.observe_labeled("camera_fps", "cam1", 9.8)
    snap = m.snapshot()

    assert set(snap) == {"counters", "gauges", "labeled"}
    assert snap["counters"] == {"events_total": 2.0}
    assert snap["gauges"] == {"capture_fps": 9.8}
    assert snap["labeled"] == {"camera_fps": {"cam1": 9.8}}


def test_metrics_snapshot_of_empty_registry() -> None:
    assert Metrics().snapshot() == {"counters": {}, "gauges": {}, "labeled": {}}


def test_metrics_snapshot_is_an_isolated_copy() -> None:
    m = Metrics()
    m.inc("c", 1)
    m.gauge("g", 1)
    m.observe_labeled("l", "cam1", 1)
    snap = m.snapshot()

    snap["counters"]["c"] = 999
    snap["gauges"]["g"] = 999
    snap["labeled"]["l"]["cam1"] = 999

    assert m.get("c") == 1.0
    assert m.get("g") == 1.0
    assert m.snapshot()["labeled"]["l"]["cam1"] == 1.0


def test_metrics_inc_is_thread_safe() -> None:
    m = Metrics()

    def worker() -> None:
        for _ in range(250):
            m.inc("frames_received_total")

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert m.get("frames_received_total") == 1000.0


def test_metrics_instances_are_independent() -> None:
    a, b = Metrics(), Metrics()
    a.inc("x", 5)
    assert b.get("x") == 0.0


def test_global_metrics_registry_exists() -> None:
    assert isinstance(METRICS, Metrics)
    assert set(METRICS.snapshot()) == {"counters", "gauges", "labeled"}


# --------------------------------------------------------------------------------------
# Status / Component
# --------------------------------------------------------------------------------------


def test_status_values_are_strings() -> None:
    assert Status.OK.value == "ok"
    assert Status.DEGRADED.value == "degraded"
    assert Status.DOWN.value == "down"
    assert Status.UNKNOWN.value == "unknown"
    assert Status.OK == "ok"  # str-Enum, so it serialises cleanly to JSON


def test_status_rank_ordering() -> None:
    assert Status.OK.rank == 0
    assert Status.DEGRADED.rank == 1
    assert Status.UNKNOWN.rank == 1
    assert Status.DOWN.rank == 2
    assert Status.OK.rank < Status.DEGRADED.rank < Status.DOWN.rank


def test_component_defaults_to_unknown() -> None:
    c = Component(name="ai")
    assert c.status is Status.UNKNOWN
    assert c.detail == ""
    assert c.stale_after == 30.0
    assert c.updated_wall_ms > 0
    assert c.effective_status() is Status.UNKNOWN


def test_component_fresh_ok_stays_ok() -> None:
    c = Component(name="ai", status=Status.OK, stale_after=30.0)
    assert c.effective_status() is Status.OK


def test_component_stale_ok_degrades() -> None:
    c = Component(name="ai", status=Status.OK, stale_after=1.0)
    c.updated_monotonic -= 100.0  # pretend the last heartbeat was 100s ago
    assert c.effective_status() is Status.DEGRADED


def test_component_stale_down_stays_down() -> None:
    """Staleness only downgrades OK; an explicit DOWN must not be softened to DEGRADED."""
    c = Component(name="ai", status=Status.DOWN, stale_after=1.0)
    c.updated_monotonic -= 100.0
    assert c.effective_status() is Status.DOWN


def test_component_stale_unknown_stays_unknown() -> None:
    c = Component(name="ai", status=Status.UNKNOWN, stale_after=1.0)
    c.updated_monotonic -= 100.0
    assert c.effective_status() is Status.UNKNOWN


# --------------------------------------------------------------------------------------
# HealthRegistry
# --------------------------------------------------------------------------------------


def test_registry_register_creates_unknown_component() -> None:
    reg = HealthRegistry()
    reg.register("ai")
    snap = reg.snapshot()

    assert [c["name"] for c in snap["components"]] == ["ai"]
    assert snap["components"][0]["status"] == "unknown"


def test_registry_register_is_idempotent_and_keeps_first_stale_after() -> None:
    reg = HealthRegistry()
    reg.register("ai", stale_after=5.0)
    reg.register("ai", stale_after=999.0)

    assert len(reg.snapshot()["components"]) == 1
    assert reg._components["ai"].stale_after == 5.0


def test_registry_set_updates_status_and_detail() -> None:
    reg = HealthRegistry()
    reg.register("recorder")
    reg.set("recorder", Status.DEGRADED, "disk almost full")
    comp = reg.snapshot()["components"][0]

    assert comp["status"] == "degraded"
    assert comp["detail"] == "disk almost full"


def test_registry_set_autocreates_unregistered_component() -> None:
    reg = HealthRegistry()
    reg.set("surprise", Status.DOWN, "never registered")
    comp = reg.snapshot()["components"][0]

    assert comp["name"] == "surprise"
    assert comp["status"] == "down"


def test_registry_set_clears_detail_when_omitted() -> None:
    reg = HealthRegistry()
    reg.set("ai", Status.DOWN, "model missing")
    reg.set("ai", Status.OK)
    assert reg.snapshot()["components"][0]["detail"] == ""


def test_registry_heartbeat_refreshes_timestamps(monkeypatch: pytest.MonkeyPatch) -> None:
    reg = HealthRegistry()
    reg.register("cam1")
    reg.set("cam1", Status.OK)
    before = reg._components["cam1"].updated_monotonic

    monkeypatch.setattr(health_mod, "monotonic", lambda: before + 50.0)
    reg.heartbeat("cam1")

    assert reg._components["cam1"].updated_monotonic == before + 50.0


def test_registry_heartbeat_on_unknown_name_is_a_noop() -> None:
    reg = HealthRegistry()
    reg.heartbeat("ghost")  # must not raise
    assert reg.snapshot()["components"] == []


def test_registry_heartbeat_rescues_a_stale_ok_component() -> None:
    reg = HealthRegistry()
    reg.register("cam1", stale_after=1.0)
    reg.set("cam1", Status.OK)
    reg._components["cam1"].updated_monotonic -= 100.0
    assert reg.overall() is Status.DEGRADED

    reg.heartbeat("cam1")
    assert reg.overall() is Status.OK


def test_registry_overall_is_unknown_when_empty() -> None:
    assert HealthRegistry().overall() is Status.UNKNOWN


def test_registry_overall_all_ok() -> None:
    reg = HealthRegistry()
    for name in ("cam1", "ai", "recorder"):
        reg.set(name, Status.OK)
    assert reg.overall() is Status.OK


def test_registry_overall_returns_worst_status() -> None:
    reg = HealthRegistry()
    reg.set("cam1", Status.OK)
    reg.set("ai", Status.DEGRADED)
    reg.set("recorder", Status.DOWN)
    assert reg.overall() is Status.DOWN


def test_registry_overall_degraded_beats_ok() -> None:
    reg = HealthRegistry()
    reg.set("cam1", Status.OK)
    reg.set("ai", Status.DEGRADED, "AI down but video up")
    assert reg.overall() is Status.DEGRADED


def test_registry_overall_unknown_outranks_ok() -> None:
    reg = HealthRegistry()
    reg.set("cam1", Status.OK)
    reg.register("ai")  # never reported -> UNKNOWN
    assert reg.overall() is not Status.OK
    assert reg.overall().rank == 1


def test_registry_overall_down_beats_unknown() -> None:
    reg = HealthRegistry()
    reg.register("ai")
    reg.set("recorder", Status.DOWN)
    assert reg.overall() is Status.DOWN


def test_registry_stale_ok_component_degrades_overall_tiny_stale_after() -> None:
    """A component with a tiny stale_after degrades once its heartbeat ages out."""
    reg = HealthRegistry()
    reg.register("cam1", stale_after=0.01)
    reg.set("cam1", Status.OK)
    assert reg.overall() is Status.OK

    time.sleep(0.05)  # > stale_after, well under the 2s budget

    assert reg.overall() is Status.DEGRADED
    assert reg.snapshot()["components"][0]["status"] == "degraded"


def test_registry_stale_ok_degrades_without_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    reg = HealthRegistry()
    reg.register("cam1", stale_after=30.0)
    reg.set("cam1", Status.OK)
    now = reg._components["cam1"].updated_monotonic

    monkeypatch.setattr(health_mod, "monotonic", lambda: now + 31.0)

    assert reg.overall() is Status.DEGRADED
    assert reg.snapshot()["overall"] == "degraded"


def test_registry_snapshot_shape() -> None:
    reg = HealthRegistry()
    reg.register("cam1")
    reg.set("cam1", Status.OK, "streaming")
    snap = reg.snapshot()

    assert set(snap) == {"overall", "components"}
    assert snap["overall"] == "ok"
    assert isinstance(snap["components"], list)

    comp = snap["components"][0]
    assert set(comp) == {"name", "status", "detail", "updated_wall_ms", "age_s"}
    assert comp["name"] == "cam1"
    assert comp["status"] == "ok"
    assert comp["detail"] == "streaming"
    assert isinstance(comp["updated_wall_ms"], int)
    assert comp["updated_wall_ms"] > 0
    assert isinstance(comp["age_s"], float)
    assert comp["age_s"] >= 0.0


def test_registry_snapshot_is_json_friendly() -> None:
    import json

    reg = HealthRegistry()
    reg.set("cam1", Status.OK, "streaming")
    reg.set("ai", Status.DOWN, "engine crashed")

    payload = json.dumps(reg.snapshot())
    assert '"overall": "down"' in payload


def test_registry_snapshot_reports_every_component() -> None:
    reg = HealthRegistry()
    for name in ("cam1", "cam2", "ai", "recorder", "storage"):
        reg.set(name, Status.OK)
    snap = reg.snapshot()

    assert len(snap["components"]) == 5
    assert {c["name"] for c in snap["components"]} == {
        "cam1", "cam2", "ai", "recorder", "storage",
    }


def test_registry_snapshot_age_grows_with_time(monkeypatch: pytest.MonkeyPatch) -> None:
    reg = HealthRegistry()
    reg.set("cam1", Status.OK)
    now = reg._components["cam1"].updated_monotonic

    monkeypatch.setattr(health_mod, "monotonic", lambda: now + 12.3)

    assert reg.snapshot()["components"][0]["age_s"] == pytest.approx(12.3, abs=0.05)


def test_registry_instances_are_independent() -> None:
    a, b = HealthRegistry(), HealthRegistry()
    a.set("cam1", Status.DOWN)
    assert b.overall() is Status.UNKNOWN


def test_registry_is_thread_safe_under_concurrent_writers() -> None:
    reg = HealthRegistry()
    for i in range(4):
        reg.register(f"cam{i}", stale_after=999.0)

    def worker(idx: int) -> None:
        for _ in range(100):
            reg.set(f"cam{idx}", Status.OK)
            reg.heartbeat(f"cam{idx}")
            reg.snapshot()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert reg.overall() is Status.OK
    assert len(reg.snapshot()["components"]) == 4


def test_global_health_registry_exists() -> None:
    assert isinstance(HEALTH, HealthRegistry)
    assert set(HEALTH.snapshot()) == {"overall", "components"}
