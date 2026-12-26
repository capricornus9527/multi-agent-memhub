"""在项目内独立根验证桌宠落盘协议、角色包发现和素材边界。"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import threading
import unittest
from unittest.mock import patch

from addons.pet import packs, protocol
from addons.pet.collectors import collect_snapshot
from addons.pet.hooks import render_hooks
from memhub.models import HubError
from tests.common import ENTRY, FLAGS, PYTHON, environment, isolated


class PetProtocolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.events = self.root / "data" / "pet" / "events"

    def test_disabled_reads_leave_even_missing_root_absent(self):
        root = self.root / "尚不存在的根"
        self.assertFalse(protocol.is_enabled(root))
        self.assertEqual(protocol.read_config_readonly(root), {
            "enabled": False, "sound_enabled": False, "poll_interval_sec": 2.0,
            "collapsed": False, "positions": {}, "hidden_platforms": [], "custom_process_rules": {},
            "desktop_scale": 1.0, "desktop_positions": {},
            "desktop_mini_helper": True, "desktop_physics": True, "desktop_stroll": True,
            "summon_mode": "on_demand", "idle_hide_sec": 300, "model_mappings": {}, "providers_file": "",
            "pack_bindings": {}, "stage_cast": [], "llm": {"enabled": False, "base_url": "", "model": "",
                                      "cooldown_sec": 900, "use_memhub_context": False},
            "permissions": dict(sample=False, sessions=False, session_sources=[], network=False,
                                background=False, model=False, context=False),
        })
        self.assertEqual(protocol.read_state_readonly(root), {})
        self.assertFalse(protocol.record_mcp_activity(root, "codex", "memory_meta", "start"))
        self.assertFalse(protocol.append_event(root, platform="codex", state="working"))
        self.assertEqual(list(self.root.iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "Windows 文件共享")
    def test_snapshot_read_retries_transient_windows_sharing_conflict(self):
        snapshot = {"platforms": [], "characters": [{"id": "gemini", "visible": True}]}
        with patch.object(Path, "read_text", side_effect=[PermissionError(), json.dumps(snapshot)]):
            self.assertEqual(protocol.read_state_readonly(self.root), snapshot)
        with patch.object(Path, "read_text", side_effect=PermissionError()), patch.object(protocol.time, "sleep"):
            with self.assertRaises(PermissionError):
                protocol.read_state_readonly(self.root)

    def test_desktop_switches_round_trip_and_reject_non_booleans(self):
        protocol.set_enabled(self.root, True)
        path = protocol.pet_dir(self.root) / "config.json"
        for key in ("desktop_mini_helper", "desktop_physics", "desktop_stroll"):
            for value in (False, True):
                with self.subTest(key=key, value=value):
                    protocol.update_config(self.root, {key: value})
                    self.assertIs(json.loads(path.read_bytes())[key], value)
                    self.assertIs(protocol.read_config_readonly(self.root)[key], value)
            for invalid in (1, 0, "false", None):
                with self.subTest(key=key, invalid=invalid):
                    raw = json.dumps({key: invalid}).encode()
                    path.write_bytes(raw)
                    before = path.stat().st_mtime_ns
                    self.assertIs(protocol.read_config_readonly(self.root)[key], True)
                    with self.assertRaises(HubError):
                        protocol.update_config(self.root, {key: invalid})
                    self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (raw, before))

    def test_legacy_config_defaults_to_stroll_without_rewriting(self):
        directory = protocol.pet_dir(self.root)
        directory.mkdir(parents=True)
        path = directory / "config.json"
        raw = b'{"desktop_physics":false}\n'
        path.write_bytes(raw)
        before = path.stat().st_mtime_ns
        config = protocol.read_config_readonly(self.root)
        self.assertEqual(config["pack_bindings"], {})
        self.assertIs(config["desktop_stroll"], True)
        self.assertIs(config["desktop_physics"], False)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (raw, before))
        self.assertEqual(list(directory.iterdir()), [path])

    def test_pack_bindings_patch_and_validate_the_combined_limit(self):
        def update(bindings):
            return protocol.update_config(self.root, {"pack_bindings": bindings})["pack_bindings"]

        path = protocol.pet_dir(self.root) / "config.json"
        for bad in (None, [], {1: "codex"}, {"bad/id": "codex"}, {"": ""}, {"codex": 2},
                    {"dsh": None}, {"dsh": "a/b"}, {"dsh": "con"}, {"dsh": "A" * 49},
                    {f"p{i}": "codex" for i in range(65)}):
            with self.subTest(bad=bad), self.assertRaises(HubError):
                update(bad)
        self.assertFalse(path.parent.exists())
        full = {f"p{i}": "codex" for i in range(64)}
        self.assertEqual(update(full), full)
        before = path.read_bytes()
        with self.assertRaises(HubError):
            update({"another": "claude"})
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(protocol.read_config_readonly(self.root)["pack_bindings"], full)
        del full["p1"]
        full["another"] = "claude"
        self.assertEqual(update({"another": "claude", "p1": ""}), full)
        self.assertEqual(json.loads(path.read_bytes())["pack_bindings"], full)
        self.assertEqual(update({"missing": ""}), full)

    def test_invalid_stored_bindings_are_ignored_without_writing(self):
        path = protocol.pet_dir(self.root) / "config.json"
        path.parent.mkdir(parents=True)
        raw = b'{"pack_bindings":{"codex":123},"collapsed":true}'
        path.write_bytes(raw)
        before = path.stat().st_mtime_ns
        config = protocol.read_config_readonly(self.root)
        self.assertEqual(config["pack_bindings"], {})
        self.assertTrue(config["collapsed"])
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (raw, before))

    def test_bom_config_survives_enable_and_update(self):
        path = protocol.pet_dir(self.root) / "config.json"
        path.parent.mkdir(parents=True)
        prefs = dict(idle_hide_sec=42, model_mappings={"local-*": "deepseek"})
        path.write_text(json.dumps(prefs), encoding="utf-8-sig")
        protocol.set_enabled(self.root, True)
        protocol.update_config(self.root, {"collapsed": True})
        saved = json.loads(path.read_bytes())
        self.assertEqual({key: saved[key] for key in prefs}, prefs)

    def test_damaged_config_not_overwritten(self):
        path = protocol.pet_dir(self.root) / "config.json"
        path.parent.mkdir(parents=True)
        for raw in (b'{', b'[]', b'\xff'):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                with self.assertRaises(HubError):
                    protocol.set_enabled(self.root, True)
                self.assertFalse(protocol.is_enabled(self.root))
                with self.assertRaises(HubError):
                    protocol.update_config(self.root, {"collapsed": True})
                self.assertEqual(path.read_bytes(), raw)

    def test_invalid_field_survives_unrelated_updates_until_explicit_repair(self):
        path = protocol.pet_dir(self.root) / "config.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(b'{"model_mappings":false}')
        self.assertEqual(protocol.set_enabled(self.root, True)["model_mappings"], {})
        self.assertIs(json.loads(path.read_bytes())["model_mappings"], False)
        result = protocol.update_config(self.root, {"collapsed": True})
        self.assertTrue(result["collapsed"])
        self.assertIs(json.loads(path.read_bytes())["model_mappings"], False)
        protocol.update_config(self.root, {"model_mappings": {"local-*": "gpt"}})
        self.assertEqual(json.loads(path.read_bytes())["model_mappings"], {"local-*": "gpt"})

    def test_disable_still_stops_collection_with_broken_config(self):
        protocol.set_enabled(self.root, True)
        path = protocol.pet_dir(self.root) / "config.json"
        path.write_bytes(b'{')
        self.assertFalse(protocol.set_enabled(self.root, False)["enabled"])
        self.assertFalse(protocol.is_enabled(self.root))
        self.assertEqual(path.read_bytes(), b'{')

    def test_toggle_and_explicit_debug_event(self):
        marker = self.events.parent / "enabled"
        self.assertTrue(protocol.set_enabled(self.root, True)["enabled"])
        self.assertTrue(marker.is_file())
        self.assertTrue(protocol.is_enabled(self.root))
        self.assertFalse(protocol.record_mcp_activity(self.root, "codex", "memory_record", "start"))
        protocol.update_config(self.root, {"permissions": {"sample": True}})
        self.assertTrue(protocol.record_mcp_activity(self.root, "codex", "memory_record", "start"))
        self.assertFalse(protocol.set_enabled(self.root, False)["enabled"])
        self.assertFalse(marker.exists())
        self.assertFalse(protocol.read_config_readonly(self.root)["enabled"])
        first, = self.events.iterdir()
        self.assertFalse(protocol.record_mcp_activity(self.root, "codex", "memory_record", "end"))
        self.assertEqual(list(self.events.iterdir()), [first])
        self.assertTrue(protocol.append_event(self.root, platform="codex", state="done", force=True))
        self.assertFalse(protocol.is_enabled(self.root))
        self.assertEqual(len(list(self.events.glob("*.json"))), 2)

    def run_pet(self, *args, payload=b""):
        return subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.root, "pet", *args],
                              cwd=self.root, env=environment(self.root), input=payload,
                              capture_output=True, timeout=10)

    def test_emit_hook_stdout_tool_allowlist_and_private_payloads(self):
        emit = ("emit", "--platform", "antigravity", "--state", "working")
        hook = (*emit, "--stdin-hook")
        private = "private-transcript-path-77"
        fields = {"lastUserInput": private, "transcriptPath": private,
                  "tool_input": {"toolName": private}, "arguments": {"matcher": private}}
        # 禁用时即使宿主还没有写入或关闭管道，Hook 也应立即退出。
        with subprocess.Popen([PYTHON, *FLAGS, ENTRY, "--root", self.root, "pet", *hook, "--quiet"],
                              cwd=self.root, env=environment(self.root), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                self.assertEqual(proc.wait(timeout=5), 0)
            finally:
                proc.kill()
            self.assertEqual((proc.stdout.read().splitlines(), proc.stderr.read()), ([b"{}"], b""))
        self.assertEqual(list(self.root.iterdir()), [])
        protocol.set_enabled(self.root, True)
        self.run_pet(*hook, payload=b'{}')
        self.assertFalse(list(self.events.iterdir()))
        protocol.update_config(self.root, {"permissions": {"sample": True}})
        cases = [
            ({"toolName": "view_file"}, "view_file", []),
            ({"tool_name": "Write"}, "Write", ["--quiet"]),
            ({"stepType": "CORTEX_STEP_TYPE_RUN_COMMAND"}, "run_command", []),
            ({"matcher": "grep_search"}, "grep_search", []),
            ({"toolCall": {"name": "read_file", "args": fields}}, "read_file", []),
            ({"toolName": "view_file"}, "patch", ["--tool", " patch "]),
            ({"toolName": "C:/private/" + private}, None, []),
            ({"tool_name": private + " secret"}, None, []),
            ({"toolName": "x" * 80}, "x" * 64, []),
            ({}, None, []),
        ]
        for extra, expected, flags in cases:
            with self.subTest(tool=expected, flags=flags):
                before = set(self.events.iterdir())
                result = self.run_pet(*hook, *flags, payload=json.dumps({**fields, **extra}).encode())
                self.assertEqual((result.returncode, result.stdout.splitlines(), result.stderr),
                                 (0, [b"{}"], b""))
                path, = set(self.events.iterdir()) - before
                event = json.loads(path.read_bytes())
                self.assertEqual(event["state"], "working")
                self.assertEqual(event.get("tool_name"), expected)
        at_limit = b'{"toolName":"Read"}'.ljust(64 * 1024)
        before = set(self.events.iterdir())
        result = self.run_pet(*hook, payload=at_limit)
        self.assertEqual((result.returncode, result.stdout.splitlines(), result.stderr), (0, [b"{}"], b""))
        path, = set(self.events.iterdir()) - before
        self.assertEqual(json.loads(path.read_bytes())["tool_name"], "Read")
        for payload in (b"", b"{", b"[]", b"\xff", at_limit + b"{}", b'{"toolName":"Write","n":NaN}',
                        json.dumps({"toolName": "Write", "body": private * 6000}).encode()):
            before = set(self.events.iterdir())
            result = self.run_pet(*hook, "--quiet", payload=payload)
            self.assertEqual((result.returncode, result.stdout.splitlines(), result.stderr),
                             (0, [b"{}"], b""))
            path, = set(self.events.iterdir()) - before
            self.assertNotIn("tool_name", json.loads(path.read_bytes()))
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(private.encode(), path.read_bytes(), path)
        before = set(self.events.iterdir())
        result = self.run_pet(*emit, "--tool", "edit_file", "--json")
        self.assertEqual((result.returncode, json.loads(result.stdout)), (0, {"written": True}))
        path, = set(self.events.iterdir()) - before
        self.assertEqual(json.loads(path.read_bytes())["tool_name"], "edit_file")

    def test_generated_antigravity_hooks_run_in_shell_and_cli_targets_dsh(self):
        result = self.run_pet("hooks", "antigravity")
        self.assertEqual(result.returncode, 0, result.stderr)
        snippet = json.loads(result.stdout)
        self.assertEqual(snippet.keys(), {"memhub-pet"})
        hooks = snippet["memhub-pet"]
        self.assertEqual(hooks.keys(), {"PreInvocation", "PostToolUse", "Stop"})
        group, = hooks["PostToolUse"]
        self.assertEqual(group["matcher"], "*")
        result = self.run_pet("hooks", "cli", "--platform", "dsh")
        self.assertEqual(result.returncode, 0, result.stderr)
        examples = result.stdout.decode("utf-8").splitlines()
        self.assertEqual(len(examples), 3)
        self.assertTrue(all("dsh" in line.split("--platform")[-1] for line in examples))
        self.assertIn("--tool", examples[1])
        self.assertIn("done", examples[2])
        self.assertEqual(list(self.root.iterdir()), [])
        protocol.set_enabled(self.root, True)
        protocol.update_config(self.root, {"permissions": {"sample": True}})
        for handlers, state, payload in ((hooks["PreInvocation"], "working", b"{}"),
                                         (group["hooks"], "working", b'{"toolName":"run_command"}'),
                                         (hooks["Stop"], "done", b"{}")):
            handler, = handlers
            self.assertEqual(set(handler), {"type", "command", "timeout"})
            self.assertEqual((handler["type"], handler["timeout"]), ("command", 5))
            for token in (str(PYTHON), str(ENTRY), str(self.root), "--stdin-hook", "--quiet"):
                self.assertIn(token, handler["command"])
            before = set(self.events.iterdir())
            result = subprocess.run(handler["command"], shell=True, cwd=self.root,
                                    env=environment(self.root), input=payload,
                                    capture_output=True, timeout=5)
            self.assertEqual((result.returncode, result.stdout.splitlines(), result.stderr),
                             (0, [b"{}"], b""))
            path, = set(self.events.iterdir()) - before
            event = json.loads(path.read_bytes())
            self.assertEqual((event["platform"], event["state"]), ("antigravity", state))
            self.assertEqual(event.get("tool_name"), "run_command" if payload != b"{}" else None)

    @unittest.skipUnless(os.name == "nt", "Windows 命令行字面量")
    def test_antigravity_cmd_variables_in_root_stay_literal(self):
        root = self.root / "%TEMP% !test! & 文件"
        protocol.set_enabled(root, True)
        protocol.update_config(root, {"permissions": {"sample": True}})
        hooks = render_hooks(root)["antigravity"]["memhub-pet"]
        handler, = hooks["PostToolUse"][0]["hooks"]
        result = subprocess.run(handler["command"], shell=True, cwd=self.root, env=environment(self.root),
                                input=b'{"toolName":"view_file"}', capture_output=True, timeout=5)
        self.assertEqual((result.returncode, result.stdout.splitlines(), result.stderr), (0, [b"{}"], b""))
        path, = (protocol.pet_dir(root) / "events").iterdir()
        self.assertEqual(json.loads(path.read_bytes())["tool_name"], "view_file")

    def test_config_allowlist_and_legacy_poll_interval_are_readonly(self):
        directory = protocol.pet_dir(self.root)
        directory.mkdir(parents=True)
        path = directory / "config.json"
        for interval in (0.4, 301, True, "2", 10**350):
            with self.subTest(interval=interval):
                raw = json.dumps(dict(enabled=True, private_note="private", sound_enabled=True,
                                      poll_interval_sec=interval, positions={"codex": {"note": "private"}}))
                path.write_text(raw, "utf-8")
                self.assertEqual(protocol.read_config_readonly(self.root),
                                 dict(protocol.default_config(), sound_enabled=True))
                with self.assertRaises(HubError):
                    protocol.update_config(self.root, {"poll_interval_sec": interval})
                self.assertEqual(path.read_text("utf-8"), raw)
        self.assertEqual(list(directory.iterdir()), [path])

    def test_stage_mode_legacy_and_invalid_configs_are_readonly(self):
        directory = protocol.pet_dir(self.root)
        directory.mkdir(parents=True)
        path = directory / "config.json"
        for stored in ({}, {"stage_mode": "roam"}, {"stage_mode": "bench"},
                       {"stage_mode": "Bench"}, {"stage_mode": None}, {"stage_mode": False},
                       {"stage_mode": ["roam"]}, {"stage_mode": {"name": "bench"}}):
            with self.subTest(stored=stored):
                raw = json.dumps(dict(stored, collapsed=True)).encode()
                path.write_bytes(raw)
                before = path.stat().st_mtime_ns
                config = protocol.read_config_readonly(self.root)
                self.assertNotIn("stage_mode", config)
                self.assertTrue(config["collapsed"])
                if "stage_mode" in stored:
                    with self.assertRaises(HubError):
                        protocol.update_config(self.root, stored)
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (raw, before))
        self.assertEqual(list(directory.iterdir()), [path])
        updated = protocol.update_config(self.root, {"sound_enabled": True})
        self.assertTrue(updated["collapsed"])
        self.assertNotIn("stage_mode", json.loads(path.read_bytes()))

    def test_concurrent_events_publish_complete_distinct_files(self):
        protocol.set_enabled(self.root, True)
        real_replace = os.replace
        published = []
        start = threading.Barrier(4)

        def observe_publish(temp, destination):
            self.assertEqual(temp.parent, self.events)
            self.assertEqual(destination.parent, self.events)
            self.assertFalse(destination.exists())
            item = json.loads(temp.read_text("utf-8"))
            self.assertEqual(destination.stem, item["id"])
            real_replace(temp, destination)
            published.append(destination)

        def writer(index):
            start.wait(timeout=5)
            return protocol.append_event(self.root, platform="codex", state="working",
                                         tool_name=f"memory_{index}")

        with patch.object(protocol.os, "replace", observe_publish), ThreadPoolExecutor(4) as pool:
            self.assertEqual(list(pool.map(writer, range(4))), [True] * 4)
        self.assertEqual(set(self.events.iterdir()), set(published))
        self.assertEqual(len(set(published)), 4)
        self.assertEqual({json.loads(p.read_bytes())["tool_name"] for p in published},
                         {f"memory_{i}" for i in range(4)})

    def test_disable_finishes_while_emit_is_between_check_and_publish(self):
        protocol.set_enabled(self.root, True)
        checked, resume = threading.Event(), threading.Event()
        check = protocol.is_enabled
        main = threading.current_thread()

        def pause_emitter(root):
            enabled = check(root)
            if threading.current_thread() is not main:
                checked.set()
                self.assertTrue(resume.wait(5))
            return enabled

        with patch.object(protocol, "is_enabled", pause_emitter), ThreadPoolExecutor(1) as pool:
            emitter = pool.submit(protocol.append_event, self.root, platform="codex", state="done")
            try:
                self.assertTrue(checked.wait(5))
                self.assertFalse(protocol.set_enabled(self.root, False)["enabled"])
            finally:
                resume.set()
            self.assertFalse(emitter.result(timeout=5))
        self.assertEqual(list(self.events.iterdir()), [])

    def test_six_states_and_invalid_inputs(self):
        states = {"offline", "idle", "working", "waiting_input", "done", "error"}
        self.assertEqual(set(protocol.SUPPORTED_STATES), states)
        protocol.set_enabled(self.root, True)
        for state in states:
            self.assertTrue(protocol.append_event(self.root, platform="codex", state=state))
        for field, value in (("state", "busy"), ("state", None), ("ttl_sec", 0), ("ttl_sec", -1),
                             ("ttl_sec", True), ("ttl_sec", float("nan")), ("ttl_sec", float("inf"))):
            event = {"platform": "codex", "state": "idle", field: value}
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                protocol.append_event(self.root, event)
        saved = [json.loads(p.read_bytes()) for p in self.events.iterdir()]
        self.assertCountEqual([e["state"] for e in saved], states)
        self.assertTrue(all(e["type"] == "activity" and e["platform"] == "codex" for e in saved))

    def test_interaction_schema_and_expiry_at_ttl_boundary(self):
        protocol.set_enabled(self.root, True)
        base = dict(type="interaction", from_platform="antigravity", to_platform="codex",
                    created_at=1000, ttl_sec=10)
        scripts = {"delegate_supervise", "handoff", "cheer"}
        self.assertEqual(set(protocol.INTERACTION_SCRIPTS), scripts)
        for script in scripts:
            self.assertTrue(protocol.append_event(self.root, base, script=script, label="试演"))
        for changes in (dict(script="unknown"), dict(script="cheer", to_platform=None),
                        dict(script="handoff", from_platform=""), dict(script="cheer", label="长" * 129)):
            with self.subTest(changes=changes), self.assertRaises((HubError, ValueError)):
                protocol.append_event(self.root, base, **changes)
        files = list(self.events.glob("*.json"))
        self.assertEqual(len(files), 3)
        for path in files:
            record = json.loads(path.read_bytes())
            self.assertIn(record["script"], scripts)
            self.assertEqual(record, dict(base, id=path.stem, script=record["script"], label="试演"))
        snap = collect_snapshot(self.root, process_probe=tuple, sessions_dir=False, now=1009)
        self.assertCountEqual([e["id"] for e in snap["interactions"]], [p.stem for p in files])
        protocol.append_event(self.root, platform="codex", state="done", created_at=1009, ttl_sec=10)
        snap = collect_snapshot(self.root, process_probe=tuple, sessions_dir=False, now=1010)
        self.assertEqual(snap["interactions"], [])
        remaining, = self.events.iterdir()
        self.assertEqual(json.loads(remaining.read_bytes())["state"], "done")


class PetPackTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.custom = self.root / "data" / "pet" / "custom_packs"

    def test_builtin_packs_and_inferred_custom_override(self):
        builtin = packs.discover_packs(self.root)
        skins = {"gemini": "Gemini 娘", "gpt": "GPT 龙娘", "claude": "Claude 娘", "deepseek": "DeepSeek 娘"}
        self.assertEqual(set(builtin), {*skins, "generic"})
        self.assertEqual(list(self.root.iterdir()), [])
        for key, pack in builtin.items():
            self.assertEqual(pack["source"], "builtin")
            self.assertTrue(set(packs.ACTIONS) <= pack["states"].keys())
        for key, name in skins.items():
            with self.subTest(key=key):
                pack = builtin[key]
                self.assertEqual((pack["mode"], pack["name"], pack.get("desk")), ("crosspet", name, "desk.webp"))
                poses = pack["crosspet"]["poses"]
                self.assertEqual(len(poses), 38)
                self.assertNotIn(pack["desk"], poses.values())
                self.assertTrue({"idle", "walk-1", "walk-2", "walk-3", "walk-4"} <= poses.keys())
                self.assertEqual(pack["preview"], poses["idle"])
                for path in poses.values():
                    self.assertTrue(packs.resolve_asset_path(self.root, "builtin", key, path).is_file())
        gpt = self.custom / "gpt"
        gpt.mkdir(parents=True)
        for name in ("idle.gif", "working.webp"):
            (gpt / name).touch()
        studio = self.custom / "studio"
        studio.mkdir()
        (studio / "avatar.png").touch()
        found = packs.discover_packs(self.root)
        self.assertEqual(set(found), set(builtin) | {"studio"})
        self.assertEqual(found["gpt"]["source"], "custom")
        self.assertEqual(found["generic"], builtin["generic"])
        for state, (name, kind) in {"working": ("working.webp", "webp"), "done": ("idle.gif", "gif")}.items():
            asset = found["gpt"]["states"][state]
            self.assertEqual((asset["path"], asset["type"]), (name, kind))
        self.assertTrue(set(packs.ACTIONS) <= found["studio"]["states"].keys())
        self.assertTrue(all(s["path"] == "avatar.png" for s in found["studio"]["states"].values()))
        self.assertEqual(list(self.custom.rglob("pack.json")), [])
        (gpt / "pack.json").write_text("{", encoding="utf-8")
        self.assertEqual(packs.discover_packs(self.root)["gpt"], builtin["gpt"])

    def test_asset_boundary_rejects_traversal_absolute_and_nonstatic_paths(self):
        for pack_id, rel in (("codex", "../avatar.png"), ("codex", r"sub\..\avatar.png"),
                             ("..", "idle.gif"), ("codex", str(self.root / "outside.png")),
                             ("codex", "/outside.gif"), ("codex", r"C:\outside.png"),
                             ("codex", r"\\server\share\avatar.png"), ("codex", "avatar.html"),
                             ("codex", "avatar.png:extra.gif"), ("codex", "pack.json"),
                             ("codex", "other.JSON"), ("codex", "model.glb"), ("codex", "model.moc3"),
                             ("codex", "track.mp3"), ("codex", "track.wav")):
            with self.subTest(pack_id=pack_id, rel=rel), self.assertRaises(ValueError):
                packs.resolve_asset_path(self.root, "custom", pack_id, rel)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_redirected_pack_and_nested_asset_are_rejected(self):
        target = self.root / "隔离根内的外部图库"
        target.mkdir()
        (target / "avatar.png").write_bytes(b"outside")
        pack = self.custom / "codex"
        pack.mkdir(parents=True)
        for pack_id, rel in (("studio", "avatar.png"), ("codex", "sub/avatar.png")):
            redirect = (self.custom / pack_id / rel).parent
            try:
                redirect.symlink_to(target, target_is_directory=True)
            except OSError as exc:
                # Windows 普通令牌可能没有符号链接特权；目录联接可真实验证相同的越界。
                if os.name != "nt" or exc.winerror != 1314:
                    raise
                import _winapi
                _winapi.CreateJunction(str(target), str(redirect))
                self.assertTrue(redirect.is_junction())
                self.addCleanup(redirect.rmdir)
            else:
                self.addCleanup(redirect.unlink)
            with self.subTest(pack_id=pack_id, rel=rel), self.assertRaises(ValueError):
                packs.resolve_asset_path(self.root, "custom", pack_id, rel)
        self.assertNotIn("studio", packs.discover_packs(self.root))
        self.assertEqual((target / "avatar.png").read_bytes(), b"outside")
