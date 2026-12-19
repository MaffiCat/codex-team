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

    def install(self):
        setup_team.install(team,self.home,self.opts)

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
