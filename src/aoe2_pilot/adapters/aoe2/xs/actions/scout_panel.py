"""Recognize the native Auto Scout command before clicking it."""

import numpy as np
from PIL import Image


COMMAND_COLUMNS = (36, 75, 115, 154, 194)


COMMAND_ROWS_FROM_BOTTOM = (119, 79, 40)
COMMAND_REFERENCE_HEIGHT = 909
COMMAND_ICON_RADIUS = 14


AUTO_SCOUT_BUTTON = "自动侦察"


AUTO_SCOUT_PANEL_HASHES = {"A1": 0x1F4D4E1727570A8E, "A3": 0x2D6331312931B5B4,
                          "A4": 0xBBD16933931AA301, "B5": 0xCC8C8D4D4D0CCCCC}


AUTO_SCOUT_CLIENT_SIZES = {(1609, 906), (1616, 909), (1621, 909), (1628, 909), (1920, 1080)}


COMMAND_PAGE_HASHES = {
    "villager": ("0f413121b3b63676", "1f3130111116461e", "17752fcbe7e1eae5", "aaa2a2a2a2a2a2b2"),
    "economic": ("06dccc8e4e526471", "5e46b839c9bcb0a3", "35194b4396072b25", "18391307060d3a34"),
    "military": ("dc69b6cc96336bb4", "4e5c382c26213138", "0d8e363333321610", "270d4d011f461e2c"),
    "town_center": ("0d0e23070d4d2d25", "49484b4b48494a0a", "5a5a4a5a1ade1c3a",
                    "aaa2a2a2a2a2a2b2", "92dece8e86ebcec8"),
    "cancel_only": ("a929280929292988", "49484b4b48494a0a", "5a5a4a5a1ade1c3a",
                    "aaa2a2a2a2a2a2b2", "6933178e163371e8"),
}


COMMAND_PAGE_BUTTONS = {
    "villager": {"A1": "经济建筑菜单", "A2": "军事建筑菜单"},
    "economic": {"A1": "房屋", "A2": "磨坊", "A3": "采矿营地",
                 "A4": "伐木场", "B1": "农田", "C4": "军事建筑页", "C5": "取消"},
    "military": {"A1": "兵营", "A2": "靶场", "C4": "经济建筑页", "C5": "取消"},
    "town_center": {"A1": "训练村民"},
    "cancel_only": {"C5": "取消当前指令"},
    "scout": {"B5": AUTO_SCOUT_BUTTON},
}


def _command_slots(size):
    scale = size[1] / COMMAND_REFERENCE_HEIGHT
    return {
        f"{row}{column}": (round(x * scale), size[1] - round(offset * scale))
        for row, offset in zip("ABC", COMMAND_ROWS_FROM_BOTTOM)
        for column, x in enumerate(COMMAND_COLUMNS, 1)
    }


def _command_icon_hash(image, point, radius=COMMAND_ICON_RADIUS):
    x, y = point
    crop = image.crop((x - radius, y - radius, x + radius, y + radius))
    pixels = np.asarray(crop.convert("L").resize((9, 8), Image.Resampling.LANCZOS))
    value = 0
    for bit in (pixels[:, :-1] > pixels[:, 1:]).flat:
        value = (value << 1) | int(bit)
    return value


def _scout_icon_distances(image, slots, scout_slots):
    radius = round(COMMAND_ICON_RADIUS * image.height / COMMAND_REFERENCE_HEIGHT)
    return [(_command_icon_hash(image, slots[slot], radius) ^ AUTO_SCOUT_PANEL_HASHES[slot]).bit_count()
            for slot in scout_slots]


def scout_panel_visible(image):
    """Check the selection panel without relying on the Auto Scout toggle's appearance."""
    return image.size in AUTO_SCOUT_CLIENT_SIZES and all(
        bits <= 8 for bits in _scout_icon_distances(image, _command_slots(image.size), ("A1", "A3", "A4"))
    )


def _command_page(image):
    """Recognize known menu layouts, retaining unknown for other panels."""
    slots = _command_slots(image.size)
    hashes = [_command_icon_hash(image, slots[slot]) for slot in ("A1", "A2", "A3", "A4", "C5")]
    distances = sorted(
        (sum((actual ^ int(expected, 16)).bit_count()
             for actual, expected in zip(hashes, references)), name)
        for name, references in COMMAND_PAGE_HASHES.items()
    )
    best, name = distances[0]
    if image.size not in ((1616, 909), (1621, 909)) or best > 24 or distances[1][0] - best < 24:
        name = "unknown"
    if name == "unknown" and image.size in AUTO_SCOUT_CLIENT_SIZES:
        scout_distances = _scout_icon_distances(image, slots, ("A1", "A3", "A4", "B5"))
        if scout_distances[-1] <= 9 and sum(bits <= 8 for bits in scout_distances) >= 3:
            name, best = "scout", sum(scout_distances)
    return {"page": name, "buttons": dict(COMMAND_PAGE_BUTTONS.get(name, {})),
            "distance_bits": best, "method": "command_icon_hash"}


def auto_scout_button_point(image):
    if _command_page(image)["buttons"].get("B5") == AUTO_SCOUT_BUTTON:
        return _command_slots(image.size)["B5"]
    return None
