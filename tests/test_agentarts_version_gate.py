import contextlib
import io
import json
import sys
import unittest
from unittest.mock import patch

from scripts import call_agentarts as cli


class RuntimeVersionGateTests(unittest.TestCase):
    def run_check(self, *options, version="0.26.9", **overrides):
        # Mock transport only. Exercise the real status schema, CLI and exit decision.
        runtime = dict(version=version, model_configured=True, workflow_backend="langgraph",
                       guided_learning=True, lab_relay=dict(supported=True, configured=True))
        runtime.update(overrides)
        out, err = io.StringIO(), io.StringIO()
        args = ["call_agentarts.py", "--url", "https://fixture.invalid", *options]
        client = cli.AgentArtsClient("https://fixture.invalid")
        with patch.object(sys, "argv", args), patch.object(cli, "load_env"), \
                patch.object(cli.AgentArtsClient, "from_environment", return_value=client), \
                patch.object(client, "invoke", return_value={"status": "ready", "runtime": runtime}) as invoke, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main()
            except SystemExit as ex:
                code = ex.code
        if code == 2:
            invoke.assert_not_called()
        else:
            request = {"operation": "runtime_status", "use_llm": False}
            if "--relay-url" in options:
                request["expected_relay_url"] = options[options.index("--relay-url") + 1]
            invoke.assert_called_once_with(request)
            self.assertEqual(json.loads(out.getvalue()), runtime)
        return code, err.getvalue()

    def test_ready_old_runtime_requires_explicit_gate(self):
        self.assertEqual(self.run_check("--check-runtime", version="0.25.0"), (0, ""))
        code, error = self.run_check("--check-runtime", "--expect-version", "0.26.9", version="0.25.0")
        self.assertEqual(code, 1)
        self.assertIn("0.26.9", error)
        self.assertIn("0.25.0", error)

    def test_match_is_exact_apart_from_v_prefix(self):
        self.assertEqual(self.run_check("--check-runtime", "--expect-version", "v0.26.9"), (0, ""))
        self.assertEqual(self.run_check("--check-runtime", "--expect-version", "0.26.9", version="v0.26.9"), (0, ""))
        for version in ("0.26.90", "0.26.9-rc1", ""):
            with self.subTest(version=version):
                self.assertEqual(self.run_check("--check-runtime", "--expect-version", "0.26.9", version=version)[0], 1)

    def test_matching_version_still_requires_ready_capabilities(self):
        for overrides in ({"model_configured": False}, {"workflow_backend": "local_rules"}, {"guided_learning": False}):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.run_check("--check-runtime", "--expect-version", "0.26.9", **overrides)[0], 1)

    def test_matching_version_still_requires_matching_requested_relay(self):
        args = ("--check-runtime", "--expect-version", "0.26.9", "--relay-url", "https://relay.invalid")
        for matches, code in ((False, 1), (True, 0)):
            self.assertEqual(self.run_check(*args, lab_relay=dict(supported=True, configured=True,
                                                                   matches_expected=matches))[0], code)

    def test_invalid_option_fails_before_invocation(self):
        for args in (("--expect-version", "0.26.9"), ("--check-runtime", "--expect-version", ""),
                     ("--check-runtime", "--expect-version", "v")):
            with self.subTest(args=args):
                self.assertEqual(self.run_check(*args)[0], 2)
