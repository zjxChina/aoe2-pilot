"""Camera-only companion for the AoE2Control Agent Bridge."""

from importlib.resources import files
import os
from math import isfinite
from pathlib import Path
from uuid import uuid4

from .pipe import PipeError, exchange


VIEW_MODULE_NAME = "aoe2_pilot_view"
VIEW_MODULE = f"{VIEW_MODULE_NAME}.main.lua"


def install_view_module(destination=None):
    if destination is None:
        if not (appdata := os.environ.get("APPDATA")):
            raise ValueError("AoE2Control needs Windows APPDATA or --modules-dir")
        destination = Path(appdata, "CONTROL", "AoE2Control", "modules")
    destination = Path(destination) / VIEW_MODULE_NAME
    destination.mkdir(parents=True, exist_ok=True)
    module = destination / VIEW_MODULE
    module.write_bytes(files(__package__).joinpath("assets", VIEW_MODULE).read_bytes())
    return module


class Camera:
    def __init__(self, io=exchange):
        self._io = io

    def _request(self, payload, timeout):
        nonce = uuid4().hex
        message = self._io("AoE2PilotViewV1.P1", dict(payload=dict(payload, nonce=nonce)), timeout=timeout)
        result = message.get("payload")
        if (message.get("type") != "module_message" or not isinstance(result, dict)
                or result.get("nonce") != nonce or result.get("version") != 1):
            raise PipeError("AoE2 Pilot view", "invalid camera response", may_have_sent=True)
        return result

    def read(self, *, timeout=2):
        result = self._request({"operation": "read"}, timeout)
        position = tuple(result.get(key) for key in ("x", "y", "zoom"))
        if (result.get("ok") is not True or any(type(value) not in (int, float) or not isfinite(value)
                                               for value in position) or position[2] <= 0):
            raise PipeError("AoE2 Pilot view", "camera is not available")
        return position

    def move(self, point, *, timeout=2):
        response = self._request(dict(operation="move", x=point[0], y=point[1]), timeout)
        if type(response.get("ok")) is not bool:
            raise PipeError("AoE2 Pilot view", "invalid camera receipt", may_have_sent=True)
        return response["ok"]
