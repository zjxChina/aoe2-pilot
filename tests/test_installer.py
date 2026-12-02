import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from aoe2_pilot.adapters.aoe2.xs.bridge.installer import (
    ARENA_SCENE as SCENE, EARLY_ECONOMY_MOD, EARLY_ECONOMY_SCRIPT, MOD, install, install_early_economy,
)
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import SCRIPT


class InstallerTests(unittest.TestCase):
    def test_install_keeps_original_map_bytes_in_the_named_local_mod(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile"
            profile.mkdir()
            stock = root / "Arena.rms"
            original = b"\xef\xbb\xbf/* Arena by Forgotten Empires */\r\n#include_drs includes/scaling.inc\r\n"
            stock.write_bytes(original)
            install(profile, stock)
            mod = root / "mods" / "local" / MOD / "resources" / "_common"
            generated = (mod / "random-map-scripts" / f"{SCENE}.rms").read_bytes()
            self.assertEqual(generated, original[:3] + f"#includeXS {SCRIPT}\r\n".encode() + original[3:])
            self.assertEqual(stock.read_bytes(), original)
            self.assertTrue((mod / "xs" / SCRIPT).is_file())
            script = (mod / "xs" / SCRIPT).read_text(encoding="utf-8")
            self.assertIn("void openingPoll()", script)
            self.assertIn('xsEnableRule("gvaOpeningPoll")', script)

    def test_arabia_uses_its_own_map_entry_and_the_shared_opening_listener(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile"
            profile.mkdir()
            stock = root / "Arabia.rms"
            original = b"/* Arabia by Forgotten Empires */\r\n#include_drs includes/scaling.inc\r\n"
            stock.write_bytes(original)
            install(profile, stock)
            mod = root / "mods" / "local" / MOD / "resources" / "_common"
            maps = mod / "random-map-scripts"
            self.assertEqual((maps / "GVA_XS_Arabia.rms").read_bytes(),
                             f"#includeXS {SCRIPT}\r\n".encode() + original)
            self.assertFalse((maps / f"{SCENE}.rms").exists())
            self.assertEqual(stock.read_bytes(), original)

    def test_early_economy_installs_an_ai_overlay_and_the_shared_listener(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "account" / "profile"
            profile.mkdir(parents=True)
            game = root / "game with spaces"
            stock = game / "resources" / "_common" / "ai" / "Promisory" / "const.per"
            stock.parent.mkdir(parents=True)
            stock.write_text("; stock constants", encoding="utf-8")

            install_early_economy(profile, game)

            mod = profile.parent / "mods" / "local" / EARLY_ECONOMY_MOD
            resources = mod / "resources" / "_common"
            override = (resources / "ai" / "Promisory" / "const.per").read_text(encoding="utf-8")
            self.assertIn(f'(load "{stock.resolve().with_suffix("")}")', override)
            self.assertIn(f'(include "{EARLY_ECONOMY_SCRIPT}")', override)
            self.assertIn('(xs-script-call "openingEarlyEconomyTick")', override)
            script = (resources / "xs" / EARLY_ECONOMY_SCRIPT).read_text(encoding="utf-8")
            self.assertIn("void openingPoll()", script)
            self.assertIn("openingWritePlayer = 2", script)
            self.assertNotIn("void main()", script)
            self.assertEqual(json.loads((mod / "info.json").read_text(encoding="utf-8"))["Title"],
                             EARLY_ECONOMY_MOD)
            self.assertEqual(stock.read_text(encoding="utf-8"), "; stock constants")
