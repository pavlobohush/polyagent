"""CliAnalyzer: команда claude -p, разбор structured_output, ошибки авторизации и лимитов."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.news import analyze as an  # noqa: E402
from polyagent.news.fetch import NewsItem  # noqa: E402

GOOD = {"summary_ru": "ФРС снизила ставку на 25 б.п.", "category": "fed", "event_type": "official_release", "is_new_information": True,
        "importance": 5, "entities": ["Fed"], "btc_direction": "up", "btc_confidence": "medium", "horizon": "hours",
        "already_priced": "medium", "polymarket_relevance": 3, "market_hints": ["Fed decreases interest rates by 25 bps after December meeting?"],
        "reasoning": "Решение регулятора."}


def item():
    return NewsItem(id="x1", source="fed_press", tier=1, title="Fed cuts rates by 25 bps", summary="FOMC statement", url="https://x",
                    published=1_800_000_000.0, first_seen=1_800_000_000.0, fresh=True)


def fake_run(stdout: str, code: int = 0, stderr: str = ""):
    def _run(cmd, **kw):
        _run.cmd, _run.kw = cmd, kw
        return subprocess.CompletedProcess(cmd, code, stdout=stdout, stderr=stderr)
    return _run


class CliAnalyzerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "test-token"})
        self.env.start()
        self.cli = an.CliAnalyzer(model="claude-sonnet-5-5", binary=sys.executable, workdir=self.tmp)

    def tearDown(self):
        self.env.stop()

    def test_command_shape(self):
        cmd = self.cli.command()
        self.assertEqual(cmd[0], sys.executable)
        for flag in ("-p", "--system-prompt", "--output-format", "--json-schema", "--tools", "--max-turns", "--no-session-persistence", "--model", "--effort"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-sonnet-5-5")
        self.assertIn("summary_ru", json.loads(cmd[cmd.index("--json-schema") + 1])["properties"])
        self.assertEqual(self.cli.env["CLAUDE_CONFIG_DIR"], str(Path(self.tmp) / "config"))

    def test_parses_structured_output(self):
        out = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "ok", "structured_output": GOOD,
                          "total_cost_usd": 0.0012, "usage": {"input_tokens": 1500, "output_tokens": 180, "cache_read_input_tokens": 1200}})
        run = fake_run(out)
        with mock.patch.object(an.subprocess, "run", run):
            a, meta = self.cli.analyze(item(), ["fed"])
        self.assertEqual((a.category, a.importance), ("fed", 5))
        self.assertEqual(meta["usage"], {"in": 1500, "out": 180, "cache_read": 1200, "cache_write": 0})
        self.assertEqual(meta["backend"], "cli")
        self.assertIn("Fed cuts rates", run.kw["input"])                      # текст новости идёт через stdin
        self.assertEqual(run.kw["cwd"], self.cli.workdir)

    def test_no_structured_output_means_none(self):
        with mock.patch.object(an.subprocess, "run", fake_run(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "declined"}))):
            a, meta = self.cli.analyze(item(), [])
        self.assertIsNone(a)

    def test_auth_error_disables(self):
        with mock.patch.object(an.subprocess, "run", fake_run(json.dumps({"is_error": True, "result": "Not logged in · Please run /login"}), code=1)):
            with self.assertRaises(an.AnalyzerUnavailable):
                self.cli.analyze(item(), [])

    def test_rate_limit(self):
        with mock.patch.object(an.subprocess, "run", fake_run(json.dumps({"is_error": True, "result": "You've hit your usage limit, resets at 14:00"}), code=1)):
            with self.assertRaises(an.CliRateLimited):
                self.cli.analyze(item(), [])

    def test_other_error(self):
        with mock.patch.object(an.subprocess, "run", fake_run("", code=2, stderr="boom")):
            with self.assertRaises(an.CliError):
                self.cli.analyze(item(), [])

    def test_requires_token(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
            os.environ.pop("ANTHROPIC_API_KEY", None)
            with self.assertRaises(an.AnalyzerUnavailable):
                an.CliAnalyzer(binary=sys.executable, workdir=self.tmp)


if __name__ == "__main__":
    unittest.main()
