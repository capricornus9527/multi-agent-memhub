"""模型识别、服装覆盖、配置迁移和事件字段的协议测试。"""

import json
from pathlib import Path
import unittest

from addons.pet.model_router import route_model
from addons.pet.protocol import append_event, pet_dir, read_config_readonly, update_config
from memhub.models import HubError
from tests.common import isolated


class ModelRoutingTests(unittest.TestCase):
    def test_builtin_families_and_default_appearance(self):
        for model, family in (
                ("DeepSeek-R1", "deepseek"), (" GPT-5 ", "gpt"), ("o1", "gpt"),
                ("o3-mini", "gpt"), ("O4-mini", "gpt"), ("codex-mini", "gpt"),
                ("anthropic/Claude-Opus-4", "claude"), ("gemini-3", "gemini"),
                ("Qwen3:8b", "qwen"), ("glm-5", "glm"), ("kimi-k2", "kimi"),
                ("moonshot-v1", "kimi"), ("MiniMax-M2", "minimax"), ("grok-4", "grok"),
                ("doubao-seed", "doubao")):
            with self.subTest(model=model):
                self.assertEqual(route_model(model).model_family, family)
        self.assertEqual(route_model("deepseek-chat"), ("deepseek", "DeepSeek 娘", "deepseek"))
        self.assertEqual(route_model("gpt-5"), ("gpt", "GPT 龙娘", "gpt"))

    def test_placeholders_unknown_and_malformed_never_summon(self):
        for model in (None, "", " ", "AuTo", "AUTO-route", "router", "ROUTER-best",
                      "openrouter/auto", "unknown", "not-a-model", "gpt-1\n", "claude-2\x7f"):
            with self.subTest(model=model):
                self.assertIsNone(route_model(model))
        self.assertIsNone(route_model("Auto-fast", {"a*": "gpt"}))
        self.assertIsNone(route_model("openrouter/auto", {"openrouter/a*": "gpt"}))

    def test_custom_patterns_exact_then_longest_prefix_and_pack_fallback(self):
        rules = {"DS*": "deepseek", "gpt-5*": "gpt", "gpt-*": "kimi",
                 "gpt-5-preview": {"model_family": "claude", "pack_id": "winter"}}
        self.assertEqual(route_model("ds-latest", rules).model_family, "deepseek")
        self.assertEqual(route_model("gpt-4", rules).model_family, "kimi")
        self.assertEqual(route_model("gpt-5.1", rules).model_family, "gpt")
        for packs, pack in (({"winter", "claude"}, "winter"), ({"claude", "generic"}, "claude"),
                            ({"generic"}, "generic"), ({"only"}, "only")):
            with self.subTest(packs=packs):
                self.assertEqual(route_model("GPT-5-PREVIEW", rules, packs),
                                 ("claude", "Claude 娘", pack))
        for model, family, legacy in (("gpt-5", "gpt", "codex"), ("gemini-3", "gemini", "antigravity"),
                                      ("deepseek-chat", "deepseek", "dsh")):
            with self.subTest(model=model):
                packs = {legacy, "generic"}
                self.assertEqual(route_model(model, available_packs=packs).pack_id, legacy)
                self.assertEqual(route_model(model, available_packs=packs | {family}).pack_id, family)


class ModelProtocolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))

    def test_preferences_round_trip_and_defaults_for_legacy_file(self):
        path = pet_dir(self.root) / "config.json"
        path.parent.mkdir(parents=True)
        raw = b'{"sound_enabled":true}'
        path.write_bytes(raw)
        read = read_config_readonly(self.root)
        defaults = dict(summon_mode="on_demand", idle_hide_sec=300, model_mappings={}, providers_file="")
        self.assertEqual({k: read[k] for k in defaults}, defaults)
        self.assertEqual(path.read_bytes(), raw)
        changes = dict(summon_mode="always", idle_hide_sec=0, providers_file="./cli/providers.json",
                       model_mappings={"private-*": {"model_family": "glm", "pack_id": "winter"}})
        update_config(self.root, changes)
        read = read_config_readonly(self.root)
        self.assertEqual({k: read[k] for k in changes}, changes)
        self.assertEqual(update_config(self.root, {"idle_hide_sec": 86400})["idle_hide_sec"], 86400)

    def test_invalid_preferences_rejected_before_writing(self):
        for key, bad in {
                "summon_mode": (None, True, "auto"),
                "idle_hide_sec": (False, -1, 86401, 1.0, "2"),
                "providers_file": (None, "../providers.json", "C:drive.json", "/abs", r"\\srv\share",
                                   "x/../../outside", "CON.json", "conf.json:stream", "test\n.json"),
                "model_mappings": ([], {1: "gpt"}, {"*": "gpt"}, {"": "gpt"}, {"bad**": "gpt"},
                                   {"ds": "deepseek", "DS": "gpt"}, {"gpt": "bad/id"},
                                   {"gpt-5": {"model_family": "gpt", "pack_id": "../bad"}},
                                   {"gpt": {"pack_id": "codex"}}, {"x": {"model_family": "gpt", "typo": 1}},
                                   {f"model-{i}": "gpt" for i in range(129)}),
        }.items():
            for value in bad:
                with self.subTest(key=key, value=value), self.assertRaises(HubError):
                    update_config(self.root, {key: value})
        self.assertEqual(list(self.root.iterdir()), [])

    def test_metadata_retains_identifiers_only_and_rejects_ambiguous_release(self):
        args = dict(platform="codex", state="done", force=True)
        append_event(self.root, **args, model=" OPENAI/GPT-5 ", session_id="s.A-1", run_id="Req:42",
                     prompt="private message", output="private message")
        events = pet_dir(self.root) / "events"
        path, = events.iterdir()
        item = json.loads(path.read_bytes())
        self.assertEqual([item[k] for k in ("model", "session_id", "run_id")],
                         ["OPENAI/GPT-5", "s.A-1", "Req:42"])
        self.assertNotIn(b"private message", path.read_bytes())
        for key in ("run_id", "session_id"):
            for value in ("a" * 129, "s\n", "\x1bs", ["private message"], "user says something"):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    append_event(self.root, **args, **{key: value})
        self.assertEqual(list(events.iterdir()), [path])
        append_event(self.root, **args, model="gpt-5\nprivate text")
        other, = set(events.iterdir()) - {path}
        self.assertNotIn("model", json.loads(other.read_bytes()))
