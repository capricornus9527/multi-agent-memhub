from dataclasses import replace
from hashlib import sha256
from itertools import permutations
import unittest

from memhub import skill_validation as validation
from memhub.models import HubError


FAMILY = "python.sqlite.concurrent-write"
ENV = {"python": "3.12", "platform": "windows"}
BODY = "仅在独立目录核验并发写入"


def cases(expected_body=BODY):
    return [validation.Sample("root-" + key, "task-" + key, FAMILY, ("source-" + key,),
                              sha256((expected_body + key).encode()).hexdigest() if key != "c" else None)
            for key in "abc"]


def execute(body, sample):
    if sample.task_id == "task-c":
        return validation.Rejection("不满足并发写入前提")
    return (body + sample.task_id[-1]).encode()


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.skill = dict(skill_id="local", revision="rev", task_family=FAMILY, generator="model-1",
                          scope="项目", environment=ENV, body=BODY, content_hash=sha256(BODY.encode()).hexdigest(),
                          risk="low", review_after=None,
                          sources=[dict(mid="origin", vuid="version", source_refs=["parent"])])
        self.skill["revision_digest"] = validation.revision_digest(self.skill)

    def replay(self, samples, **kw):
        return validation.replay_validation(self.skill, samples, environment=ENV, runner=execute, **kw)

    def test_replay_deterministic_and_out_of_family_not_executed(self):
        seen = []

        def run(body, sample):
            seen.append(sample.task_family)
            return execute(body, sample)

        stream = cases() + [replace(cases()[0], task_family=FAMILY + ".child")]
        first = validation.replay_validation(self.skill, stream, environment=ENV, runner=run)
        self.assertEqual(first, self.replay(stream))
        self.assertEqual(seen, [FAMILY] * 3)
        self.assertEqual((first["cross_family_checked"], first["cross_family_injections"]), (1, 0))
        self.assertEqual((first["pass_rate"], first["passes"], first["counterexamples"]), (1, 2, 1))
        self.assertTrue(first["eligible"])
        self.assertEqual(len(first["receipts"]), 3)

    def test_independent_roots_tasks_and_transitive_lineage(self):
        a, b, c = cases()
        for second in (replace(b, root_task_id=a.root_task_id),
                       replace(b, task_id=a.task_id, expected_digest=a.expected_digest),
                       replace(b, source_refs=a.source_refs), replace(b, source_refs=("parent",)),
                       replace(b, source_refs=("version",))):
            with self.subTest(second=second):
                report = self.replay([a, second, c])
                self.assertEqual(report["passes"], 1)
                self.assertFalse(report["eligible"])
        bridge = replace(a, source_refs=a.source_refs + b.source_refs)
        for stream in ([a, b, bridge, c], [bridge, b, a, c]):
            self.assertEqual(self.replay(stream)["passes"], 1)
        self.assertFalse(self.replay([a, b, replace(c, root_task_id=a.root_task_id)])["eligible"])
        self.assertFalse(self.replay([a, b])["eligible"])

    def test_self_signed_and_fabricated_verdicts_blocked(self):
        for issuer in ("model-1", "MODEL-1", "local.user", "local.gate", "other-model",
                       "local\u200b.runner", "local. runner"):
            with self.assertRaises(HubError):
                self.replay(cases(), issuer=issuer)
        self.skill["generator"] = "local.runner"
        self.skill["revision_digest"] = validation.revision_digest(self.skill)
        with self.assertRaises(HubError):
            self.replay(cases())
        self.skill["generator"] = "model-1"
        self.skill["revision_digest"] = validation.revision_digest(self.skill)
        with self.assertRaises(HubError):
            self.replay([{"issuer": "local.runner", "verdict": "pass"}])
        report = validation.replay_validation(self.skill, cases(), environment=ENV,
                                              runner=lambda *_: {"verdict": "pass"})
        self.assertEqual([r["verdict"] for r in report["receipts"]], ["fail"] * 3)

    def test_mixed_component_cannot_vote_as_negative_in_any_order(self):
        a, b, c = cases()
        d = replace(b, task_id="task-d", root_task_id="root-d", source_refs=("source-d",),
                    expected_digest=sha256((BODY + "d").encode()).hexdigest())
        for stream in permutations([replace(c, root_task_id=a.root_task_id), a, b, d]):
            report = self.replay(stream)
            self.assertEqual((report["passes"], report["counterexamples"], report["eligible"]), (3, 0, False))

    def test_preflight_validates_entire_stream(self):
        seen = []
        with self.assertRaises(HubError):
            validation.replay_validation(self.skill, iter([cases()[0], replace(cases()[1], source_refs=())]),
                                         environment=ENV, runner=lambda *args: seen.append(args))
        self.assertFalse(seen)

    def test_windows_source_aliases(self):
        a, b, c = cases()
        for alias in (r"Dir\FILE", "./dir/file", "dir/sub/../file"):
            stream = [replace(a, source_refs=("dir/file",)), replace(b, source_refs=(alias,)), c]
            self.assertEqual(self.replay(stream)["passes"], 1)

    def test_negative_misuse_and_duplicate_failure_cannot_be_hidden(self):
        a, b, c = cases()
        bad = replace(a, expected_digest="0" * 64)
        for stream in ([a, b, c, bad], [a, b, c, replace(a, expected_digest=None)]):
            report = self.replay(stream)
            self.assertFalse(report["eligible"])
            self.assertTrue(report["failures"])
            self.assertLess(report["pass_rate"], 1)

    def test_offline_tampering_rejected_before_execution(self):
        for change in (dict(body="伪造"), dict(generator="local\u200b.runner"), dict(scope="其他"),
                       dict(task_family="other"), dict(sources=[]), dict(generator="other")):
            with self.assertRaises(HubError):
                validation.replay_validation(self.skill | change, cases(), environment=ENV, runner=execute)
        self.skill.update(body="修改过的步骤", content_hash=sha256("修改过的步骤".encode()).hexdigest())
        with self.assertRaises(HubError):
            self.replay(cases())
        self.skill["revision_digest"] = validation.revision_digest(self.skill)
        self.assertEqual(self.replay(cases())["passes"], 0)
        self.assertEqual(self.replay(cases("修改过的步骤"))["passes"], 2)

    def test_missing_output_is_not_a_correct_refusal(self):
        report = validation.replay_validation(self.skill, cases(), environment=ENV, runner=lambda *_: None)
        self.assertEqual(report["counterexamples"], 0)
        self.assertEqual(len(report["failures"]), 3)
