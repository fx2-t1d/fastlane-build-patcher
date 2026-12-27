import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock


class BuildError(Exception):
    pass


class BaseController:
    def __init__(self, api, ref, runners):
        self.api = api
        self.ref = ref
        self.runners = runners
        self.active_run = None


stub = types.ModuleType("master_build")
stub.BuildError = BuildError
stub.Controller = BaseController
stub.FALLBACKS = (("macos-26", "26.6"),)
stub.ATTEMPTS_PER_RUNNER = 2
stub.safety_result = lambda phase, jobs, cancelled_for_queue=False: "retry"
stub.GitHub = mock.Mock()
spec = importlib.util.spec_from_file_location(
    "managed_controller_test_module", Path(__file__).with_name("managed_controller.py")
)
controller_module = importlib.util.module_from_spec(spec)
with mock.patch.dict(sys.modules, {"master_build": stub}):
    spec.loader.exec_module(controller_module)


class ManagedControllerTests(unittest.TestCase):
    def test_failed_local_mismatch_is_reported_even_when_hosted_succeeds(self):
        api = mock.Mock()
        api.dispatch.side_effect = [11, 12]
        controller = controller_module.Controller(
            api, "main", [("local", "17.0"), ("macos-26", "26.6")]
        )
        controller.monitor = mock.Mock(side_effect=["retry", "success"])
        controller.sleep = mock.Mock()
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary"
            with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/app",
                                             "GITHUB_STEP_SUMMARY": str(summary)}), \
                 mock.patch.object(controller_module, "report_local_xcode", return_value=["16.3"]):
                controller.run_phase("build")
            text = summary.read_text()
        self.assertIn("requested Xcode 17.0", text)
        self.assertIn("Mac used 16.3", text)
        self.assertIn("may be needed", text)
        self.assertEqual([call.args[2] for call in api.dispatch.call_args_list], ["local", "macos-26"])

    def test_signing_side_effects_are_not_retried_after_a_runner_starts(self):
        for phase in ("identifiers", "certificates"):
            with self.subTest(phase=phase), self.assertRaises(BuildError):
                controller_module.safety_result(phase, [{"runner_id": 1}], cancelled_for_queue=True)
            self.assertEqual(controller_module.safety_result(phase, [{"runner_id": None}], True), "retry")

    def test_local_validation_configuration_failure_with_mismatch_tries_hosted(self):
        api = mock.Mock()
        api.dispatch.side_effect = [11, 12]
        controller = controller_module.Controller(
            api, "main", [("local", "17.0"), ("macos-26", "26.6")]
        )
        controller.monitor = mock.Mock(side_effect=[
            BuildError("validate reported a configuration error; inspect worker 11."), "success"
        ])
        controller.sleep = mock.Mock()
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/app"}), \
             mock.patch.object(controller_module, "report_local_xcode", return_value=["16.3"]):
            controller.run_phase("validate")
        self.assertEqual([call.args[2] for call in api.dispatch.call_args_list], ["local", "macos-26"])

    def test_equivalent_xcode_versions_do_not_report_a_mismatch(self):
        self.assertTrue(controller_module.same_version("17", "17.0"))
        self.assertTrue(controller_module.same_version("17.0", "17.0.0"))
        self.assertFalse(controller_module.same_version("17.0", "16.3"))

    def test_reads_report_from_the_specific_completed_worker(self):
        def download(command, **_kwargs):
            folder = Path(command[command.index("--dir") + 1]) / "local-xcode-build"
            folder.mkdir()
            (folder / "local-xcode.json").write_text(json.dumps({"xcode": "16.3"}))
            self.assertIn("123", command)
            self.assertIn("owner/app", command)
            return types.SimpleNamespace(returncode=0)

        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/app"}), \
             mock.patch.object(controller_module.subprocess, "run", side_effect=download):
            self.assertEqual(controller_module.report_local_xcode(123), ["16.3"])

    def test_scheduled_build_has_no_local_runner_and_skips_optional_signing(self):
        env = {
            "INITIAL_XCODE": "27.0", "INITIAL_RUNNER": "local", "LOCAL_ALLOWED": "false",
            "DO_VALIDATE": "true", "DO_IDENTIFIERS": "false", "DO_CERTIFICATES": "false",
            "DO_BUILD": "true", "GH_TOKEN": "fake", "GITHUB_REPOSITORY": "owner/app",
            "BUILD_REF": "main",
        }
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(controller_module, "Controller") as controller, \
             mock.patch.object(controller_module.signal, "signal"):
            controller_module.main()
        self.assertNotIn(("local", "27.0"), controller.call_args.args[2])
        self.assertIn(("xcode-27", "27.0"), controller.call_args.args[2])
        self.assertEqual(controller.return_value.run_phase.call_args_list,
                         [mock.call("validate"), mock.call("build")])
