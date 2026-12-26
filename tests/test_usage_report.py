"""Tests for tools.usage_report, using small made-up logs."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from botbattery.adapters.claude_logs import project_log_dir
from tools import usage_report

SECRET = "TOP-SECRET-CONTENT"


def line(message_id, model="claude-sonnet-5-6", at="2026-12-24T10:00:00.000Z",
         read=0, write_5m=0, write_1h=0, fresh=0, output=0):
    """Return one assistant log line."""
    return json.dumps({
        "type": "assistant",
        "timestamp": at,
        "effort": "medium",
        "message": {
            "id": message_id,
            "model": model,
            "content": [{"type": "text", "text": SECRET},
                        {"type": "tool_use", "input": {"command": SECRET}}],
            "usage": {
                "input_tokens": fresh,
                "cache_read_input_tokens": read,
                "cache_creation_input_tokens": write_5m + write_1h,
                "cache_creation": {"ephemeral_5m_input_tokens": write_5m,
                                   "ephemeral_1h_input_tokens": write_1h},
                "output_tokens": output,
            },
        },
    })


class UsageReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.project = str(root / "my_project.x")
        environment = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(root / "config")})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        self.log_dir = project_log_dir(self.project)
        self.subagents = self.log_dir / "s1" / "subagents"
        self.subagents.mkdir(parents=True)
        self.write_main()

    def write_main(self, *lines, session="s1"):
        path = self.log_dir / f"{session}.jsonl"
        path.write_text("".join(f"{text}\n" for text in lines))
        return path

    def write_agent(self, name, *lines, description=None):
        (self.subagents / f"agent-{name}.jsonl").write_text("".join(f"{text}\n" for text in lines))
        if description:
            meta = {"agentType": "general-purpose", "description": description, "prompt": SECRET}
            (self.subagents / f"agent-{name}.meta.json").write_text(json.dumps(meta))

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = usage_report.main(["--project-dir", self.project, *args])
        return code, out.getvalue(), err.getvalue()

    def report(self, *args):
        code, out, err = self.run_cli("--json", *args)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_log_dir_replaces_punctuation(self):
        self.assertTrue(self.log_dir.name.endswith("-my-project-x"))

    def test_duplicate_ids_count_once_using_last_line(self):
        self.write_main(line("a", output=1), line("a", output=7))
        total = self.report()["total"]
        self.assertEqual((total["requests"], total["output"]), (1, 7))

    def test_truncated_and_odd_lines_are_counted(self):
        path = self.write_main(line("a", fresh=3), "[1]", json.dumps({"type": "user", "message": SECRET}),
                               line("x", model="<synthetic>", fresh=99))
        with path.open("ab") as log:
            log.write(line("b")[:40].encode())
        data = self.report()
        self.assertEqual(data["unreadable_lines"], 2)
        self.assertEqual((data["total"]["requests"], data["total"]["input"]), (1, 3))

    def test_missing_fields_are_zero(self):
        self.write_main(json.dumps({"type": "assistant", "message": {"id": "a", "model": "claude-opus-5-6"}}))
        row = self.report()["agents"][0]
        self.assertEqual((row["requests"], row["cost_usd"], row["first"], row["cache_hit_share"]),
                         (1, 0, None, None))

    def test_writes_without_split_are_five_minute(self):
        record = json.loads(line("a"))
        record["message"]["usage"] = {"cache_creation_input_tokens": 1_000_000}
        self.write_main(json.dumps(record))
        total = self.report()["total"]
        self.assertEqual((total["cache_write_5m"], total["cache_write_1h"]), (1_000_000, 0))
        self.assertAlmostEqual(total["cost_usd"], 2.50)

    def test_main_and_two_subagents(self):
        self.write_main(line("m", fresh=10))
        self.write_agent("1", line("a", at="2026-12-24T10:01:00Z", write_5m=100, output=5),
                         line("b", at="2026-12-24T10:02:00Z", read=100, fresh=100),
                         description="First job")
        self.write_agent("2", line("c", at="2026-12-24T10:03:00Z", fresh=1), description="Second job")
        data = self.report()
        self.assertEqual([r["label"] for r in data["agents"]], ["main", "First job", "Second job"])
        first = data["agents"][1]
        self.assertEqual((first["agent_type"], first["effort"], first["requests"]),
                         ("general-purpose", "medium", 2))
        self.assertEqual((first["first_input"], first["largest_input"]), (100, 200))
        self.assertAlmostEqual(first["cache_hit_share"], 1 / 3)
        self.assertEqual(data["total"]["requests"], 4)

    def test_missing_meta_file(self):
        self.write_agent("9", line("a"))
        row = self.report("--session", "s1")["agents"][0]
        self.assertEqual((row["label"], row["agent_type"]), ("agent-9", "?"))

    def test_one_row_per_model(self):
        self.write_main(line("a"), line("b", model="claude-opus-5-6-20261001"))
        self.assertEqual(len(self.report()["agents"]), 2)

    def test_haiku_price_depends_on_request_size(self):
        model = "claude-haiku-5-5-20261001"
        self.write_agent("1", line("a", model=model, fresh=100_000), description="at limit")
        self.write_agent("2", line("b", model=model, fresh=100_001), description="over limit")
        costs = {r["label"]: r["cost_usd"] for r in self.report()["agents"]}
        self.assertAlmostEqual(costs["at limit"], 0.01)
        self.assertAlmostEqual(costs["over limit"], 100_001 * 0.50 / 1_000_000)

    def test_five_minute_and_one_hour_prices(self):
        self.write_agent("1", line("a", write_5m=1_000_000), description="five")
        self.write_agent("2", line("b", write_1h=1_000_000), description="hour")
        costs = {r["label"]: r["cost_usd"] for r in self.report()["agents"]}
        self.assertEqual(costs, {"five": 2.50, "hour": 4.0})

    def test_unknown_model_has_no_cost(self):
        self.write_main(line("a", output=1_000_000))
        self.write_agent("1", line("b", model="other-model", output=5), description="mystery")
        data = self.report()
        self.assertIsNone(data["agents"][1]["cost_usd"])
        self.assertEqual((data["total"]["cost_usd"], data["total"]["cost_partial"]), (10.0, True))
        table = self.run_cli()[1]
        self.assertIn("?", table.splitlines()[2])
        self.assertIn("10.0000 partial", table)
        only = self.report("--match", "mystery")["total"]
        self.assertEqual((only["cost_usd"], only["cost_partial"]), (None, True))

    def test_exact_cost_of_all_token_kinds(self):
        kinds = {"fresh": 1_000, "read": 90_000, "write_5m": 20_000, "write_1h": 10_000, "output": 2_000}
        cases = {
            "opus": ("claude-opus-5-6", kinds, 0.242),
            "sonnet": ("claude-sonnet-5-6", kinds, 0.121),
            # 71,000 input tokens: the short-request prices.
            "short haiku": ("claude-haiku-5-5", {**kinds, "read": 40_000}, 0.006),
            # 121,000 input tokens, of which only 1,000 are uncached.
            "long haiku": ("claude-haiku-5-5", kinds, 0.0325),
        }
        for number, (label, (model, tokens, _)) in enumerate(cases.items()):
            self.write_agent(str(number), line(label, model=model, **tokens), description=label)
        costs = {r["label"]: r["cost_usd"] for r in self.report()["agents"]}
        for label, (_, _, expected) in cases.items():
            with self.subTest(label):
                self.assertAlmostEqual(costs[label], expected, places=10)

    def test_id_shared_by_main_and_subagent_counts_once(self):
        self.write_main(line("same", fresh=5))
        self.write_agent("1", line("same", fresh=5), line("own", fresh=2), description="fork")
        total = self.report()["total"]
        self.assertEqual((total["requests"], total["input"]), (2, 7))

    def test_main_is_listed_first_even_if_it_started_later(self):
        self.write_main(line("m", at="2026-12-24T12:00:00Z"))
        self.write_agent("1", line("a", at="2026-12-24T09:00:00Z"), description="earlier")
        self.assertEqual([r["label"] for r in self.report()["agents"]], ["main", "earlier"])

    def test_time_filter(self):
        self.write_main(line("a", at="2026-12-24T10:00:00Z", fresh=1),
                        line("b", at="2026-12-24T11:00:00Z", fresh=2),
                        line("c", at="2026-12-24T12:00:00Z", fresh=4))
        data = self.report("--since", "2026-12-24T11:00:00Z", "--until", "2026-12-24T12:00:00+00:00")
        self.assertEqual(data["total"]["input"], 2)
        self.assertEqual(data["agents"][0]["first_input"], 1)

    def test_match_ignores_case(self):
        self.write_main(line("m"))
        self.write_agent("1", line("a"), description="Build Quota Guard")
        data = self.report("--match", "quota guard")
        self.assertEqual([r["label"] for r in data["agents"]], ["Build Quota Guard"])
        code, out, err = self.run_cli("--match", "nothing here")
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)

    def test_session_choice(self):
        os.utime(self.write_main(line("a", fresh=1)), (1000, 1000))
        os.utime(self.write_main(line("b", fresh=2), session="s2"), (2000, 2000))
        self.assertEqual(self.report()["total"]["input"], 2)
        os.environ["CLAUDE_CODE_SESSION_ID"] = "s1"
        self.assertEqual(self.report()["total"]["input"], 1)
        self.assertEqual(self.report("--session", "s2")["total"]["input"], 2)

    def test_session_not_found(self):
        code, out, err = self.run_cli("--session", "nope")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("not found", err)

    def test_bad_argument(self):
        with self.assertRaises(SystemExit) as raised:
            self.run_cli("--since", "yesterday")
        self.assertEqual(raised.exception.code, 2)

    def test_log_content_never_appears(self):
        self.write_main(line("a"), json.dumps({"type": "user", "message": {"content": SECRET}}),
                        f'{{"broken": "{SECRET}')
        self.write_agent("1", line("b"), description="job")
        for args in ((), ("--json",), ("--match", "zzz")):
            code, out, err = self.run_cli(*args)
            self.assertNotIn(SECRET, out + err, (args, code))


if __name__ == "__main__":
    unittest.main()
