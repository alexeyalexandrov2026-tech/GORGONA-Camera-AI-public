"""What a place is to the house: the street, the perimeter, an entrance, or private ground.

A zone may say (``ZoneConfig.role``); otherwise the camera does (``CameraConfig.role``). The rank
orders them from the street inwards, so "went deeper in" is a larger rank.
"""

from __future__ import annotations

from ..config.schema import CameraConfig, ZoneConfig

ROLE_RANK = {"street": 0, "perimeter": 1, "entry": 2, "private": 3}


def role_of(zone: ZoneConfig | None, camera: CameraConfig) -> str:
    return zone.role if zone is not None and zone.role else camera.role
