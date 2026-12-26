"""供 test_pet_crosspet 发现的后端用例，所有文件与模型请求均隔离。"""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import random
import threading
import unittest
from unittest.mock import Mock, patch

from addons.pet import dialogue, llm_chat, protocol
from memhub import context_pack
from memhub.models import HubError
from memhub.service import Service
from tests.common import isolated


class CrossPetDialogueTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.directory = protocol.pet_dir(self.root)
        self.cast = ["codex", "antigravity"]
        self.enterContext(patch.dict(os.environ, {"MEMHUB_PET_LLM_API_KEY": ""}))
        self.enterContext(patch.object(dialogue, "random", random.Random(42)))

    def talk(self, **options):
        return dialogue.pick_dialogue(self.root, self.cast, **options)

    def test_llm_save_preserves_config_and_secret_on_damage(self):
        self.directory.mkdir(parents=True)
        path = self.directory / "config.json"
        secret = self.directory / "llm_secret.json"
        secret.write_bytes(b'{}')
        for raw in (b'{', b'[]', b'{"llm":{"enabled":1}}', b'{"idle_hide_sec":NaN}'):
            path.write_bytes(raw)
            with self.assertRaises(HubError):
                llm_chat.configure_llm(self.root, {}, clear_key=True)
            self.assertEqual(path.read_bytes(), raw)
            self.assertEqual(secret.read_bytes(), b'{}')
        path.write_text('{"model_mappings":false,"idle_hide_sec":42}', encoding="utf-8-sig")
        llm_chat.configure_llm(self.root, {"model": "local"})
        saved = json.loads(path.read_bytes())
        self.assertIs(saved["model_mappings"], False)
        self.assertEqual(saved["idle_hide_sec"], 42)
        self.assertEqual(saved["llm"]["model"], "local")

    def test_disabled_readonly_preview_and_counters(self):
        with patch.object(llm_chat, "_open") as network:
            self.assertEqual(self.talk(prefer_llm=True)["source"], "local")
            self.assertFalse(dialogue.record_social(self.root, "codex", "shakes"))
            self.assertEqual(dialogue.social_summary(self.root), {"characters": {}, "hearts": {}})
            self.assertFalse(llm_chat.llm_status(self.root)["enabled"])
            network.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_legacy_llm_and_stage_preferences_validation(self):
        for fields in (dict(stage_cast="gpt"), dict(stage_cast=["../a"]), dict(stage_cast=["a", "a"]),
                       dict(llm={"api_key": "key"}), dict(llm={"cooldown_sec": True}),
                       dict(llm={"cooldown_sec": 59}), dict(llm={"cooldown_sec": 7201}),
                       dict(llm={"enabled": "true"}), dict(llm={"base_url": "https://u:p@abc/v1"}),
                       dict(llm={"base_url": "https://host/v1?key=test"})):
            with self.subTest(fields=fields), self.assertRaises(HubError):
                protocol.update_config(self.root, fields)
        self.assertEqual(list(self.root.iterdir()), [])
        for cooldown in (60, 7200):
            cfg = protocol.update_config(self.root, dict(llm={"cooldown_sec": cooldown}, stage_cast=self.cast))
            self.assertEqual(cfg["llm"], dict(protocol.default_llm_config(), cooldown_sec=cooldown))
            self.assertEqual(cfg["stage_cast"], self.cast)

    def test_cast_tiers_custom_events_and_summary(self):
        protocol.set_enabled(self.root, True)
        pair = "antigravity+codex"
        first_lines = set()
        for score in (0, 4, 8):
            protocol.atomic_write_json(self.directory / "social.json", {"hearts": {pair: score},
                                                                       "private": "unrelated"})
            rows = self.talk()["timeline"]
            first_lines.add(rows[0]["text"])
            self.assertIn(len(rows), (2, 3))
            self.assertTrue(all(row.keys() == {"platform", "text", "pose", "emotion",
                                               "delay_ms", "duration_ms"} for row in rows))
            self.assertEqual(dialogue.social_summary(self.root)["hearts"][pair], score + 1)
            self.assertNotIn("unrelated", json.dumps(dialogue.social_summary(self.root)))
        self.assertEqual(len(first_lines), 3)
        self.cast += ["claude", "gpt", "gemini", "deepseek", "dsh", "glm", "qwen", "kimi",
                      "grok", "doubao", "minimax", "my-pet"]
        for trigger in dialogue.TRIGGERS:
            rows = self.talk(trigger=trigger)["timeline"]
            self.assertEqual([r["platform"] for r in rows], self.cast)
            self.assertTrue(all(r["duration_ms"] > 0 for r in rows))
            self.assertTrue(all(a["delay_ms"] < b["delay_ms"] for a, b in zip(rows, rows[1:])))
        self.assertLessEqual(max(dialogue.social_summary(self.root)["hearts"].values()), 10)
        self.cast = ["claude", "grok"]
        script = {"cast": self.cast, "lines": [dict(platform=a, text=a+"的原创台词") for a in self.cast]}
        protocol.atomic_write_json(self.directory / "custom_dialogues.json", {"scripts": [None, script]})
        self.assertEqual(self.talk()["timeline"][0]["text"], "claude的原创台词")

    def test_social_counters_map_registered_agents_and_keep_concurrent_updates(self):
        protocol.set_enabled(self.root, True)
        registry = self.root / "integrations" / "platforms.json"
        registry.parent.mkdir()
        registry.write_text(json.dumps({"overrides": {"codex": {"agent": "my-codex-agent"}}}), "utf-8")
        protocol.append_event(self.root, platform="my-codex-agent", state="done")
        protocol.acknowledge_done(self.root, "codex", petted=True)
        with ThreadPoolExecutor(4) as pool:
            self.assertTrue(all(pool.map(lambda _: dialogue.record_social(self.root, "codex", "shakes"), range(8))))
        self.assertEqual(dialogue.social_summary(self.root)["characters"], {"codex": {
            "rounds": 1, "pats": 1, "shakes": 8}})

    def configure(self, *, context=False, **options):
        settings = dict(enabled=True, base_url="http://127.0.0.1:11434/v1", model="local", cooldown_sec=60)
        if context:
            settings["use_memhub_context"] = True
        return llm_chat.configure_llm(self.root, settings, **options)

    def test_old_defaults_and_new_destination_require_explicit_permissions(self):
        protocol.set_enabled(self.root, True)
        old = dict(enabled=True, use_memhub_context=True, base_url="http://127.0.0.1:11434/v1", model="local")
        protocol.atomic_write_json(self.directory / "config.json", {"llm": old})
        with patch.object(llm_chat, "_open") as network:
            self.assertEqual(self.talk(prefer_llm=True)["source"], "local")
            network.assert_not_called()
        self.configure()
        self.assertTrue(protocol.permission(self.root, "model"))
        self.assertFalse(protocol.permission(self.root, "context"))
        self.configure(context=True)
        self.assertTrue(protocol.permission(self.root, "context"))
        for change in ({"model": "other"}, {"base_url": "http://127.0.0.1:12344/v1"}):
            # 即使旧页面提交的完整设置仍带两个 true，也不向新目的端继承授权。
            settings = dict(llm_chat.llm_status(self.root), **change)
            settings.pop("has_api_key")
            result = llm_chat.configure_llm(self.root, settings)
            self.assertFalse(result["enabled"])
            self.assertFalse(result["use_memhub_context"])
            self.assertFalse(protocol.permission(self.root, "context"))
            llm_chat.configure_llm(self.root, dict(enabled=True, use_memhub_context=True))
            self.assertTrue(protocol.permission(self.root, "model"))
            self.assertTrue(protocol.permission(self.root, "context"))

    def test_llm_disabled_key_lifecycle_and_endpoint_binding(self):
        protocol.set_enabled(self.root, True)
        with patch.object(llm_chat, "_open") as network:
            self.assertEqual(self.talk(prefer_llm=True)["source"], "local")
            network.assert_not_called()
        key = "local-only-test-key"
        status = self.configure(api_key=key)
        self.assertTrue(status["has_api_key"])
        self.assertNotIn(key, (self.directory / "config.json").read_text("utf-8"))
        self.assertNotIn(key, json.dumps(llm_chat.llm_status(self.root)))
        old = status["base_url"]
        changed = llm_chat.configure_llm(self.root, {"base_url": "https://example.invalid/v1"})
        self.assertFalse(changed["has_api_key"])
        self.assertEqual(llm_chat._api_key(self.root, changed["base_url"]), "")
        with patch.dict(os.environ, {"MEMHUB_PET_LLM_API_KEY": "environment-precedence"}):
            self.assertEqual(llm_chat._api_key(self.root, old), "environment-precedence")
        cleared = llm_chat.configure_llm(self.root, {}, clear_key=True)
        self.assertFalse(cleared["has_api_key"])
        self.assertFalse((self.directory / "llm_secret.json").exists())

    def test_llm_payload_uses_five_public_current_summaries_and_enforces_cooldown(self):
        hub = Service(self.root)
        for i in range(7):
            hub.record("global", "fact", f"公开{i}", "短摘要" + "长" * 200, force=True, sync=False)
        hub.record("global", "fact", "不可见", "PRIVATE_MARKER", visibility="private", sync=False)
        hub.record("study", "fact", "本项目", "PROJECT_MARKER", sync=False)
        hub.record("global", "preference", "口令", "PROMPT_MARKER", slot="prompt.test", sync=False)
        archived = hub.record("global", "fact", "归档", "ARCHIVED_MARKER", sync=False)
        hub.set_archived(archived["mid"], True)
        self.configure(api_key="secret-test", context=True)
        protocol.set_enabled(self.root, True)
        topics_before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in hub.db.directory.glob("hub.sqlite3*")}
        sample = [{"platform": a, "text": "模" * 200} for a in self.cast]
        completion = {"choices": [{"message": {"content": json.dumps(dict(timeline=sample))}}]}
        with patch.object(llm_chat, "_open") as actual:
            self.assertEqual(self.talk(prefer_llm=True)["source"], "local")
            actual.assert_not_called()
            network = Mock(return_value=BytesIO(json.dumps(completion).encode()))
            answer = self.talk(prefer_llm=True, opener=network)
            self.assertEqual(answer["source"], "llm")
            self.assertEqual(len(answer["timeline"][0]["text"]), 120)
            req = network.call_args.args[0]
            self.assertEqual(network.call_args.kwargs["timeout"], 6)
            self.assertEqual(req.full_url, "http://127.0.0.1:11434/v1/chat/completions")
            self.assertEqual(req.headers["Authorization"], "Bearer secret-test")
            scene = json.loads(json.loads(req.data)["messages"][1]["content"])
            self.assertEqual([v["title"] for v in scene["topics"]], [f"公开{i}" for i in (6, 5, 4, 3, 2)])
            self.assertLessEqual(max(len(v["summary"]) for v in scene["topics"]), 160)
            self.assertNotIn(b"PRIVATE_MARKER", req.data)
            self.assertNotIn(b"ARCHIVED_MARKER", req.data)
            self.assertNotIn(b"PROJECT_MARKER", req.data)
            self.assertNotIn(b"PROMPT_MARKER", req.data)
            self.assertEqual(self.talk(prefer_llm=True, opener=network)["source"], "local")
            network.assert_called_once()
        self.assertEqual(topics_before, {p.name: (p.stat().st_mtime_ns, p.read_bytes())
                                        for p in hub.db.directory.glob("hub.sqlite3*")})

    def test_llm_timeout_invalid_responses_and_no_context_fall_back(self):
        protocol.set_enabled(self.root, True)
        self.configure()
        llm_chat.configure_llm(self.root, {"use_memhub_context": False})
        for simulated in [TimeoutError(), b"{}", b"no-json", b"x" * (65536 + 1)]:
            (self.directory / "llm_usage.json").unlink(missing_ok=True)
            with patch.object(context_pack, "pet_topics") as topics:
                network = Mock()
                if isinstance(simulated, Exception):
                    network.side_effect = simulated
                else:
                    network.return_value = BytesIO(simulated)
                self.assertEqual(self.talk(prefer_llm=True, opener=network)["source"], "local")
                topics.assert_not_called()
                network.assert_called_once()
                self.assertNotIn("topics", json.loads(json.loads(network.call_args.args[0].data)["messages"][1]["content"]))
        self.assertFalse((self.root / "data" / "hub.sqlite3").exists())

    def test_revocation_during_scene_preparation_blocks_request(self):
        protocol.set_enabled(self.root, True)
        hub = Service(self.root)
        shared = hub.record("global", "fact", "已撤回", "敏感样例", sync=False)
        self.configure(context=True)
        original = context_pack.pet_topics
        network = Mock()

        def revoke(root):
            picked = original(root)
            if picked:
                hub.set_visibility(shared["mid"], "private")
            return picked

        with patch.object(context_pack, "pet_topics", revoke):
            self.assertEqual(self.talk(prefer_llm=True, opener=network)["source"], "local")
        network.assert_not_called()
        self.assertEqual(hub.timeline(mid=shared["mid"])["items"][0]["visibility"], "private")

    def test_real_loopback_redirect_never_receives_key_or_topics(self):
        requests = []

        class Endpoint(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append((self.path, self.headers.get("Authorization")))
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()

            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Endpoint))
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        protocol.set_enabled(self.root, True)
        llm_chat.configure_llm(self.root, dict(enabled=True, base_url=f"http://127.0.0.1:{server.server_port}/v1",
                                               model="fake"), api_key="unit-test-key")
        with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1"}):
            self.assertEqual(self.talk(prefer_llm=True, opener=llm_chat._open)["source"], "local")
        self.assertEqual(requests, [("/v1/chat/completions", "Bearer unit-test-key")])
