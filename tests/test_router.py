from __future__ import annotations

from unittest.mock import Mock

import pytest

from gorgona.service.router import Gateway, GatewayError


def gateway() -> Gateway:
    value = Gateway.__new__(Gateway)
    value.local_address = "10.0.0.2"
    return value


def test_refuses_to_overwrite_another_port_mapping() -> None:
    value = gateway()
    value.mapping = Mock(return_value={"NewInternalClient": "10.0.0.99"})
    value.call = Mock()
    with pytest.raises(GatewayError, match="already used"):
        value.ensure_mapping(8843, 8843, "GORGONA")
    value.call.assert_not_called()


def test_removal_never_deletes_another_apps_mapping() -> None:
    value = gateway()
    value.mapping = Mock(return_value={"NewInternalClient": "10.0.0.2",
                                      "NewInternalPort": "8843",
                                      "NewPortMappingDescription": "Another app"})
    value.call = Mock()
    value.remove_mapping(8843, 8843, "GORGONA")
    value.call.assert_not_called()


def test_mapping_is_verified_after_creation() -> None:
    value = gateway()
    value.mapping = Mock(side_effect=[None, {"NewInternalClient": "10.0.0.2",
                                            "NewInternalPort": "8843",
                                            "NewPortMappingDescription": "GORGONA"}])
    value.call = Mock(return_value={})
    value.ensure_mapping(8843, 8843, "GORGONA")
    assert value.call.call_args.args[0] == "AddPortMapping"


def test_our_mapping_to_a_previous_address_is_moved_to_this_one() -> None:
    """After a restart DHCP gave the PC another address; the router still forwarded to the old."""
    value = gateway()
    value.mapping = Mock(side_effect=[
        {"NewInternalClient": "10.0.0.99", "NewInternalPort": "8843",
         "NewPortMappingDescription": "GORGONA"},
        {"NewInternalClient": "10.0.0.2", "NewInternalPort": "8843",
         "NewPortMappingDescription": "GORGONA"},
    ])
    value.call = Mock(return_value={})
    value.ensure_mapping(8843, 8843, "GORGONA")
    actions = [c.args[0] for c in value.call.call_args_list]
    assert actions == ["DeletePortMapping", "AddPortMapping"]
    assert value.call.call_args.args[1]["NewInternalClient"] == "10.0.0.2"


def test_another_apps_mapping_on_the_port_is_still_left_alone() -> None:
    value = gateway()
    value.mapping = Mock(return_value={"NewInternalClient": "10.0.0.99",
                                      "NewInternalPort": "8843",
                                      "NewPortMappingDescription": "Game console"})
    value.call = Mock()
    with pytest.raises(GatewayError, match="already used"):
        value.ensure_mapping(8843, 8843, "GORGONA")
    value.call.assert_not_called()


def test_the_listener_follows_the_address_the_pc_has_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gorgona.service import remote

    class Probe:
        def __init__(self, *args: object) -> None:
            self.target: tuple[str, int] | None = None

        def __enter__(self) -> Probe:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def connect(self, target: tuple[str, int]) -> None:
            self.target = target

        def getsockname(self) -> tuple[str, int]:
            return ("10.0.0.204", 50123)

    monkeypatch.setattr(remote.socket, "socket", Probe)
    url = "http://10.0.0.1:49152/IGDdevicedesc_brlan0.xml"
    assert remote.lan_address("10.0.0.169", url) == "10.0.0.204"


def test_without_a_route_to_the_router_the_configured_address_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gorgona.service import remote

    def no_network(*args: object) -> object:
        raise OSError("network is unreachable")

    monkeypatch.setattr(remote.socket, "socket", no_network)
    assert remote.lan_address("10.0.0.169", "http://10.0.0.1:49152/x.xml") == "10.0.0.169"


def test_cgnat_is_reported_instead_of_claiming_remote_access() -> None:
    value = gateway()
    value.call = Mock(return_value={"NewExternalIPAddress": "100.64.0.1"})
    with pytest.raises(GatewayError, match="CGNAT"):
        value.external_ip()
