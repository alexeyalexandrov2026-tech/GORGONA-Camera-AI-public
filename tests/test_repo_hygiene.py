"""What the repository itself ships: safe default settings and no one's home network.

``config/gorgona.yaml`` is what a developer checkout runs with, so it must not reach real cameras
or open the dashboard to the LAN. Docs and example configs use documentation addresses (RFC 5737)
rather than the private addresses of a real home.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from gorgona.config.loader import load_config

ROOT = Path(__file__).resolve().parents[1]
CONFIGS = sorted((ROOT / "config").glob("*.yaml"))
# A private IPv4 address, unless it is part of a Windows path (a vendor build folder).
PRIVATE_V4 = re.compile(
    r"(?<![\\\w.])(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?![\\\w])"
)
GLOBAL_V6_PREFIX = re.compile(
    r"\b2[0-9a-f]{3}:(?!db8:)[0-9a-f]{1,4}:[0-9a-f]{1,4}:[0-9a-f]{1,4}::/\d+"
)


def test_the_checked_in_config_is_a_safe_default() -> None:
    cfg = load_config(ROOT / "config" / "gorgona.yaml", root=ROOT)
    assert cfg.cameras == []
    assert cfg.dashboard.lan_enabled is False


@pytest.mark.parametrize("path", CONFIGS, ids=lambda p: p.name)
def test_every_shipped_config_loads_and_keeps_the_lan_closed(path: Path, tmp_path: Path) -> None:
    cfg = load_config(path, root=tmp_path)
    assert cfg.dashboard.lan_enabled is False


@pytest.mark.parametrize("folder", ["docs", "config"])
def test_no_home_network_addresses_in_docs_or_config(folder: str) -> None:
    found = []
    for path in sorted((ROOT / folder).rglob("*")):
        if path.suffix not in {".md", ".yaml", ".yml", ".txt"}:
            continue
        text = path.read_text(encoding="utf-8")
        for pattern in (PRIVATE_V4, GLOBAL_V6_PREFIX):
            found += [f"{path.relative_to(ROOT)}:{text[:m.start()].count(chr(10)) + 1}"
                      for m in pattern.finditer(text)]
    assert not found, found
