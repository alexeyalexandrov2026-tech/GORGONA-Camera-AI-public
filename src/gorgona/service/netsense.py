"""Why a camera froze, in plain words: the network and power sensor.

A picture travels wireless camera -> recorder (over the recorder's own Wi-Fi) -> recorder's
cable -> router -> this PC's Wi-Fi. When it stops, the owner's question is "is it broken?", and
nearly always the answer is a link that went weak. This thread measures every link it can see
and names the one that failed:

- this PC: asleep (on battery until it ran out), or its Wi-Fi to the router weak or gone;
- the recorder: not answering on the network (its power or cable);
- one camera: the recorder answers and the other cameras stream, so it is that camera's own
  wireless link to the recorder (or its power);
- every camera at once while the recorder answers: the recorder itself (busy or rebooting).

It watches the power too. A laptop that goes on battery at night sleeps an hour later and the
cameras go unwatched - on 25 September for five hours. That is said at once, on every channel.
"""

from __future__ import annotations

import json
import math
import statistics
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config.schema import NetSenseConfig
from ..core.clock import monotonic, wall_ms
from ..obs.health import HEALTH, Status
from ..obs.logging import get_logger
from ..obs.netprobe import PowerState, WifiLink

log = get_logger("SYSTEM", "gorgona.netsense")

SLEEP_GAP_S = 60.0  # the loop runs every couple of seconds; a gap this long means it did not run
STALL_S = 3.0  # no frame for this long is a freeze the owner sees
SLOW_SHARE = 0.5  # below half the camera's usual rate is "slow"
USUAL_MINUTES = 60
USUAL_MIN_POINTS = 10
LOSS_BAD = 20.0  # percent of pings lost
# What the dashboard and the health lines show: the last minute of pings, so one lost echo on a
# weak Wi-Fi is not an alarm. The internet line needs three failures in a row to say "no link".
RECENT = {"recorder": 30, "gateway": 30, "internet": 6}
INTERNET_DOWN_AFTER = 3
HISTORY_MINUTES = 24 * 60
MAX_INCIDENTS = 300
INCIDENT_FILE_MAX = 1024 * 1024

# Causes that concern every camera at once, and those of one camera.
GLOBAL_CAUSES = frozenset({"sleep", "wifi_down", "router_down", "wifi_weak", "recorder_down",
                           "recorder_busy"})


@dataclass(slots=True)
class CameraReading:
    """What the supervisor knows of one camera at this moment."""

    state: str
    delivery: tuple[int, int, float] | None  # LiveStream.delivery(): frames, bytes, longest gap
    capture_fps: float = 0.0
    detail: str = ""


@dataclass(slots=True)
class Probes:
    ping: Callable[[str], float | None]
    wifi: Callable[[], WifiLink | None]
    power: Callable[[], PowerState | None]
    gateway: Callable[[str], str | None]


@dataclass(slots=True)
class LinkStats:
    sent: int = 0
    lost: int = 0
    rtts: list[float] = field(default_factory=list)

    def add(self, rtt: float | None) -> None:
        self.sent += 1
        if rtt is None:
            self.lost += 1
        else:
            self.rtts.append(rtt)

    @property
    def loss_pct(self) -> float | None:
        return round(100.0 * self.lost / self.sent, 1) if self.sent else None

    @property
    def avg_ms(self) -> float | None:
        return round(sum(self.rtts) / len(self.rtts), 1) if self.rtts else None


@dataclass(slots=True)
class CameraSample:
    state: str
    fps: float
    kbps: float | None
    gap_s: float
    usual_fps: float | None
    detail: str = ""

    @property
    def problem(self) -> str | None:
        if self.state != "streaming":
            return "down"
        if self.gap_s >= STALL_S:
            return "stall"
        if self.usual_fps and self.usual_fps >= 2 and self.fps < SLOW_SHARE * self.usual_fps:
            return "slow"
        return None


@dataclass(slots=True)
class Sample:
    at_ms: int
    recorder: LinkStats
    gateway: LinkStats | None
    internet: LinkStats
    wifi: WifiLink | None
    power: PowerState | None
    cameras: dict[str, CameraSample]


@dataclass(slots=True)
class Diagnosis:
    cause: str
    text: str


def _duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds} s"
    minutes = seconds // 60
    if minutes < 90:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60} min"


def _clock(ms: int) -> str:
    return time.strftime("%H:%M", time.localtime(ms / 1000))


def diagnose(sample: Sample, cfg: NetSenseConfig) -> dict[str, Diagnosis]:
    """A cause for every camera with a problem in this sample (see the module docstring)."""
    troubled = {cid: cam for cid, cam in sample.cameras.items() if cam.problem}
    if not troubled:
        return {}
    wifi, rec, gw = sample.wifi, sample.recorder, sample.gateway
    rec_loss = rec.loss_pct or 0.0
    gw_loss = gw.loss_pct if gw is not None else None
    weak_wifi = bool(wifi and wifi.connected and (wifi.signal_pct < cfg.weak_signal_pct
                                                  or wifi.rx_mbps < cfg.weak_link_mbps))
    shared: Diagnosis | None = None
    if wifi is not None and not wifi.connected:
        shared = Diagnosis("wifi_down", "This PC's Wi-Fi is disconnected: no link to the router")
    elif gw_loss is not None and gw_loss >= 100:
        shared = Diagnosis("router_down", "The PC cannot reach the router: the Wi-Fi link dropped")
    elif rec.sent and rec_loss >= 100:
        shared = Diagnosis("recorder_down",
                           "The recorder is not responding on the network: "
                           "check its power and cable")
    elif (rec_loss >= LOSS_BAD or (gw_loss or 0) >= LOSS_BAD or weak_wifi) and (
            len(troubled) >= 2 or rec_loss >= LOSS_BAD):
        parts = []
        if wifi is not None and wifi.connected:
            parts.append(f"signal {wifi.signal_pct}%, {wifi.rx_mbps:g} Mbit/s")
        parts.append(f"loss to the recorder {rec_loss:g}%")
        shared = Diagnosis("wifi_weak", "Weak Wi-Fi on this PC: " + ", ".join(parts))
    elif len(sample.cameras) >= 2 and len(troubled) == len(sample.cameras):
        shared = Diagnosis("recorder_busy", "The recorder is reachable but sends video from no "
                                            "camera: overloaded or restarting")
    result: dict[str, Diagnosis] = {}
    for cid, cam in troubled.items():
        if "authentication" in cam.detail.lower():
            result[cid] = Diagnosis("auth", "The recorder rejected the user name or password")
        elif shared is not None:
            result[cid] = shared
        elif cam.problem == "slow":
            result[cid] = Diagnosis(
                "camera_link", f"Weak camera signal to the recorder: {cam.fps:g} fps instead of "
                               f"the usual {cam.usual_fps:g}")
        else:
            result[cid] = Diagnosis(
                "camera_link", "The camera sends no video although the recorder is reachable: its "
                               "wireless link to the recorder, or the camera's power")
    return result


@dataclass(slots=True)
class Incident:
    scope: str  # "all" or a camera id
    cause: str
    text: str
    start_ms: int
    end_ms: int | None = None
    seen: int = 1
    missing: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"scope": self.scope, "cause": self.cause, "text": self.text,
                "start_ms": self.start_ms, "end_ms": self.end_ms}


class NetworkSensor:
    """One thread: pings every ``ping_every_s``, a full sample every ``sample_s``."""

    def __init__(self, cfg: NetSenseConfig, hosts: list[str],
                 cameras: Callable[[], dict[str, CameraReading]], data_dir: Path,
                 notify: Callable[[str, str, str], None] | None = None,
                 probes: Callable[[], Probes] | None = None) -> None:
        self._cfg = cfg
        self._hosts = sorted(set(hosts))
        self._pending_hosts: list[str] | None = None
        self._cameras = cameras
        self._dir = data_dir / "logs"
        self._notify = notify
        self._make_probes = probes or _windows_probes
        self._probes: Probes | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._gateway: str | None = None
        self._gateway_at = -1e9
        self._window = self._new_window()
        self._recent: dict[str, deque[float | None]] = {
            kind: deque(maxlen=size) for kind, size in RECENT.items()}
        self._last_sample_at = monotonic()
        self._last_tick: float | None = None
        self._last_delivery: dict[str, tuple[int, int, float]] = {}
        self._minute: list[Sample] = []
        self._minute_start = 0
        self._history: deque[dict[str, Any]] = deque(maxlen=HISTORY_MINUTES)
        self._incidents: deque[Incident] = deque(maxlen=MAX_INCIDENTS)
        self._open: dict[tuple[str, str], Incident] = {}
        self._sample: Sample | None = None
        self._diagnoses: dict[str, Diagnosis] = {}
        self._last_power: PowerState | None = None
        self._battery_warned = False
        self._load_history()

    # -- lifecycle ------------------------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        stale = self._cfg.sample_s * 4
        for name in ("net:recorder", "net:internet", "power"):
            HEALTH.register(name, stale_after=stale)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="netsense", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
        for name in ("net:recorder", "net:wifi", "net:internet", "power"):
            HEALTH.remove(name)

    def _run(self) -> None:
        try:
            self._probes = self._make_probes()
        except Exception:  # probes are best effort; without them there is nothing to say
            log.exception("network sensor could not start its probes")
            return
        while not self._stop.wait(self._cfg.ping_every_s):
            try:
                self.tick()
            except Exception:  # never let the sensor take the monitor down
                log.exception("network sensor pass failed")

    # -- one pass -------------------------------------------------------------------------------
    @staticmethod
    def _new_window() -> dict[str, LinkStats]:
        return {"recorder": LinkStats(), "gateway": LinkStats(), "internet": LinkStats()}

    def update_hosts(self, hosts: list[str]) -> None:
        """Publish the requested topology; only the probe thread resets its windows."""
        with self._lock:
            self._pending_hosts = sorted(set(hosts))

    def _apply_hosts(self) -> None:
        with self._lock:
            hosts, self._pending_hosts = self._pending_hosts, None
            if hosts is None or self._hosts == hosts:
                return
            self._hosts = hosts
            self._gateway, self._gateway_at = None, -1e9
            self._window = self._new_window()
            self._recent["gateway"].clear()
            self._recent["recorder"].clear()
            self._last_delivery.clear()
            self._minute.clear()
            self._sample = None
            self._diagnoses.clear()
            self._open.clear()

    def tick(self, now: float | None = None) -> Sample | None:
        """Ping once; every ``sample_s`` also take and judge a full sample."""
        self._apply_hosts()
        now = monotonic() if now is None else now
        probes = self._probes or self._make_probes()
        self._probes = probes
        if self._last_tick is not None and now - self._last_tick >= SLEEP_GAP_S:
            self._slept(now - self._last_tick)
        self._last_tick = now
        for host in self._hosts:
            self._ping("recorder", host)
        if now - self._gateway_at > 600 and self._hosts:
            self._gateway, self._gateway_at = probes.gateway(self._hosts[0]), now
        if self._gateway:
            self._ping("gateway", self._gateway)
        if now - self._last_sample_at < self._cfg.sample_s:
            return None
        self._ping("internet", self._cfg.internet_host)
        elapsed = max(now - self._last_sample_at, 0.001)
        self._last_sample_at = now
        window, self._window = self._window, self._new_window()
        sample = Sample(at_ms=wall_ms(), recorder=window["recorder"],
                        gateway=window["gateway"] if self._gateway else None,
                        internet=window["internet"], wifi=probes.wifi(), power=probes.power(),
                        cameras=self._read_cameras(elapsed))
        diagnoses = diagnose(sample, self._cfg)
        with self._lock:
            self._sample, self._diagnoses = sample, diagnoses
        self._track(sample.at_ms, diagnoses)
        self._watch_power(sample.power)
        self._set_health(sample)
        self._remember(sample)
        return sample

    def _ping(self, kind: str, host: str) -> None:
        assert self._probes is not None
        rtt = self._probes.ping(host)
        self._window[kind].add(rtt)
        with self._lock:
            self._recent[kind].append(rtt)

    def _rolling(self, kind: str) -> LinkStats:
        with self._lock:
            results = list(self._recent[kind])
        stats = LinkStats()
        for rtt in results:
            stats.add(rtt)
        return stats

    def _internet_down(self) -> bool:
        with self._lock:
            last = list(self._recent["internet"])[-INTERNET_DOWN_AFTER:]
        return len(last) == INTERNET_DOWN_AFTER and all(r is None for r in last)

    def _read_cameras(self, elapsed: float) -> dict[str, CameraSample]:
        out: dict[str, CameraSample] = {}
        for cid, reading in self._cameras().items():
            fps, kbps, gap = reading.capture_fps, None, 0.0
            if reading.delivery is not None:
                frames, size, gap = reading.delivery
                before = self._last_delivery.get(cid)
                self._last_delivery[cid] = reading.delivery
                if before is not None and frames >= before[0]:
                    fps = round((frames - before[0]) / elapsed, 1)
                    kbps = round((size - before[1]) * 8 / 1000 / elapsed, 1)
            out[cid] = CameraSample(reading.state, fps, kbps, round(gap, 1), self._usual(cid),
                                    reading.detail)
        return out

    def _usual(self, camera_id: str) -> float | None:
        with self._lock:
            points = [m["cams"][camera_id][0] for m in list(self._history)[-USUAL_MINUTES:]
                      if camera_id in m.get("cams", {}) and m["cams"][camera_id][0]]
        return round(statistics.median(points), 1) if len(points) >= USUAL_MIN_POINTS else None

    # -- incidents ------------------------------------------------------------------------------
    def _track(self, at_ms: int, diagnoses: dict[str, Diagnosis]) -> None:
        present: dict[tuple[str, str], str] = {}
        for cid, d in diagnoses.items():
            scope = "all" if d.cause in GLOBAL_CAUSES else cid
            present[(scope, d.cause)] = d.text
        with self._lock:
            for key, text in present.items():
                incident = self._open.get(key)
                if incident is None:
                    self._open[key] = Incident(key[0], key[1], text, at_ms)
                else:
                    incident.seen += 1
                    incident.missing = 0
                    incident.text = text
            for key, incident in list(self._open.items()):
                if key in present:
                    continue
                incident.missing += 1
                if incident.missing >= 2:
                    del self._open[key]
                    if incident.seen >= 2:  # a single bad sample is not an incident
                        incident.end_ms = at_ms
                        self._close(incident)

    def _close(self, incident: Incident) -> None:
        self._incidents.append(incident)
        self._append("network-incidents.jsonl", incident.to_dict(), rotate=True)

    def _slept(self, gap_s: float) -> None:
        end = wall_ms()
        start = end - int(gap_s * 1000)
        before = self._last_power
        why = (" Before that the PC was on battery — it probably ran flat."
               if before is not None and not before.plugged else "")
        text = (f"From {_clock(start)} to {_clock(end)} the PC slept or the program was not "
                f"running ({_duration(gap_s)}): the cameras were not guarded.{why}")
        incident = Incident("all", "sleep", text, start, end, seen=2)
        with self._lock:
            self._close(incident)
        log.warning("network sensor: no pass for %.0f s (sleep?)", gap_s)
        self._say("PC was not guarding for " + _duration(gap_s), text, "high")

    # -- power ----------------------------------------------------------------------------------
    def _watch_power(self, power: PowerState | None) -> None:
        before, self._last_power = self._last_power, power
        if power is None or power.percent is None:
            return
        charge = f"charge {power.percent:.0f}%"
        if before is not None and before.plugged and not power.plugged:
            left = (f", about {_duration(power.seconds_left)} left"
                    if power.seconds_left else "")
            self._say("PC switched to battery",
                      f"The laptop lost mains power ({charge}{left}). When the battery runs out "
                      "the PC will sleep and the cameras will stop guarding. Check the charger.",
                      "high")
        elif before is not None and not before.plugged and power.plugged:
            self._battery_warned = False
            self._say("PC power restored", f"The laptop is on mains power again ({charge}).",
                      "warning")
        if (not power.plugged and power.percent <= self._cfg.battery_low_pct
                and not self._battery_warned):
            self._battery_warned = True
            self._say("PC battery almost empty",
                      f"{power.percent:.0f}% left. Plug in the charger, or the PC will sleep "
                      "and the cameras will stop guarding.", "critical")

    def _say(self, title: str, text: str, severity: str) -> None:
        if self._notify is not None:
            try:
                self._notify(title, text, severity)
            except Exception:  # a failed notice must not stop the sensor
                log.exception("network sensor notice failed")

    # -- health lines ---------------------------------------------------------------------------
    def _set_health(self, sample: Sample) -> None:
        rec = self._rolling("recorder")
        if rec.sent:
            loss = rec.loss_pct or 0.0
            silent = (sample.recorder.loss_pct or 0.0) >= 100  # nothing back in this sample
            status = (Status.DOWN if silent else
                      Status.DEGRADED if loss >= LOSS_BAD else Status.OK)
            detail = ("not responding" if silent or rec.avg_ms is None else
                      f"ping {rec.avg_ms:g} ms, loss over a minute {loss:g}%")
            HEALTH.set("net:recorder", status, detail)
        wifi = sample.wifi
        if wifi is not None:
            if not wifi.connected:
                HEALTH.set("net:wifi", Status.DOWN, "disconnected")
            else:
                weak = (wifi.signal_pct < self._cfg.weak_signal_pct
                        or wifi.rx_mbps < self._cfg.weak_link_mbps)
                HEALTH.set("net:wifi", Status.DEGRADED if weak else Status.OK,
                           f"{'weak: ' if weak else ''}signal {wifi.signal_pct}%, "
                           f"{wifi.rx_mbps:g} Mbit/s, {wifi.band}".rstrip(", "))
        inet = self._rolling("internet")
        if inet.sent:
            if self._internet_down():
                HEALTH.set("net:internet", Status.DOWN, "no connection")
            else:
                HEALTH.set("net:internet", Status.OK,
                           f"ping {inet.avg_ms:g} ms" if inet.avg_ms is not None else "checking")
        power = sample.power
        if power is not None and power.percent is not None:
            if power.plugged:
                HEALTH.set("power", Status.OK, f"on mains, charge {power.percent:.0f}%")
            else:
                low = power.percent <= self._cfg.battery_low_pct
                HEALTH.set("power", Status.DOWN if low else Status.DEGRADED,
                           f"on battery, charge {power.percent:.0f}%")
        elif power is not None:
            HEALTH.set("power", Status.OK, "on mains")

    # -- history --------------------------------------------------------------------------------
    def _remember(self, sample: Sample) -> None:
        minute = sample.at_ms // 60000 * 60000
        if self._minute and minute != self._minute_start:
            record = self._aggregate(self._minute_start, self._minute)
            with self._lock:
                self._history.append(record)
            self._append(time.strftime("netsense-%Y%m%d.jsonl",
                                       time.localtime(self._minute_start / 1000)), record)
            self._minute = []
        self._minute_start = minute
        self._minute.append(sample)

    @staticmethod
    def _aggregate(start_ms: int, samples: list[Sample]) -> dict[str, Any]:
        def mean(values: list[float]) -> float | None:
            return round(sum(values) / len(values), 1) if values else None

        rec = LinkStats()
        for s in samples:
            rec.sent += s.recorder.sent
            rec.lost += s.recorder.lost
            rec.rtts += s.recorder.rtts
        inet = [r for s in samples for r in s.internet.rtts]
        wifi = [s.wifi for s in samples if s.wifi is not None and s.wifi.connected]
        last = samples[-1]
        cams: dict[str, list[float | None]] = {}
        for cid in last.cameras:
            got = [s.cameras[cid] for s in samples if cid in s.cameras]
            kbps = [c.kbps for c in got if c.kbps is not None]
            cams[cid] = [mean([c.fps for c in got]) or 0.0, mean(kbps),
                         max(c.gap_s for c in got)]
        return {
            "t": start_ms, "rec_ms": rec.avg_ms, "rec_loss": rec.loss_pct,
            "inet_ms": mean(inet), "wifi": mean([float(w.signal_pct) for w in wifi]),
            "rx": mean([w.rx_mbps for w in wifi]),
            "plugged": last.power.plugged if last.power else None,
            "battery": last.power.percent if last.power else None, "cams": cams,
        }

    def _append(self, name: str, record: dict[str, Any], rotate: bool = False) -> None:
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            path = self._dir / name
            if rotate and path.exists() and path.stat().st_size > INCIDENT_FILE_MAX:
                path.replace(path.with_suffix(".jsonl.1"))
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError as exc:
            log.debug("network sensor could not write %s: %s", name, exc)
        self._prune()

    def _prune(self) -> None:
        cutoff = time.strftime("netsense-%Y%m%d.jsonl",
                               time.localtime(wall_ms() / 1000 - self._cfg.keep_days * 86400))
        try:
            for path in self._dir.glob("netsense-*.jsonl"):
                if path.name < cutoff:
                    path.unlink()
        except OSError:
            pass

    def _load_history(self) -> None:
        since = wall_ms() - HISTORY_MINUTES * 60000
        records: list[dict[str, Any]] = []
        for days_ago in (1, 0):
            name = time.strftime("netsense-%Y%m%d.jsonl",
                                 time.localtime(wall_ms() / 1000 - days_ago * 86400))
            try:
                lines = (self._dir / name).read_text(encoding="utf-8").splitlines()
            except FileNotFoundError:
                continue
            except (OSError, UnicodeError) as exc:
                log.warning("Skipping unreadable network history (%s)", type(exc).__name__)
                continue
            invalid = 0
            for line in lines:
                try:
                    record = json.loads(line)
                    if not isinstance(record, dict) or type(record.get("t")) is not int:
                        raise ValueError
                    cameras = record.get("cams", {})
                    if not isinstance(cameras, dict) or any(
                            not isinstance(values, list) or not values
                            or type(values[0]) not in (int, float)
                            or not math.isfinite(values[0]) for values in cameras.values()):
                        raise ValueError
                    if record["t"] >= since:
                        records.append(record)
                except (ValueError, OverflowError):
                    invalid += 1
            if invalid:
                log.warning("Skipped %d malformed network history rows in %s", invalid, name)
        self._history.extend(sorted(records, key=lambda r: int(r["t"]))[-HISTORY_MINUTES:])
        try:
            saved = (self._dir / "network-incidents.jsonl").read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except (OSError, UnicodeError) as exc:
            log.warning("Skipping unreadable network incidents (%s)", type(exc).__name__)
            return
        invalid = 0
        for line in saved.splitlines()[-MAX_INCIDENTS:]:
            try:
                data = json.loads(line)
                if (not isinstance(data, dict)
                        or any(not isinstance(data.get(k), str) for k in ("scope", "cause", "text"))
                        or type(data.get("start_ms")) is not int
                        or (data.get("end_ms") is not None and type(data["end_ms"]) is not int)):
                    raise ValueError
                self._incidents.append(Incident(data["scope"], data["cause"], data["text"],
                                                data["start_ms"], data.get("end_ms"), 2))
            except ValueError:
                invalid += 1
        if invalid:
            log.warning("Skipped %d malformed network incidents", invalid)

    # -- what the dashboard shows ---------------------------------------------------------------
    def camera_diagnosis(self, camera_id: str) -> dict[str, str] | None:
        with self._lock:
            d = self._diagnoses.get(camera_id)
        return {"cause": d.cause, "text": d.text} if d else None

    @property
    def status(self) -> dict[str, Any]:
        with self._lock:
            sample, diagnoses = self._sample, dict(self._diagnoses)
            history = list(self._history)
            open_now = [i.to_dict() for i in self._open.values() if i.seen >= 2]
            incidents = [i.to_dict() for i in self._incidents]
        since = wall_ms() - HISTORY_MINUTES * 60000
        now: dict[str, Any] = {}
        if sample is not None:
            wifi = sample.wifi
            rec, gw, inet = (self._rolling(k) for k in ("recorder", "gateway", "internet"))
            now = {
                "at_ms": sample.at_ms,
                # The last minute of pings (RECENT), not just the last ten seconds.
                "recorder": {"hosts": self._hosts, "ping_ms": rec.avg_ms,
                             "loss_pct": rec.loss_pct},
                "gateway": ({"host": self._gateway, "ping_ms": gw.avg_ms,
                             "loss_pct": gw.loss_pct} if self._gateway else None),
                "internet": {"host": self._cfg.internet_host,
                             "ping_ms": None if self._internet_down() else inet.avg_ms},
                "wifi": ({"connected": wifi.connected, "ssid": wifi.ssid,
                          "signal_pct": wifi.signal_pct, "rx_mbps": wifi.rx_mbps,
                          "tx_mbps": wifi.tx_mbps, "band": wifi.band, "channel": wifi.channel}
                         if wifi is not None else None),
                "power": ({"plugged": sample.power.plugged, "percent": sample.power.percent,
                           "seconds_left": sample.power.seconds_left}
                          if sample.power is not None else None),
                "cameras": {cid: {"state": c.state, "fps": c.fps, "usual_fps": c.usual_fps,
                                  "kbps": c.kbps, "gap_s": c.gap_s, "problem": c.problem,
                                  "cause": diagnoses[cid].cause if cid in diagnoses else None,
                                  "text": diagnoses[cid].text if cid in diagnoses else None}
                            for cid, c in sample.cameras.items()},
            }
        return {"enabled": True, "now": now, "history": history, "open": open_now,
                "incidents": [i for i in incidents if (i["end_ms"] or 0) >= since][::-1]}


def _windows_probes() -> Probes:
    from ..obs.netprobe import IcmpPinger, WifiReader, lan_gateway, power_state

    pinger = IcmpPinger()
    wifi = WifiReader()
    return Probes(ping=pinger.ping, wifi=wifi.read, power=power_state, gateway=lan_gateway)
