from pathlib import Path
from types import SimpleNamespace
import json
import os
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch
from uuid import uuid4

import team
import setup_team
import recovery


class PortableTeam(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = base / ".codex"
        self.home.mkdir()
        self.enterContext(patch.object(Path, "home", return_value=base))
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.home)}))
        self.enterContext(patch.object(team.autostart, "enabled", return_value=False))
        self.enterContext(patch.object(team.autostart, "_unit_directory", return_value=base/"units"))
        self.enterContext(patch("builtins.print"))
        self.enterContext(patch("os.umask"))
        self.root = base/"Проект с пробелами"
        self.root.mkdir()
        self.unknown = base/"Чат"
        self.unknown.mkdir()
        self.cfg = self.home/"config.toml"
        self.initial = ('model = "my-model"\nmodel_reasoning_effort = "medium"\n'
                        '[projects.' + json.dumps(str(self.root),ensure_ascii=False) + ']\ntrust_level="trusted"\n')
        self.cfg.write_bytes(self.initial.encode())
        self.rules = self.home/"AGENTS.md"
        self.rules.write_bytes(b"# Original\r\n")
        self.opts = SimpleNamespace(no_autostart=True, index_only=False, codex=sys.executable, inherit_model=True)
        self.id = str(uuid4())
        self.fetch = self.enterContext(patch.object(team.registry, "fetch_threads", return_value=[
            dict(id=self.id, cwd=str(self.unknown), updatedAt=321)]))
        self.index = team.data(self.home)/"index.json"
        self.opts.coordinator_low = False
        self.opts.recovery = False

    def install(self):
        setup_team.install(team,self.home,self.opts)

    def cli(self, *args):
        with patch.object(sys, "argv", ["team.py", *args]):
            return team.main()

    def low_install(self, models=None):
        self.opts.coordinator_low = True
        self.opts.inherit_model = False
        if models is None:
            models = {setup_team.ASTRA: ["low", "medium", "high"]}
        with patch.object(setup_team, "catalog", return_value=models):
            self.install()

    def test_coordinator_low_preserves_unrelated_changes(self):
        initial = self.initial.replace("my-model", setup_team.ASTRA).replace("\n", "\r\n")
        initial = initial.replace('"medium"', '"medium" # user choice')
        self.cfg.write_bytes(initial.encode())
        self.low_install()
        self.assertEqual(self.cfg.read_bytes(), initial.replace('"medium"', '"low"').encode())
        added = b'\r\n[features]\r\nuser_option = true\r\n'
        self.cfg.write_bytes(self.cfg.read_bytes() + added)
        self.cli("uninstall")
        self.assertEqual(self.cfg.read_bytes(), initial.encode() + added)

    def test_coordinator_low_does_not_override_other_model_or_unsupported_level(self):
        self.low_install()
        self.assertEqual(self.cfg.read_bytes(), self.initial.encode())
        self.cli("uninstall")
        initial = self.initial.replace("my-model", setup_team.ASTRA).encode()
        self.cfg.write_bytes(initial)
        self.low_install({setup_team.ASTRA: ["high"]})
        self.assertEqual(self.cfg.read_bytes(), initial)

    def test_coordinator_low_missing_config_and_manual_override(self):
        self.cfg.unlink()
        self.low_install()
        self.assertEqual(team.config(self.home), {"model": setup_team.ASTRA, "model_reasoning_effort": "low"})
        self.cli("uninstall")
        self.assertFalse(self.cfg.exists())
        self.cfg.write_bytes(b'# preferences\r\n')
        self.low_install()
        self.cli("uninstall")
        self.assertEqual(self.cfg.read_bytes(), b'# preferences\r\n')
        self.low_install()
        edited = self.cfg.read_bytes().replace(b'"low"', b'"high"')
        self.cfg.write_bytes(edited)
        self.cli("uninstall")
        self.assertEqual(self.cfg.read_bytes(), edited)

    def test_existing_effort_without_model_keeps_quotes(self):
        initial = b"model_reasoning_effort = 'xhigh' # keep this\r\n"
        self.cfg.write_bytes(initial)
        self.low_install()
        self.assertIn(b"'low' # keep this", self.cfg.read_bytes())
        self.cli("uninstall")
        self.assertEqual(self.cfg.read_bytes(), initial)

    def test_catalog_missing_leaves_config_untouched(self):
        self.cfg.unlink()
        self.low_install({})
        self.assertFalse(self.cfg.exists())

    def test_install_failure_restores_config_and_rules(self):
        initial = self.initial.replace("my-model", setup_team.ASTRA).encode()
        self.cfg.write_bytes(initial)
        with patch.object(team, "save", side_effect=OSError("test")):
            with self.assertRaises(OSError):
                self.low_install()
        self.assertEqual(self.cfg.read_bytes(), initial)
        self.assertEqual(self.rules.read_bytes(), b"# Original\r\n")
        self.assertFalse(team.data(self.home).exists())

    def test_recovery_requires_full_install_and_autostart(self):
        self.opts.recovery = True
        with self.assertRaisesRegex(RuntimeError, "автозапуска"):
            self.install()
        self.opts.index_only = True
        with self.assertRaisesRegex(RuntimeError, "index-only"):
            self.install()
        self.assertFalse(team.data(self.home).exists())
        self.opts.recovery = False
        self.install()
        with self.assertRaisesRegex(RuntimeError, "полная установка"):
            self.cli("recovery", "on")
        self.assertFalse((team.data(self.home)/"recovery.json").exists())

    def test_recovery_lifecycle_and_background_cadence(self):
        self.opts.no_autostart = False
        self.opts.recovery = True
        with patch.object(setup_team, "startup") as startup, patch.object(team.autostart, "enabled", return_value=True):
            self.install()
            startup.assert_called_once_with(self.home, True)
            self.assertTrue(recovery.status(self.home)["enabled"])
            self.assertTrue((team.data(self.home)/"recovery.py").is_file())
            self.cli("recovery", "status")
            with patch.object(recovery, "tick") as tick:
                self.cli("background")
                tick.assert_called_once_with(self.home, sys.executable)
                self.fetch.assert_called_once()
                os.utime(self.index, (1, 1))
                self.cli("background")
                self.assertEqual(self.fetch.call_count, 2)
                self.cli("autostart", "off")
                self.assertFalse(recovery.status(self.home)["enabled"])
                self.cli("background")
                self.assertEqual(tick.call_count, 2)
            self.cli("uninstall")
            archive, = self.home.glob("codex-team-backup-*")
            self.assertFalse((archive/"recovery.json").exists())
            self.assertFalse((archive/"recovery.lock").exists())

    def test_failed_autostart_does_not_arm_recovery(self):
        self.opts.no_autostart = False
        self.opts.recovery = True
        with patch.object(setup_team, "startup", side_effect=RuntimeError("test")):
            with self.assertRaisesRegex(RuntimeError, "автозапуск"):
                self.install()
        self.assertFalse(recovery.status(self.home)["enabled"])
        with self.assertRaisesRegex(RuntimeError, "автозапуск"):
            self.cli("recovery", "on")

    def test_uncertain_cleanup_preserves_state(self):
        self.install()
        with patch.object(recovery, "disable", return_value=False):
            self.assertEqual(self.cli("recovery", "off"), 1)
            with self.assertRaisesRegex(RuntimeError, "Отзыв"):
                self.cli("uninstall")
        self.assertTrue((team.data(self.home)/"recovery.json").is_file())
        with patch.object(recovery, "cancel", return_value=False) as cancel:
            self.assertEqual(self.cli("recovery", "cancel", self.id), 1)
            cancel.assert_called_once_with(self.home, sys.executable, self.id)

    @unittest.skipUnless(sys.platform == "linux", "Linux user services")
    def test_conflict_prevents_enable_and_tick(self):
        self.install()
        path = team.autostart._unit_directory()/"codex-recovery.timer"
        path.parent.mkdir()
        path.touch()
        with self.assertRaisesRegex(RuntimeError, "один монитор"):
            self.cli("recovery", "on")
        recovery.enable(self.home)
        os.utime(self.index, (1, 1))
        with patch.object(recovery, "tick") as tick:
            with self.assertRaisesRegex(RuntimeError, "один монитор"):
                self.cli("background")
            tick.assert_not_called()
        self.assertEqual(self.fetch.call_count, 2)

    def test_windows_watch_calls_background_until_registration_removed(self):
        self.install()
        with (patch.object(team, "lock") as lock,
              patch.object(team.os, "name", "nt"),
              patch.object(team.autostart, "enabled", side_effect=[True, True, True, True, True, False]),
              patch.object(team, "background") as background,
              patch.object(team.time, "sleep") as sleep):
            team.watch(self.home)
        lock.assert_called_once_with(team.data(self.home)/"watch.lock")
        self.assertEqual(background.call_count, 2)
        self.assertEqual(sleep.call_count, 4)
        sleep.assert_called_with(5)

    def test_previous_installation_is_not_overwritten(self):
        self.install()
        root = team.data(self.home)
        old = team.settings(self.home)
        old["version"] = 1
        team.save(root/"installation.json", old)
        for name in ("recovery.py", "recovery.json", "recovery.lock"):
            (root/name).unlink()
        self.install()
        self.assertEqual(team.settings(self.home), old)
        self.cli("uninstall")
        self.install()
        self.assertEqual(team.settings(self.home)["version"], 2)
        self.assertFalse(recovery.status(self.home)["enabled"])

    def test_roundtrip(self):
        self.install()
        self.assertEqual(self.cfg.read_bytes(), self.initial.encode())
        self.assertTrue(self.rules.read_bytes().startswith(b"# Original\r\n"))
        self.assertEqual(len(list((self.home/"agents").glob("*.toml"))),8)
        self.assertTrue((self.root/".codex-local/memory/decisions.md").is_file())
        self.assertFalse((self.unknown/".codex-local").exists())
        self.assertEqual(len(team.load_index(self.home)["projects"]),2)
        text = self.rules.read_bytes()
        self.install()
        self.assertEqual(self.rules.read_bytes(),text)
        self.rules.write_bytes(text+b"Extra")
        setup_team.uninstall(team,self.home)
        self.assertEqual(self.rules.read_bytes(),b"# Original\r\nExtra")
        self.assertFalse(self.index.exists())
        self.assertEqual(list((self.home/"agents").glob("*.toml")),[])
        self.assertTrue((self.root/".codex-local/memory/decisions.md").is_file())

    def test_index_only_and_resume(self):
        self.opts.index_only=True
        self.install()
        self.assertFalse((self.home/"agents").exists())
        self.assertFalse((self.root/".codex-local").exists())
        self.assertEqual(self.rules.read_bytes(),b"# Original\r\n")
        with patch("subprocess.call") as cli:
            team.resume(self.home, team.load_index(self.home), self.id[:10])
            self.assertEqual(cli.call_args.args[0][1:], ["resume", self.id])
            self.assertEqual(cli.call_args.kwargs["cwd"],self.unknown)
        new = dict(id=str(uuid4()),cwd=str(self.root),updatedAt=500)
        self.fetch.return_value = [new]
        self.assertEqual(team.sync(self.home)["threads"], [new])
        self.assertEqual(team.load_index(self.home)["threads"], [new])

    def test_failure_retains_cache(self):
        self.install()
        cached = self.index.read_bytes()
        self.fetch.side_effect = RuntimeError("offline")
        with self.assertRaises(RuntimeError):
            team.sync(self.home)
        self.assertEqual(cached,self.index.read_bytes())

    def test_override_and_modified_role(self):
        override = self.home/"AGENTS.override.md"
        override.write_bytes(b"Override")
        self.install()
        self.assertIn(b"codex-team:public-v1", override.read_bytes())
        role = self.home/"agents/sol_high.toml"
        role.write_bytes(b"# changes")
        setup_team.uninstall(team,self.home)
        self.assertEqual(role.read_bytes(),b"# changes")
        self.assertEqual(override.read_bytes(),b"Override")
        self.assertEqual(self.rules.read_bytes(),b"# Original\r\n")

    def test_role_conflict(self):
        folder = self.home/"agents"
        folder.mkdir()
        (folder/"custom.toml").write_bytes(b'name = "sol_medium"')
        with self.assertRaises(RuntimeError):
            self.install()
        self.assertFalse(team.data(self.home).exists())
        self.assertEqual(self.rules.read_bytes(),b"# Original\r\n")

    def test_model_fallback(self):
        self.assertNotIn("model",tomllib.loads(setup_team.profile("sol_high",{}).decode()))
        catalog = {"gpt-6.1-terra":["low","high","xhigh"]}
        profile = tomllib.loads(setup_team.profile("terra_ultra",catalog).decode())
        self.assertEqual(profile["model_reasoning_effort"], "xhigh")

    def test_untouched_memory(self):
        self.install()
        note = self.root/".codex-local/memory/decisions.md"
        note.write_bytes(b"Note")
        self.cfg.write_bytes((self.initial+'\n[projects.'+json.dumps(str(self.unknown),ensure_ascii=False)
                              +']\ntrust_level="trusted"\n').encode())
        team.sync(self.home)
        self.assertTrue((self.unknown/".codex-local/memory/decisions.md").is_file())
        self.assertEqual(note.read_bytes(),b"Note")
        self.assertNotIn(b"Note",self.index.read_bytes())
