"""Install the packaged XS scripts as local AoE2 DE mods."""

import hashlib
import json
from pathlib import Path

from .xs_bridge import EARLY_ECONOMY_SCENE, SCRIPT


ASSETS = Path(__file__).with_name("assets")
ARENA_SCENE = "GVA_XS_Arena"
RMS_SCENES = {"arena": ARENA_SCENE, "arabia": "GVA_XS_Arabia"}
OPENING_SCENES = {**RMS_SCENES, "early-economy": EARLY_ECONOMY_SCENE}
MOD = "GVA XS Arena Fixture"
EARLY_ECONOMY_MOD = "AoE2 Pilot Early Economy"
EARLY_ECONOMY_SCRIPT = "gva_xs_early_economy.xs"


def write_listener(destination, entry):
    core = (ASSETS / SCRIPT).read_bytes()
    wrapper = (ASSETS / entry).read_bytes()
    destination.write_bytes(core.rstrip() + b"\n\n" + wrapper)


def install(profile, stock_map):
    source_bytes = stock_map.read_bytes()
    map_key = stock_map.stem.casefold()
    scene = RMS_SCENES.get(map_key)
    header = f"{map_key.title()} by Forgotten Empires".encode("ascii", errors="replace")
    if scene is None or stock_map.suffix.casefold() != ".rms" or header not in source_bytes[:512]:
        raise ValueError("Use Arena.rms or Arabia.rms from the installed game")
    root = profile.parent / "mods" / "local" / MOD / "resources" / "_common"
    maps = root / "random-map-scripts"
    xs = root / "xs"
    maps.mkdir(parents=True, exist_ok=True)
    xs.mkdir(exist_ok=True)
    destination = maps / f"{scene}.rms"
    # Preserve original bytes, including its encoding and native DRS includes.
    bom = b"\xef\xbb\xbf" if source_bytes.startswith(b"\xef\xbb\xbf") else b""
    destination.write_bytes(bom + f"#includeXS {SCRIPT}\r\n".encode("ascii") + source_bytes[len(bom):])
    write_listener(xs / SCRIPT, "gva_xs_opening_rms.xs")
    print(json.dumps({"mod": str(root.parent.parent), "map": str(destination), "script": str(xs / SCRIPT),
                      "stock_sha256": hashlib.sha256(source_bytes).hexdigest()}))


def install_early_economy(profile, game_root):
    stock = game_root.resolve() / "resources" / "_common" / "ai" / "Promisory" / "const.per"
    if not stock.is_file():
        raise FileNotFoundError("Expected resources/_common/ai/Promisory/const.per in the AoE2 DE installation")
    stock_path = str(stock.with_suffix(""))
    if any(character in stock_path for character in ('"', "\n", "\r")):
        raise ValueError("The game path cannot be quoted in an AI script")
    mod = profile.parent / "mods" / "local" / EARLY_ECONOMY_MOD
    resources = mod / "resources" / "_common"
    override = resources / "ai" / "Promisory" / "const.per"
    script = resources / "xs" / EARLY_ECONOMY_SCRIPT
    override.parent.mkdir(parents=True, exist_ok=True)
    script.parent.mkdir(parents=True, exist_ok=True)
    write_listener(script, EARLY_ECONOMY_SCRIPT)
    override.write_text(
        f'(load "{stock_path}")\n'
        f'(include "{EARLY_ECONOMY_SCRIPT}")\n\n'
        '(defrule\n    (game-time > 1)\n=>\n    (xs-script-call "openingEarlyEconomyTick")\n)\n',
        encoding="utf-8",
    )
    (mod / "info.json").write_text(json.dumps({
        "Title": EARLY_ECONOMY_MOD,
        "Author": "AoE2 Pilot",
        "Description": "Local XS listener for the official Early Economy lesson.",
        "CacheStatus": 0,
    }), encoding="utf-8")
    print(json.dumps({"mod": str(mod), "script": str(script), "outbox": f"{EARLY_ECONOMY_SCENE}.xsdat"}))
