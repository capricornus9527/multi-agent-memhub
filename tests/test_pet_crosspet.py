"""CrossPet 端到端入口、隔离额度探针、社交剧场与交互播放器回归。"""
from contextlib import chdir
import json
import os
from pathlib import Path
import subprocess
import time
import unittest
from unittest.mock import Mock, patch

from addons.pet import collectors
from addons.pet.protocol import pet_dir, set_enabled, update_config
from tests.common import FLAGS, PYTHON, isolated
from tests.pet_crosspet_dialogue_cases import CrossPetDialogueTests
from tests.pet_crosspet_pack_cases import CrossPetPackTests
from tests.pet_crosspet_stage_cases import CrossPetStageTests
from tests.test_interfaces import request
from tests.test_pet_integration import pet_environment
from tests.test_web_and_platforms import WebCase


class CrossPetQuotaTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.now = 1_800_000_000
        set_enabled(self.root, True)

    def snapshot(self, **options):
        snapshot = collectors.collect_snapshot(self.root, process_probe=tuple, now=self.now, **options)
        return {card["id"]: card for card in snapshot["platforms"]}

    def test_rpc_sequence_whitelist_and_session_fallback(self):
        update_config(self.root, {"permissions": {"sample": True, "sessions": True, "session_sources": ["codex"]}})
        sessions = pet_dir(self.root) / "codex_sessions"
        sessions.mkdir()
        log = [{"type": "event_msg", "timestamp": self.now, "payload": {"type": "task_started"}},
               {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
                   "primary": {"used_percent": 70}}}}]
        (sessions / "example.jsonl").write_text("\n".join(map(json.dumps, log)), encoding="utf8")
        with patch.object(collectors, "_system_quota", side_effect=AssertionError("隔离根启动了系统探针")):
            self.assertEqual(self.snapshot()["codex"]["quota"], {"primary": {"used_percent": 70}})
            for probe in (Mock(side_effect=subprocess.TimeoutExpired("test", 3)), lambda: {"rateLimits": {}}):
                self.assertEqual(self.snapshot(quota_probe=probe)["codex"]["quota"]["primary"]["used_percent"], 70)
        result = {"accountId": "excluded", "rateLimits": {"primary": {"usedPercent": 99}},
                  "rateLimitsByLimitId": {"codex": {
                      "primary": {"usedPercent": 27, "windowDurationMins": 300, "resetsAt": self.now + 50},
                      "secondary": {"usedPercent": 100, "resetsAt": self.now}},
                      "extra": {"primary": {"usedPercent": 41}}}}
        script = self.root / "rpc.py"
        script.write_text("""
import json, sys
def receive():
    return json.loads(sys.stdin.readline())
first = receive()
assert first['method'] == 'initialize' and first['params']['clientInfo']['name']
print(json.dumps({'id': first['id'], 'result': {}}), flush=True)
assert receive() == {'method':'initialized'}
second = receive()
assert second['method'] == 'account/rateLimits/read'
print(json.dumps({'method':'unrelated/notification'}), flush=True)
print(json.dumps({'id':second['id'],'result':""" + repr(result) + """}), flush=True)
sys.stdin.readline()
""", encoding="utf8")
        with chdir(self.root), patch.dict(os.environ, pet_environment(self.root)):
            cards = self.snapshot(quota_probe=lambda: collectors._rpc_limits([PYTHON, *FLAGS, script]))
        self.assertEqual(cards["codex"]["quota"], {"primary": {
            "used_percent": 27, "window_minutes": 300, "resets_at": self.now + 50}})
        self.assertEqual(cards["codex"]["state"], "working")
        self.assertNotIn("excluded", json.dumps(cards))
        self.assertTrue(all(card["quota"] is None for key, card in cards.items() if key != "codex"))

    def test_unresponsive_child_is_reaped_before_deadline(self):
        with chdir(self.root), patch.dict(os.environ, pet_environment(self.root)):
            start = time.monotonic()
            self.assertIsNone(collectors._rpc_limits([PYTHON, *FLAGS, "-c", "import time;time.sleep(20)"], 0.25))
            self.assertLess(time.monotonic() - start, 3)


class CrossPetApiTests(WebCase):
    def test_http_zero_write_secret_and_interactions(self):
        self.start()
        folder = pet_dir(self.root)
        cast = ["gpt", "deepseek", "claude"]
        with patch.dict(os.environ, MEMHUB_PET_LLM_API_KEY=""):
            first = self.api("/api/pet")
            self.assertNotIn("stage_mode", first["config"])
            self.assertEqual(first["custom_bg_active"], {"day": False, "night": False, "desk": False})
            self.assertFalse(first["llm_status"]["enabled"])
            self.assertFalse(first["llm_status"]["has_api_key"])
            self.assertFalse(first["social_summary"]["characters"])
            trial = self.api("/api/pet", dict(action="dialogue", mode="llm", cast_ids=cast))
            self.assertEqual(trial["source"], "local")
            self.assertEqual(set(cast), {line["platform"] for line in trial["timeline"]})
            self.assertFalse(folder.exists())
            settings = {"base_url": "http://127.0.0.1:11434/v1", "model": "local"}
            key = "isolated-api-key-42"
            response = self.api("/api/pet", dict(action="llm_config", llm=settings, api_key=key))
            self.assertTrue(response["llm_status"]["has_api_key"])
            self.assertNotIn(key, json.dumps(response))
            self.assertNotIn(key, (folder / "config.json").read_text("utf8"))
            self.assertNotIn(key, json.dumps(self.api("/api/pet")))
            self.api("/api/pet", dict(action="config", config={"llm": {"api_key": key}}), status=400)
            self.api("/api/pet", dict(action="llm_config", llm=settings, clear_key=True))
            self.assertFalse(self.api("/api/pet")["llm_status"]["has_api_key"])
        set_enabled(self.root, True)
        self.api("/api/pet", dict(action="config", config={"stage_cast": cast}))
        self.api("/api/pet", dict(action="emit", platform="codex", state="done"))
        for script in ("shaken", "petted"):
            self.api("/api/pet", dict(action="interact", script=script, platform="codex"))
        scene = self.api("/api/pet", dict(action="dialogue", mode="local", trigger="done"))
        self.assertEqual(set(cast), {line["platform"] for line in scene["timeline"]})
        overview = self.api("/api/pet")
        self.assertEqual(overview["config"]["stage_cast"], cast)
        self.assertFalse(Path(overview["custom_bg_dir"]).exists())
        social = folder / "social.json"
        before = (social.stat().st_mtime_ns, social.read_bytes())
        summary = self.api("/api/pet")["social_summary"]
        self.assertEqual(summary["characters"]["codex"], dict(rounds=1, pats=1, shakes=1))
        self.assertEqual(before, (social.stat().st_mtime_ns, social.read_bytes()))
        for filename, marker in (("crosspet.js", b"MemHubCrossPetPlayer"), ("dialogue.js", b"MemHub")):
            status, _, body = request(self.server.url, target="/api/pet/" + filename, headers=self.auth)
            self.assertEqual(status, 200)
            self.assertIn(marker, body)
