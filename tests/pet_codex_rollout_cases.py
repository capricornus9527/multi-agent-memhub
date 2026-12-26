"""Codex 长期打开的 rollout、分叉继承边界和冷启动模型恢复。"""
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from addons.pet import collectors
from tests.common import isolated
from tests.pet_provider_codex_agy_cases import grant_sampling


class CodexRolloutRecoveryTests(unittest.TestCase):
    now = 1_800_000_000

    def setUp(self):
        self.folder = Path(self.enterContext(isolated()))
        grant_sampling(self.folder)

    def write(self, name, rows):
        path = self.folder / f"rollout-{name}.jsonl"
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
        return path

    def event(self, at, kind, **fields):
        return dict(type="event_msg", timestamp=self.now + at, payload=dict(type=kind, **fields))

    def sample(self):
        return collectors.read_codex_sessions(self.folder, self.folder, self.now, self.now - 86400)

    def test_old_mtime_file_with_latest_real_event_beats_eight_newer_paths(self):
        for i in range(8):
            path = self.write(str(i), [dict(type="session_meta", payload=dict(id=f"s{i}")),
                                       self.event(-600, "task_complete", turn_id="other")])
            os.utime(path, (self.now - 500 + i,) * 2)
        path = self.write("active", [dict(type="session_meta", payload=dict(id="active")),
                                     self.event(-3, "task_started", turn_id="t", model="gpt-6.3-astra"),
                                     self.event(-1, "turn_aborted", turn_id="t")])
        os.utime(path, (self.now - 40000,) * 2)
        sample, rows = self.sample()
        row = next(r for r in rows if r["session_id"] == "active" and r["state"] == "idle")
        self.assertEqual((row["model"], row["created_at"], sample.task),
                         ("gpt-6.3-astra", self.now - 1, (self.now - 1, "idle")))

    def test_cold_tail_backfills_only_the_exact_turn(self):
        self.write("long", [dict(type="session_meta", payload=dict(id="s")),
                            self.event(-60, "task_started", turn_id="known"),
                            dict(type="turn_context", payload=dict(turn_id="known", model="gpt-6.3-astra")),
                            dict(type="turn_context", payload=dict(turn_id="auto", model="auto")),
                            dict(type="response_item", payload={"content": "x" * 120000}),
                            self.event(-3, "task_complete", turn_id="known"),
                            self.event(-2, "task_started", turn_id="unseen"),
                            self.event(-1, "task_complete", turn_id="auto")])
        with patch.object(collectors, "_SESSION_METADATA_WINDOW", 8192), \
                patch.object(collectors, "_SESSION_SCAN_LIMIT", 1024):
            sample, rows = self.sample()
        self.assertEqual({row["run_id"]: row["model"] for row in rows},
                         {"known": "gpt-6.3-astra", "unseen": None, "auto": "auto"})
        self.assertEqual(sample.turn_models, {("s", "known"): "gpt-6.3-astra", ("s", "auto"): "auto"})

    def test_fork_inherited_history_and_late_item_do_not_generate_runs(self):
        self.write("fork", [dict(type="session_meta", payload=dict(id="child", subagent_history_start_ordinal=5)),
                            dict(type="session_meta", payload=dict(id="parent")),
                            self.event(-6, "task_started", turn_id="copied", model="gpt-parent"),
                            self.event(-5, "token_count", rate_limits={"primary": {"used_percent": 1}}),
                            self.event(-4, "task_complete", turn_id="copied"),
                            self.event(-3, "task_started", turn_id="actual"),
                            dict(type="turn_context", payload=dict(turn_id="actual", model="gpt-child")),
                            self.event(-2, "item_completed", thread_id="child", turn_id="actual"),
                            self.event(-1, "turn_aborted", turn_id="actual"),
                            self.event(0, "item_completed", thread_id="child", turn_id="actual")])
        sample, rows = self.sample()
        self.assertEqual({(r["session_id"], r["run_id"], r["model"]) for r in rows},
                         {("child", "actual", "gpt-child")})
        self.assertEqual([(r["state"], r["created_at"] - self.now) for r in rows],
                         [("working", -3), ("working", -2), ("idle", -1)])
        self.assertIsNone(sample.quota)

    def test_giant_line_cannot_exhaust_head_and_tail_byte_budget(self):
        class MeasuredStream(io.BytesIO):
            consumed = 0

            def readline(self, size=-1):
                chunk = super().readline(size)
                self.consumed += len(chunk)
                return chunk

        window = 8192
        content = b'{}\n' + b'x' * (20 * window) + b'\n' + json.dumps(self.event(0, "task_complete")).encode()
        with patch.object(collectors, "_SESSION_METADATA_WINDOW", window), \
                patch.object(collectors, "_SESSION_SCAN_LIMIT", 1024):
            for first, expected in ((0, ["scan_gap", "task_complete"]), (400, [])):
                stream = MeasuredStream(content)
                rows = list(collectors._rollout_rows(stream, len(content), first, True))
                self.assertEqual([kind for _, kind, _, _ in rows], expected)
                self.assertLessEqual(stream.consumed, 2 * window + 1)
