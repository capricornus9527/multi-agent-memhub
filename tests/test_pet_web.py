"""桌宠薄接入的只读、静态资源及交互回归，使用项目内独立根。"""
import json
import os
from pathlib import Path
import time
from unittest.mock import patch

from addons.pet.animation_spec import shared_spec
from addons.pet.protocol import append_event, pet_dir, set_enabled, update_config
from tests.common import ROOT
from tests.test_interfaces import request
from tests.test_wave3_web import run_dialog_script
from tests.test_web_and_platforms import WebCase


class PetWebTests(WebCase):
    def test_model_preferences_round_trip_and_qoder_hook_preview(self):
        self.start()
        overview = self.api("/api/pet")
        self.assertEqual((overview["config"]["summon_mode"], overview["config"]["idle_hide_sec"]),
                         ("on_demand", 300))
        hooks = overview["hooks"]["qoder_cn"]["hooks"]
        for event in ("SessionStart", "PostToolUse", "PostModelSwitch", "QueryEnd"):
            args = hooks[event][0]["hooks"][0]["args"]
            self.assertIn("--stdin-hook", args)
            self.assertEqual(args[args.index("--platform") + 1], "qoder_cn")
        changes = dict(summon_mode="always", idle_hide_sec=0, model_mappings={
            "studio-v2": {"model_family": "deepseek", "pack_id": "dsh"}})
        self.api("/api/pet", dict(action="config", config=changes))
        for bad in (dict(summon_mode="sometimes"), dict(idle_hide_sec=True),
                    dict(idle_hide_sec=86401), dict(model_mappings={"auto": "deepseek"})):
            with self.subTest(bad=bad):
                error = self.api("/api/pet", dict(action="config", config=bad), status=400)
                self.assertEqual(error["code"], "INVALID_ARGUMENT")
        actual = self.api("/api/pet")["config"]
        self.assertEqual({k: actual[k] for k in changes}, changes)

    def test_provider_catalog_and_offline_probe(self):
        self.start()
        path = "/api/pet/providers"
        directory = pet_dir(self.root)
        self.assertEqual(request(self.server.url, target=path)[0], 403)
        defaults = self.api(path)["providers"]
        self.assertEqual({p["id"] for p in defaults}, {"antigravity", "codex", "qoder_cn", "workbuddy"})
        self.assertFalse(directory.exists())
        script = self.root / "offline.py"
        script.write_text(
            "import json, sys\n"
            "print(json.dumps(dict(ok=True, platform='studio', pool=sys.argv[1], updated_at=100,"
            "items=[dict(label='余额', text='剩余 120 积分')])))\n", encoding="utf-8")
        directory.mkdir()
        registry = {"providers": {"studio": {"label": "本地样本", "quota_pools": ["first", "second"],
                                             "quota_cmd": ["{python}", "-B", "-X", "utf8", "{root}/offline.py",
                                                           "{pool}"]},
                                  "broken": {"status_cmd": ["{python}", "-B", "-c", "print('not json')"]},
                                  "codex": {"enabled": False}}}
        (directory / "providers.json").write_text(json.dumps(registry), encoding="utf-8")
        with patch("addons.pet.provider_runner._capture", side_effect=AssertionError("查看清单时执行了探针")):
            entries = {p["id"]: p for p in self.api(path)["providers"]}
        self.assertEqual(entries["studio"], dict(id="studio", label="本地样本", enabled=True, modes=["quota"],
                                                 quota_pools=["first", "second"]))
        self.assertFalse(entries["codex"]["enabled"])
        set_enabled(self.root, True)
        update_config(self.root, {"permissions": {"sample": True, "sessions": True, "session_sources": ["studio", "broken"]}})
        for pool in ("first", "second"):
            body = dict(action="provider_test", platform="studio")
            if pool == "second":
                body.update(mode="quota", pool=pool)
            result = self.api("/api/pet", body)["result"]
            self.assertEqual((result["ok"], result["pool"], result["items"]),
                             (True, pool, [dict(label="余额", text="剩余 120 积分")]))
        failed = self.api("/api/pet", dict(action="provider_test", platform="broken", mode="status"))["result"]
        self.assertFalse(failed["ok"])
        self.assertTrue(failed["reason"])
        self.assertEqual(failed["runs"], [])

    def test_provider_test_request_guards(self):
        self.start()
        body = dict(action="provider_test", platform="codex")
        with patch("addons.pet.web_api.run_provider_test", side_effect=AssertionError("不应运行探针")):
            for key in ("Origin", "X-MemHub-CSRF"):
                headers = dict(self.write_headers, **{key: "invalid"})
                self.assertEqual(request(self.server.url, target="/api/pet", method="POST",
                                         headers=headers, body=b"")[0], 403)
            for change, status in ((dict(platform="../codex"), 400), (dict(platform="missing"), 404),
                                   (dict(command=["tool"]), 400), (dict(pool="unknown"), 400),
                                   (dict(mode="status", pool=""), 400), (dict(mode="launch"), 400),
                                   (dict(platform="antigravity", mode="status"), 400)):
                with self.subTest(change=change):
                    self.api("/api/pet", dict(body, **change), status=status)
            self.api("/api/pet/providers", body, status=405)
            directory = pet_dir(self.root)
            directory.mkdir()
            (directory / "providers.json").write_text('{"codex":{"enabled":false}}', encoding="utf-8")
            error = self.api("/api/pet", body, status=409)
            self.assertEqual(error["code"], "INVALID_STATE")

    def test_stage_poll_delay_is_bounded(self):
        self.start()
        status, _, body = request(self.server.url, target="/api/pet/stage.js", headers=self.auth)
        self.assertEqual(status, 200)
        js = body.decode("utf-8")
        refresh = js[js.index("function refresh()"):js.index("function write(body,")]
        delays = run_dialog_script("""
            const result = [], seconds = [1e20, 0.01, 3], alive = true;
            let data, reading = 0, timer, pendingWrites = 0;
            function clearTimeout() {}
            function setTimeout(fn, ms) { result.push(ms); }
            function render() {}
            function api() { return Promise.resolve({enabled:true, config:{poll_interval_sec:seconds.shift()}}); }
        """ + refresh + "refresh().then(refresh).then(refresh);")
        self.assertEqual(delays, [300000, 500, 3000])

    def test_cold_read_and_resource_contract(self):
        self.start()
        directory = pet_dir(self.root)
        result = self.api("/api/pet")
        self.assertFalse(result["enabled"])
        self.assertNotIn("stage_mode", result["config"])
        self.assertEqual(set(result), {"enabled", "config", "snapshot", "daemon", "desktop",
                                       "hooks", "packs", "custom_packs_dir", "social_summary", "llm_status",
                                       "custom_bg_dir", "custom_bg_active", "studio_desks", "workload"})
        self.assertEqual(result["workload"], shared_spec()["workload"])
        self.assertEqual(Path(result["custom_bg_dir"]), directory / "custom_bg")
        self.assertEqual(result["custom_bg_active"], {"day": False, "night": False, "desk": False})
        for name in ("stage.js", "crosspet.js", "dialogue.js", "stage.css",
                     "asset/builtin/gpt/walk-1.webp", "asset/builtin/generic/avatar.svg"):
            url = "/api/pet/" + name
            self.assertEqual(request(self.server.url, target=url)[0], 403)
            status, headers, body = request(self.server.url, target=url, headers=self.auth)
            self.assertEqual(status, 200)
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            if name.endswith(".css"):
                css = body.decode("utf-8")
                self.assertRegex(css, r"#tool-pet\s*\{\s*padding:\s*0")
                self.assertNotIn("data-motion", css)
            if name.endswith(".svg"):
                self.assertEqual(headers.get_content_type(), "image/svg+xml")
                self.assertIn("sandbox", " ".join(headers.get_all("Content-Security-Policy")))
            if name.endswith(".webp"):
                self.assertEqual(headers.get_content_type(), "image/webp")
                self.assertEqual(body[8:12], b"WEBP")
            if name.endswith(".js"):
                js = body.decode("utf-8")
                self.assertNotRegex(js, r"(?i)innerHTML|outerHTML|insertAdjacentHTML|document\.write")
                self.assertTrue(run_dialog_script("const result = !!new Function(" + json.dumps(js) + ");"))
        for headers in (dict(self.write_headers, Origin="null"), dict(self.write_headers, **{"X-MemHub-CSRF": ""})):
            status, _, _ = request(self.server.url, target="/api/pet", method="POST", headers=headers,
                                   body=b'{"action":"prepare_packs_dir"}')
            self.assertEqual(status, 403)
        self.assertFalse(directory.exists())

    def test_readonly_fallback_and_done_acknowledgement(self):
        self.start()
        set_enabled(self.root, True)
        directory = pet_dir(self.root)
        append_event(self.root, platform="codex", state="working", created_at=time.time() - 5, ttl_sec=1)
        append_event(self.root, platform="codex", state="done")

        def files():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in directory.rglob("*") if p.is_file()}

        def status():
            return next(p["state"] for p in self.api("/api/pet")["snapshot"]["platforms"] if p["id"] == "codex")

        before = files()
        self.assertEqual(status(), "done")
        self.assertEqual(files(), before, "回退采样的 GET 不能清理过期事件或写入快照")
        self.api("/api/pet", dict(action="interact", script="petted", platform="codex"))
        self.assertNotEqual(status(), "done")
        append_event(self.root, platform="codex", state="working")
        self.api("/api/pet", dict(action="interact", script="petted", platform="codex"))
        self.assertEqual(status(), "working")
        append_event(self.root, platform="codex", state="done")
        self.assertEqual(status(), "done")

    def test_binding_updates_apply_to_fresh_snapshot_without_resampling_or_writing_it(self):
        self.start()
        set_enabled(self.root, True)
        from addons.pet.provider_runner import sampling_revision
        update_config(self.root, {"permissions": {"sample": True, "sessions": True, "session_sources": ["codex"]}})
        path = pet_dir(self.root) / "state.json"
        daemon = {"running": True}
        cached = dict(daemon=daemon, updated_at=time.time(), interactions=[], sampling_revision=sampling_revision(self.root),
                      platforms=[dict(id="dsh", state="working", pack_id="generic"),
                                 dict(id="codex", state="offline", pack_id="codex")])
        raw = json.dumps(cached).encode()
        path.write_bytes(raw)
        with patch("addons.pet.web_api.daemon_status", return_value=daemon), \
                patch("addons.pet.web_api.collect_snapshot", side_effect=AssertionError("意外的重新采样")):
            for change, expected in (({"dsh": "gemini", "codex": "deepseek"}, ["gemini", "deepseek"]),
                                     ({"dsh": "unavailable"}, ["deepseek", "deepseek"]),
                                     ({"codex": ""}, ["deepseek", "gpt"])):
                self.api("/api/pet", dict(action="config", config={"pack_bindings": change}))
                overview = self.api("/api/pet")
                self.assertEqual([p["pack_id"] for p in overview["snapshot"]["platforms"]], expected)
                self.assertEqual(overview["snapshot"]["platforms"][0]["state"], "working")
                self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(overview["config"]["pack_bindings"], {"dsh": "unavailable"})

    def test_custom_manifest_loads_internally_and_json_is_never_served(self):
        self.start()
        directory = pet_dir(self.root)
        pack = directory / "custom_packs" / "codex"
        pack.mkdir(parents=True)
        (pack / "idle.gif").touch()
        (pack / "pack.json").write_text(json.dumps({
            "id": "codex", "name": "个人角色包", "states": {"idle": {"type": "gif", "path": "idle.gif"}}
        }), "utf-8")
        (pack / "notes.JSON").write_text('{"unused":"private-marker"}', "utf-8")
        (directory / "config.json").write_text('{"other":"private-marker","collapsed":true}', "utf-8")
        overview = self.api("/api/pet")
        self.assertTrue(overview["config"]["collapsed"])
        self.assertNotIn("private-marker", json.dumps(overview))
        self.assertEqual(overview["packs"]["codex"]["name"], "个人角色包")
        for key in ("custom/codex/notes.JSON", "custom/codex/notes%2eJSON",
                    "custom/codex/pack.json", "builtin/gpt/pack.json"):
            with self.subTest(key=key):
                self.api("/api/pet/asset/" + key, status=404)

    def test_config_and_explicit_pack_directory(self):
        self.start()
        directory = pet_dir(self.root) / "custom_packs"
        self.api("/api/pet", {"action": "refresh_packs"})
        self.assertFalse(directory.exists())
        self.api("/api/pet", {"action": "prepare_packs_dir"})
        self.assertTrue(directory.is_dir())
        set_enabled(self.root, True)
        for config in ({"sound_enabled": 1}, {"positions": {"codex": {"x": 2, "y": 0}}},
                       {"poll_interval_sec": 0.49}, {"poll_interval_sec": 300.01}, {"enabled": False}):
            self.api("/api/pet", dict(action="config", config=config), status=400)
        for limit in (0.5, 300):
            result = self.api("/api/pet", dict(action="config", config={"poll_interval_sec": limit}))
            self.assertEqual(result["config"]["poll_interval_sec"], limit)
        self.api("/api/pet", dict(action="config", config={"positions": {"codex": {"x": 0.3, "y": 0.7}}}))
        self.api("/api/pet", dict(action="config", config={"collapsed": True}))
        config = self.api("/api/pet")["config"]
        self.assertTrue(config["collapsed"])
        self.assertEqual(config["positions"], {"codex": {"x": 0.3, "y": 0.7}})

    def test_retired_stage_mode_is_rejected_before_creating_pet_data(self):
        self.start()
        directory = pet_dir(self.root)
        url = "/api/pet"
        overview = self.api(url)
        self.assertNotIn("stage_mode", overview["config"])
        for actor in ("gemini", "gpt", "deepseek"):
            self.assertEqual(overview["packs"][actor]["mode"], "crosspet")
        self.assertNotIn("roam_mode", overview["packs"]["gemini"])
        for mode in ("roam", "bench"):
            self.api(url, dict(action="config", config={"stage_mode": mode}), status=400)
        self.assertFalse(directory.exists())

    def studio(self, part, mime="image/webp"):
        url = "/api/pet/studio/" + part
        status, headers, body = request(self.server.url, target=url, headers=self.auth)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), mime)
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        return body

    def test_studio_role_desk_routes_and_priority(self):
        self.start()
        builtin = ROOT / "addons/pet/assets/studio/studio_desk_claude.webp"
        self.assertEqual(self.studio("desk/claude"), builtin.read_bytes())
        directory = pet_dir(self.root) / "custom_bg"
        directory.mkdir(parents=True)
        for name in ("claude.png", "claude.webp", "new-1.png", "con.png", "bad.id.webp"):
            (directory / ("desk_" + name)).write_bytes(name.encode())
        self.assertEqual(self.api("/api/pet")["studio_desks"], ["claude", "new-1"])
        self.assertEqual(self.studio("desk/claude/v/2"), b"claude.webp")
        (directory / "alias").hardlink_to(directory / "desk_claude.webp")
        self.assertEqual(self.studio("desk/claude", "image/png"), b"claude.png")
        for role in ("con", "bad.id", "CLAUDE", "%2e%2e", "../claude", "claude/v/0", "claude/v/01"):
            self.api("/api/pet/studio/desk/" + role, status=404)

    def test_studio_builtins_overrides_and_readonly_fallback(self):
        self.start()
        directory = pet_dir(self.root) / "custom_bg"
        builtin = ROOT / "addons" / "pet" / "assets" / "studio"
        for part in ("day", "night", "desk"):
            self.assertEqual(request(self.server.url, target="/api/pet/studio/" + part)[0], 403)
            self.assertEqual(self.studio(part), (builtin / f"studio_{part}.webp").read_bytes())
        self.assertFalse(directory.parent.exists())
        for name in ("../day", "..%2fday", "day/../../config.json", "%2e%2e%5cday",
                     "%252e%252e", "day.webp", "day.png:secret", "bg", "desk.svg",
                     "day/v/0", "day/v/01", "day/v/-1", "day/v/1.2", "day/v/abc",
                     "desk/v/1/extra", "night/v/%2e%2e", "bg/v/1"):
            with self.subTest(name=name):
                self.api("/api/pet/studio/" + name, status=404)
        self.api("/api/pet", {"action": "prepare_bg_dir", "path": ".."}, status=400)
        self.assertFalse(directory.parent.exists())
        prepared = self.api("/api/pet", {"action": "prepare_bg_dir"})
        self.assertEqual(Path(prepared["custom_bg_dir"]), directory)
        self.assertEqual(list(directory.iterdir()), [])
        for name in ("bg.jpeg", "day.jpg", "day.png", "day.webp", "desk.jpg", "night.svg"):
            (directory / name).write_bytes(name.encode())
        def files():
            return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in directory.iterdir()}
        before = files()
        self.assertEqual(self.studio("day"), b"day.webp")
        self.assertEqual(self.studio("night", "image/jpeg"), b"bg.jpeg")
        self.assertEqual(self.studio("desk"), (builtin / "studio_desk.webp").read_bytes())
        self.assertEqual(self.api("/api/pet")["custom_bg_active"],
                         {"day": True, "night": True, "desk": False})
        self.assertEqual(files(), before)
        (directory / "day.webp").unlink()
        self.assertEqual(self.studio("day", "image/png"), b"day.png")
        (directory / "day.png").unlink()
        self.assertEqual(self.studio("day", "image/jpeg"), b"day.jpg")
        (directory / "desk.png").write_bytes(b"desk")
        self.assertEqual(self.studio("desk", "image/png"), b"desk")
        self.assertEqual(self.studio("desk/v/1", "image/png"), b"desk")
        (directory / "desk.png").write_bytes(b"replacement")
        self.assertEqual(self.studio("desk/v/2", "image/png"), b"replacement")
        self.assertEqual(self.studio("day/v/3", "image/jpeg"), b"day.jpg")
        self.assertEqual(self.studio("night/v/3", "image/jpeg"), b"bg.jpeg")
        self.assertTrue(self.api("/api/pet")["custom_bg_active"]["desk"])
        self.assertFalse((directory.parent / "enabled").exists())

    def test_studio_rejects_redirected_directories_and_files(self):
        self.start()
        directory = pet_dir(self.root) / "custom_bg"
        directory.parent.mkdir(parents=True)
        outside = self.root / "outside"
        outside.mkdir()
        secret = outside / "day.webp"
        secret.write_bytes(b"private")
        (outside / "desk_hidden.webp").write_bytes(b"private")
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(directory))
            remove_link = directory.rmdir
        else:
            directory.symlink_to(outside, target_is_directory=True)
            remove_link = directory.unlink
        builtin = (ROOT / "addons/pet/assets/studio/studio_day.webp").read_bytes()
        try:
            self.assertEqual(self.studio("day"), builtin)
            self.assertNotIn("hidden", self.api("/api/pet")["studio_desks"])
            self.api("/api/pet/studio/desk/hidden", status=404)
            self.assertFalse(any(self.api("/api/pet")["custom_bg_active"].values()))
            self.api("/api/pet", {"action": "prepare_bg_dir"}, status=400)
        finally:
            remove_link()
        directory.mkdir()
        linked = directory / "day.webp"
        try:
            linked.symlink_to(secret)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            linked.hardlink_to(secret)
        self.assertEqual(self.studio("day"), builtin)
        self.assertFalse(self.api("/api/pet")["custom_bg_active"]["day"])
        self.assertEqual(secret.read_bytes(), b"private")
