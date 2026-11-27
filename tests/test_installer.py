from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from aoe2_pilot.adapters.aoe2.xs.bridge.installer import ARENA_SCENE as SCENE, MOD, install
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
