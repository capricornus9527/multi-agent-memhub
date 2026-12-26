"""在隔离数据根按确定的时钟重放跨平台、会话与回合活动。"""
import json
import os
from pathlib import Path
import unittest

from addons.pet.collectors import collect_snapshot
from addons.pet.protocol import append_event, pet_dir, read_state_readonly, set_enabled, update_config
from tests.common import isolated


NOW = 1_600_000_000


class CharacterLeaseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        set_enabled(self.root, True)
        update_config(self.root, {"permissions": {"sample": True, "sessions": True,
                                                  "session_sources": ["codex"]}})
        marker = pet_dir(self.root) / "enabled"
        os.utime(marker, (NOW - 10, NOW - 10))

    def emit(self, when, platform="workbuddy", session="s1", run="r1",
             state="working", model="DeepSeek-V3", ttl=120):
        fields = dict(platform=platform, model=model, session_id=session, state=state,
                      created_at=NOW + when, ttl_sec=ttl)
        if run is not None:
            fields["run_id"] = run
        self.assertTrue(append_event(self.root, fields))

    def sample(self, when, processes=("workbuddy", "qoder-cn"), sessions=False):
        return collect_snapshot(self.root, process_probe=lambda: processes, sessions_dir=sessions,
                                quota_probe=False, now=NOW + when)["characters"]

    def test_concurrent_platforms_primary_and_sequential_reuse(self):
        self.emit(0)
        self.emit(1, platform="qoder-cn")
        pet, = self.sample(2)
        self.assertEqual((pet["id"], pet["name"], pet["pack_id"]), ("deepseek", "DeepSeek 娘", "deepseek"))
        self.assertEqual((pet["active_task_count"], pet["primary_platform"]), (2, "qoder-cn"))
        sources = {s["platform"]: s for s in pet["sources"]}
        self.assertEqual(set(sources), {"qoder-cn", "workbuddy"})
        for source in sources.values():
            self.assertEqual((source["active_tasks"], source["quota"]), (1, None))
            run, = source["runs"]
            self.assertEqual((run["session_id"], run["run_id"]), ("s1", "r1"))
        self.emit(3, platform="qoder-cn", state="done")
        pet, = self.sample(4)
        self.assertEqual((pet["state"], pet["primary_platform"], pet["active_task_count"]),
                         ("working", "workbuddy", 1))
        self.emit(5, state="done")
        pet, = self.sample(6)
        self.assertEqual((pet["active_task_count"], pet["primary_platform"]), (0, "workbuddy"))
        self.emit(7, platform="qoder-cn", session="next")
        pet, = self.sample(8)
        self.assertEqual((pet["id"], pet["active_task_count"], pet["primary_platform"]),
                         ("deepseek", 1, "qoder-cn"))

    def test_terminal_releases_exact_run_or_scoped_session_and_cannot_resurrect(self):
        self.emit(0, run="a", ttl=900)
        self.emit(1, run="b", ttl=900)
        self.emit(2, session="s2", run="a", ttl=900)
        self.emit(3, run="a", state="error", ttl=1)
        pet, = self.sample(5)
        self.assertEqual((pet["state"], pet["active_task_count"]), ("working", 2))
        self.emit(6, run=None, state="done", ttl=1)
        pet, = self.sample(8)
        self.assertEqual((pet["state"], pet["active_task_count"]), ("working", 1))
        source, = pet["sources"]
        self.assertEqual([(r["session_id"], r["run_id"]) for r in source["runs"]], [("s2", "a")])
        self.assertEqual(self.sample(9)[0]["active_task_count"], 1)

    def test_summon_timeout_unmapped_events_and_new_activity(self):
        self.assertEqual(self.sample(0), [])
        for index, model in enumerate(("", "AuTo-preview", "router", "unknown")):
            self.emit(index, platform="antigravity", model=model)
        self.assertEqual(self.sample(4), [])
        self.emit(5, platform="antigravity", model="gemini-2.5-pro", ttl=1)
        self.emit(6, platform="antigravity", model="claude-sonnet-4")
        pets = {x["id"]: x for x in self.sample(6)}
        self.assertEqual(set(pets), {"gemini", "claude"})
        self.assertTrue(all(p["visible"] and p["state"] == "working" for p in pets.values()))
        self.emit(10, platform="antigravity", model="gemini-2.5-pro", state="done", ttl=1)
        self.assertTrue(next(p for p in self.sample(309) if p["id"] == "gemini")["visible"])
        self.assertFalse(next(p for p in self.sample(310) if p["id"] == "gemini")["visible"])
        self.emit(311, platform="antigravity", model="gemini-2.5-pro")
        self.assertTrue(next(p for p in self.sample(311) if p["id"] == "gemini")["visible"])

    def test_live_heartbeats_and_summoned_residency(self):
        self.emit(0, ttl=5)
        self.assertEqual(self.sample(150)[0]["active_task_count"], 1)
        self.emit(155, ttl=5)
        self.assertEqual(self.sample(275)[0]["active_task_count"], 1)
        self.assertEqual(self.sample(900)[0]["active_task_count"], 0)
        update_config(self.root, {"idle_hide_sec": 0})
        self.assertTrue(self.sample(90000)[0]["visible"])
        update_config(self.root, {"idle_hide_sec": 1, "summon_mode": "always"})
        self.assertTrue(self.sample(90001)[0]["visible"])

    def test_process_exit_releases_previous_lease_and_probe_failure_is_inconclusive(self):
        self.emit(0)
        self.assertEqual(self.sample(0)[0]["active_task_count"], 1)
        def unavailable():
            raise OSError("探针暂不可用")
        snapshot = collect_snapshot(self.root, now=NOW + 10, sessions_dir=False, process_probe=unavailable)
        self.assertEqual(snapshot["characters"][0]["active_task_count"], 1)
        self.assertEqual(self.sample(11, ())[0]["active_task_count"], 0)
        self.assertEqual(self.sample(12)[0]["active_task_count"], 0)
        self.emit(13)
        self.assertEqual(self.sample(13)[0]["active_task_count"], 1)

    def test_legacy_cached_snapshot_has_empty_characters_without_rewriting(self):
        path = pet_dir(self.root) / "state.json"
        raw = b'{"platforms":[],"interactions":[]}'
        path.write_bytes(raw)
        self.assertEqual(read_state_readonly(self.root)["characters"], [])
        self.assertEqual(path.read_bytes(), raw)

    def test_codex_model_survives_tail_rotation_and_finishes_from_matching_turn(self):
        folder = self.root / "sessions"
        folder.mkdir()
        path = folder / "rollout-current.jsonl"
        def write_event(stream, timestamp, **payload):
            row = dict(type="event_msg", timestamp=timestamp, payload=payload)
            stream.write(json.dumps(row) + "\n")
        with path.open("w", encoding="utf-8") as stream:
            write_event(stream, NOW, type="task_started", turn_id="r", model="gpt-5")
        self.assertEqual(self.sample(0, ("codex",), folder)[0]["active_task_count"], 1)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(type="response_item", content="x" * (260 * 1024))) + "\n")
            write_event(stream, NOW + 1, type="task_complete", turn_id="r")
        pet, = self.sample(2, ("codex",), folder)
        self.assertEqual((pet["state"], pet["active_task_count"]), ("done", 0))
        update_config(self.root, {"idle_hide_sec": 0})
        for index in range(8):
            other = folder / f"rollout-{index}.jsonl"
            other.write_bytes(b'{}\n')
            os.utime(other, (path.stat().st_mtime + index + 1,) * 2)
        pet, = self.sample(1000, ("codex",), folder)
        self.assertTrue(pet["visible"])
        self.assertEqual((pet["state"], pet["active_task_count"]), ("idle", 0))

    def test_codex_uses_matching_turn_context_and_preserves_concurrent_sessions(self):
        folder = self.root / "sessions"
        folder.mkdir()
        for index, (session, model) in enumerate((("s-one", "gpt-5"), ("s-two", "o3-mini"),
                                                   ("s-auto", "auto"), ("s-unknown", ""))):
            turn = "same-run"
            def row(kind, **fields):
                return dict(type=kind, timestamp=NOW + index, payload=fields)
            rows = [row("session_meta", id=session),
                    row("event_msg", type="task_started", turn_id=turn),
                    row("turn_context", model=model, turn_id=turn, instructions="PRIVATE-PROMPT"),
                    row("response_item", type="message", content="PRIVATE-OUTPUT")]
            path = folder / (session + ".jsonl")
            path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
            os.utime(path, (NOW + index, NOW + index))
        pet, = self.sample(4, ("codex",), folder)
        self.assertEqual((pet["id"], pet["state"], pet["active_task_count"]), ("gpt", "working", 2))
        source, = pet["sources"]
        self.assertEqual({r["session_id"] for r in source["runs"]}, {"s-one", "s-two"})
        self.assertNotIn("PRIVATE-", json.dumps(pet))
        with (folder / "s-two.jsonl").open("a", encoding="utf-8") as stream:
            stream.write("\n" + json.dumps(dict(type="event_msg", timestamp=NOW + 5,
                                              payload=dict(type="task_complete", turn_id="same-run"))))
        pet, = self.sample(6, ("codex",), folder)
        self.assertEqual((pet["state"], pet["active_task_count"]), ("working", 1))
