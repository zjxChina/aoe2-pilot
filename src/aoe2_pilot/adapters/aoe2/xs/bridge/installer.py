"""Install the packaged XS scripts into local AoE2 DE map copies."""

import hashlib
import json
from pathlib import Path
import shutil

from .xs_bridge import SCRIPT


ASSETS = Path(__file__).with_name("assets")
ARENA_SCENE = "GVA_XS_Arena"
OPENING_SCENES = {"arena": ARENA_SCENE, "arabia": "GVA_XS_Arabia"}
MOD = "GVA XS Arena Fixture"


def install(profile, stock_map):
    script_path = ASSETS / SCRIPT
    if not script_path.is_file():
        raise FileNotFoundError(script_path)
    source_bytes = stock_map.read_bytes()
    map_key = stock_map.stem.casefold()
    scene = OPENING_SCENES.get(map_key)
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
    shutil.copyfile(script_path, xs / SCRIPT)
    print(json.dumps({"mod": str(root.parent.parent), "map": str(destination), "script": str(xs / SCRIPT),
                      "stock_sha256": hashlib.sha256(source_bytes).hexdigest()}))
