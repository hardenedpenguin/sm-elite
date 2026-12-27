import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from smelite import config
from smelite.auth import AuthStore
from smelite.config import load_settings


class AuthTests(unittest.TestCase):
    def test_roles_sessions_and_node_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AuthStore(Path(tmp) / "auth.db")
            self.assertEqual(store.user_count(), 0)
            store.create_user("Ada", "long-secret", "admin")
            store.create_user("ops", "long-secret", "operator", ["1998"])
            self.assertIsNone(store.verify("Ada", "nope"))
            admin = store.verify("Ada", "long-secret")
            self.assertTrue(admin.can_command("1999"))
            operator = store.verify("ops", "long-secret")
            self.assertTrue(operator.can_command("1998"))
            self.assertFalse(operator.can_command("1999"))
            token = store.create_session(operator)
            self.assertEqual(store.user_for_token(token).name, "ops")
            store.drop_session(token)
            self.assertIsNone(store.user_for_token(token))
            with self.assertRaises(ValueError):
                store.create_user("x", "short", "viewer")
            store.close()


class ConfigTests(unittest.TestCase):
    def test_example_config_loads(self):
        root = Path(__file__).resolve().parents[1]
        settings = load_settings(root / "config" / "smelite.ini")
        self.assertTrue(settings.demo)
        self.assertEqual(settings.port, 8420)
        self.assertTrue(any(item.command.startswith("rpt stats") for item in settings.commands))
        self.assertTrue(any(item.command == "rpt cmd @ cop 12" for item in settings.commands))
        self.assertEqual(settings.public, "read")
        self.assertTrue((settings.favorites_dir / "favorites.ini").is_file())

    def test_asl3_tts_conf_sets_voices_and_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conf = root / "asl3-tts.conf"
            ini = root / "smelite.ini"
            ini.write_text("[server]\ndemo = yes\ndata_dir = data\n")
            with mock.patch.object(config, "ASL3TTS_CONF", root / "missing.conf"):
                settings = load_settings(ini)
            self.assertEqual(settings.voices_dir, Path("/var/lib/piper-tts"))
            self.assertEqual(settings.tts_default_voice, "male")
            self.assertEqual(settings.tts_presets, {"male": "en_US-norman-medium", "female": "en_US-kristin-medium"})
            self.assertEqual(settings.tts_engine, "auto")

            conf.write_text("[voice]\nvoice_dir = /srv/voices ; local\ndefault = female\n")
            with mock.patch.object(config, "ASL3TTS_CONF", conf):
                settings = load_settings(ini)
            self.assertEqual(settings.voices_dir, Path("/srv/voices"))
            self.assertEqual(settings.tts_default_voice, "female")
            self.assertNotIn("custom", settings.tts_presets)

            conf.write_text("[voice]\ndefault = custom\n")
            with mock.patch.object(config, "ASL3TTS_CONF", conf):
                self.assertEqual(load_settings(ini).tts_default_voice, "male")

            conf.write_text("[voice]\ndefault = en_US-ryan-low.onnx\n")
            with mock.patch.object(config, "ASL3TTS_CONF", conf):
                self.assertEqual(load_settings(ini).tts_default_voice, "en_US-ryan-low")

            conf.write_text("[voice]\ndefault = custom\ncustom_voice = /srv/voices/en_GB-alan-low.onnx\n")
            ini.write_text("[server]\ndemo = yes\ndata_dir = data\n[sounds]\nvoices = /opt/v\nengine = Piper\n")
            with mock.patch.object(config, "ASL3TTS_CONF", conf):
                settings = load_settings(ini)
            self.assertEqual(settings.voices_dir, Path("/opt/v"))
            self.assertEqual(settings.tts_default_voice, "custom")
            self.assertEqual(settings.tts_presets["custom"], "en_GB-alan-low")
            self.assertEqual(settings.tts_engine, "piper")

            ini.write_text("[server]\ndemo = yes\ndata_dir = data\n[sounds]\nengine = espeak\n")
            with mock.patch.object(config, "ASL3TTS_CONF", conf), self.assertLogs("smelite", "WARNING"):
                self.assertEqual(load_settings(ini).tts_engine, "auto")

    def test_old_commands_file_still_gets_the_usual_controls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "commands.ini").write_text("[syscmds]\nrpt cmd @ status 12 = Say time\n")
            (root / "nodes.ini").write_text(
                "[1998]\nhost = 127.0.0.1\nlistenlive = https://example.com/live\n"
            )
            ini = root / "smelite.ini"
            ini.write_text("[server]\ndemo = yes\ndata_dir = data\n[nodes]\nfile = nodes.ini\n[commands]\nfile = commands.ini\n")
            settings = load_settings(ini)
            labels = {item.command: item.label for item in settings.commands}
            self.assertEqual(labels["rpt cmd @ status 12"], "Say time")
            self.assertEqual(labels["rpt cmd @ cop 11"], "Enable linking")
            self.assertEqual(settings.nodes[0].listenlive, "https://example.com/live")


if __name__ == "__main__":
    unittest.main()
