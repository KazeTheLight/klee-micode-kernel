import copy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import stock_ci as ci


def graph_fixture():
    query = ET.Element("query")
    kernel = ET.SubElement(query, "rule", name=ci.TARGETS["compile"], **{"class": "_kernel_build"})
    ET.SubElement(kernel, "label", name="config", value=ci.TARGETS["config"])
    outputs = ET.SubElement(kernel, "list", name="outs")
    for name in ci.EXPORT_FILES:
        ET.SubElement(outputs, "string", value="kernel_aarch64/" + name)
    config = ET.SubElement(query, "rule", name=ci.TARGETS["config"], **{"class": "kernel_config"})
    env_label = ci.TARGETS["compile"] + "_env"
    ET.SubElement(config, "label", name="env", value=env_label)
    env = ET.SubElement(query, "rule", name=env_label, **{"class": "kernel_env"})
    goals = ET.SubElement(env, "list", name="make_goals")
    for goal in ci.MAKE_GOALS:
        ET.SubElement(goals, "string", value=goal)
    return query


def operation_fixtures(root, evidence):
    return {
        "policy": lambda: ci.policy(root, evidence),
        "bootstrap": lambda: ci.bootstrap(root, evidence),
        "sync": lambda: ci.sync(root, evidence),
        "preflight": lambda: ci.preflight(root, evidence),
        "query": lambda: ci.query(root, evidence),
        "config": lambda: ci.build(root, evidence, "config"),
        "compile": lambda: ci.build(root, evidence, "compile"),
        "export": lambda: ci.export(root, evidence),
    }


class InputTests(unittest.TestCase):
    def setUp(self):
        self.lock = ci.load_json(ci.LOCK_PATH)
        self.manifest = ci.MANIFEST_PATH.read_bytes()

    def test_manifest_matches_lock(self):
        projects = ci.validate_inputs(self.lock, self.manifest)
        self.assertEqual(len(projects), 29)
        self.assertEqual(len(self.lock["aosp_project_inventory"]), 36)
        for path, revision in ci.EXPECTED_PINS.items():
            self.assertEqual(projects[path]["revision"], revision)

    def test_moving_revision_rejected(self):
        self.lock["projects"][0]["revision"] = "main"
        with self.assertRaisesRegex(ValueError, "unpinned"):
            ci.validate_inputs(self.lock, self.manifest)

    def test_manifest_bytes_cannot_drift(self):
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            ci.validate_inputs(self.lock, self.manifest + b"\n")

    def test_exact_micode_pins_required(self):
        self.lock["projects"][2]["revision"] = "a" * 40
        with self.assertRaisesRegex(ValueError, "Critical source"):
            ci.validate_inputs(self.lock, self.manifest)

    def test_distribution_target_not_authorized(self):
        self.lock["targets"]["compile"] += "_dist"
        with self.assertRaisesRegex(ValueError, "Only common"):
            ci.validate_inputs(self.lock, self.manifest)

    def test_repo_serialization_order_is_semantic(self):
        manifest = ET.fromstring(self.manifest)
        projects = manifest.findall("project")
        for project in projects:
            manifest.remove(project)
        for project in sorted(projects, key=lambda item: item.attrib["name"]):
            manifest.append(project)
        ci.check_resolved(self.lock, ET.tostring(manifest))

    def test_changed_resolved_revision_rejected(self):
        manifest = ET.fromstring(self.manifest)
        manifest.find("project").set("revision", "a" * 40)
        with self.assertRaisesRegex(ValueError, "Resolved manifest"):
            ci.check_resolved(self.lock, ET.tostring(manifest))

    def test_duplicate_link_destination_rejected(self):
        links = self.lock["links"] + [self.lock["links"][0]]
        with self.assertRaisesRegex(ValueError, "Duplicate or conflicting"):
            ci.canonical_links(links)

    def test_conflicting_link_destination_rejected(self):
        links = copy.deepcopy(self.lock["links"])
        links[1]["dest"] = links[0]["dest"]
        with self.assertRaisesRegex(ValueError, "Duplicate or conflicting"):
            ci.canonical_links(links)

    def test_paths_cannot_escape(self):
        for value in ("../outside", "/absolute", "C:/absolute", "a/../b", "a\\b", "a//b", "."):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ci.safe_relative(value)

    def test_external_image_packaging_project_excluded(self):
        paths = {item["path"] for item in self.lock["projects"]}
        self.assertNotIn("tools/mkbootimg", paths)
        self.assertNotIn("kernel/tests", paths)


class GraphTests(unittest.TestCase):
    def test_pinned_rule_shape_validated(self):
        ci.validate_graph(ET.tostring(graph_fixture()))

    def test_goals_required_on_environment_not_kernel(self):
        graph = graph_fixture()
        env = graph.findall("rule")[2]
        goals = env.find("list")
        env.remove(goals)
        graph.findall("rule")[0].append(goals)
        with self.assertRaisesRegex(ValueError, "make goals"):
            ci.validate_graph(ET.tostring(graph))

    def test_relationship_mismatch_rejected(self):
        graph = graph_fixture()
        graph.find("rule/label").set("value", "//common:other_config")
        with self.assertRaisesRegex(ValueError, "relationship"):
            ci.validate_graph(ET.tostring(graph))

    def test_added_make_goal_rejected(self):
        graph = graph_fixture()
        ET.SubElement(graph.findall("rule")[2].find("list"), "string", value="dtbs")
        with self.assertRaisesRegex(ValueError, "make goals"):
            ci.validate_graph(ET.tostring(graph))

    def test_protected_outputs_rejected_without_creating_them(self):
        for name in ("board.dtb", "board.dtbo", "vbmeta.img", "vbmeta_system.img", "boot.img",
                     "drivers/of/empty_root.dtb", "drivers/of/empty_root.dtb.S", "drivers/of/empty_root.dtb.o"):
            graph = graph_fixture()
            ET.SubElement(graph.find("rule/list"), "string", value="kernel_aarch64/" + name)
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Forbidden image"):
                ci.validate_graph(ET.tostring(graph))

    def test_duplicate_or_missing_rule_rejected(self):
        graph = graph_fixture()
        graph.append(copy.deepcopy(graph.find("rule")))
        with self.assertRaisesRegex(ValueError, "Duplicate rule"):
            ci.validate_graph(ET.tostring(graph))
        graph = graph_fixture()
        graph.remove(graph.findall("rule")[2])
        with self.assertRaisesRegex(ValueError, "absent"):
            ci.validate_graph(ET.tostring(graph))


class BuildSafetyTests(unittest.TestCase):
    def test_approved_policy_records_internal_only_exception_without_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": ci.REPOSITORY,
                   "RUNNER_TEMP": str(root)}
            with patch.dict(os.environ, env, clear=True), patch.object(ci.platform, "system", return_value="Linux"), \
                 patch.object(ci, "CHECKOUT", root), patch.object(sys, "argv", ["stock_ci.py", "policy"]), \
                 patch.object(ci.subprocess, "Popen") as popen, \
                 patch.object(ci.subprocess, "run") as run, patch.object(ci, "urlopen") as network:
                ci.main()
            approved = ci.load_json(root / "ci-evidence/approved-build-policy.json")
            self.assertEqual(approved, ci.APPROVED_POLICY)
            self.assertEqual(approved["internal_dtb_exception"]["path"], "drivers/of/empty_root.dtb")
            self.assertFalse(approved["internal_dtb_exception"]["replace_device_dtb"])
            self.assertFalse(approved["internal_dtb_exception"]["export_separately"])
            self.assertEqual(approved["device_operations"], "none")
            self.assertEqual(ci.load_json(root / "ci-evidence/policy.json")["status"], "success")
            popen.assert_not_called()
            run.assert_not_called()
            network.assert_not_called()

    def test_missing_policy_blocks_all_kernel_cli_operations_before_subprocess(self):
        for command in ("policy", "bootstrap", "sync", "preflight", "query", "config", "compile", "export"):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                env = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": ci.REPOSITORY,
                       "RUNNER_TEMP": str(root / "runner-temp")}
                with patch.dict(os.environ, {"KERNEL_ROOT": str(root / "conflicting-inherited-workspace")}):
                    self.assertNotEqual(Path(os.environ["KERNEL_ROOT"]).parent, Path(env["RUNNER_TEMP"]))
                    with patch.dict(os.environ, env, clear=True), \
                         patch.object(ci.platform, "system", return_value="Linux"), \
                         patch.object(ci, "CHECKOUT", root), patch.object(sys, "argv", ["stock_ci.py", command]), \
                         patch.object(ci, "POLICY_PATH", root / "missing-policy.json"), \
                         patch.object(ci.subprocess, "Popen") as popen, \
                         patch.object(ci.subprocess, "run") as run, patch.object(ci, "urlopen") as network:
                        with self.assertRaisesRegex(PermissionError, "Build policy"):
                            ci.main()
                        popen.assert_not_called()
                        run.assert_not_called()
                        network.assert_not_called()
                        self.assertEqual(ci.load_json(root / f"ci-evidence/{command}.json")["status"], "failed")

    def test_direct_operations_require_valid_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            root = checkout / "runner-temp/micode-common"
            evidence = checkout / "ci-evidence"
            env = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": ci.REPOSITORY,
                   "RUNNER_TEMP": str(checkout / "runner-temp")}
            with patch.dict(os.environ, env, clear=True), patch.object(ci.platform, "system", return_value="Linux"), \
                 patch.object(ci, "CHECKOUT", checkout), \
                 patch.object(ci, "POLICY_PATH", checkout / "missing-policy.json"), \
                 patch.object(ci, "run_logged") as runner, patch.object(ci, "fetch_launcher") as fetch:
                for name, operation in operation_fixtures(root, evidence).items():
                    with self.subTest(name=name), self.assertRaises(PermissionError):
                        operation()
                runner.assert_not_called()
                fetch.assert_not_called()
                self.assertFalse(root.exists())
                self.assertFalse(evidence.exists())

    def test_approved_policy_direct_operations_reject_invalid_context_before_side_effects(self):
        for case in ("local-host", "wrong-repository", "environment-root-outside", "supplied-root-outside",
                     "supplied-root-differs", "supplied-evidence-outside"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                checkout = Path(directory)
                temp = checkout / "runner-temp"
                root = temp / "micode-common"
                evidence = checkout / "ci-evidence"
                env = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": ci.REPOSITORY, "RUNNER_TEMP": str(temp)}
                if case == "local-host":
                    env["GITHUB_ACTIONS"] = "false"
                elif case == "wrong-repository":
                    env["GITHUB_REPOSITORY"] = "other/repository"
                elif case == "environment-root-outside":
                    env["KERNEL_ROOT"] = str(checkout / "outside-runner-temp")
                elif case == "supplied-root-outside":
                    root = checkout / "outside-runner-temp"
                elif case == "supplied-root-differs":
                    root = temp / "unexpected-workspace"
                elif case == "supplied-evidence-outside":
                    evidence = checkout / "unexpected-evidence"
                with patch.dict(os.environ, env, clear=True), patch.object(ci.platform, "system", return_value="Linux"), \
                     patch.object(ci, "CHECKOUT", checkout), patch.object(ci, "run_logged") as runner, \
                     patch.object(ci, "fetch_launcher") as fetch, patch.object(ci, "git") as git, \
                     patch.object(ci, "write_json") as writer, patch.object(ci, "urlopen") as network, \
                     patch.object(ci.subprocess, "Popen") as popen, patch.object(ci.subprocess, "run") as run:
                    for name, operation in operation_fixtures(root, evidence).items():
                        with self.subTest(name=name), self.assertRaises(ValueError):
                            operation()
                    for mocked in (runner, fetch, git, writer, network, popen, run):
                        mocked.assert_not_called()
                    self.assertFalse(root.exists())
                    self.assertFalse(evidence.exists())

    def test_invalid_inputs_are_recorded_for_invoked_cli_operations(self):
        for command in ("policy", "bootstrap", "sync", "preflight", "query", "config", "compile", "export"):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                env = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": ci.REPOSITORY,
                       "RUNNER_TEMP": str(root / "runner-temp"), "GITHUB_STEP_SUMMARY": ""}
                with patch.dict(os.environ, env, clear=True), patch.object(ci.platform, "system", return_value="Linux"), \
                     patch.object(ci, "CHECKOUT", root), patch.object(sys, "argv", ["stock_ci.py", command]), \
                     patch.object(ci, "LOCK_PATH", root / "missing-lock.json"), \
                     patch.object(ci.subprocess, "Popen") as popen, \
                     patch.object(ci.subprocess, "run") as run, patch.object(ci, "urlopen") as network:
                    with self.assertRaises(FileNotFoundError):
                        ci.main()
                    with patch.object(sys, "argv", ["stock_ci.py", "diagnostics"]):
                        ci.main()
                    popen.assert_not_called()
                    run.assert_not_called()
                    network.assert_not_called()
                record = ci.load_json(root / f"ci-evidence/{command}.json")
                self.assertEqual(record["status"], "failed")
                self.assertIn("missing-lock.json", record["error"])
                self.assertEqual(ci.load_json(root / "ci-evidence/milestones.json")[command], "failed")

    def test_policy_cannot_authorize_device_changes_or_separate_dtb_export(self):
        changes = [
            ("internal_dtb_exception", {**ci.APPROVED_POLICY["internal_dtb_exception"], "path": "board.dtb"}),
            ("internal_dtb_exception", {**ci.APPROVED_POLICY["internal_dtb_exception"], "export_separately": True}),
            ("internal_dtb_exception", {**ci.APPROVED_POLICY["internal_dtb_exception"], "replace_device_dtb": True}),
            ("device_dtb_dtbo", "allowed"), ("vbmeta_all_variants", "allowed"),
            ("distribution", True),
            ("image_packaging", not ci.APPROVED_POLICY["image_packaging"]),
            ("device_operations", "flash"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            for name, value in changes:
                policy = copy.deepcopy(ci.APPROVED_POLICY)
                policy[name] = value
                ci.write_json(path, policy)
                with self.subTest(name=name, value=value), patch.object(ci, "POLICY_PATH", path), \
                     patch.dict(os.environ, {"ALLOW_DTB": "true", "SKIP_POLICY": "true"}):
                    with self.assertRaisesRegex(PermissionError, "approved internal"):
                        ci.enforce_build_policy()

    def test_malformed_policy_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            path.write_text("not-json", encoding="utf-8")
            with patch.object(ci, "POLICY_PATH", path):
                with self.assertRaisesRegex(PermissionError, "missing or invalid"):
                    ci.enforce_build_policy()

    def test_policy_json_types_cannot_be_substituted(self):
        changes = [("schema", True), ("schema", 1.0), ("distribution", 0), ("image_packaging", 0.0)]
        changes += [("internal_dtb_exception", {**ci.APPROVED_POLICY["internal_dtb_exception"], name: value})
                    for name in ("export_separately", "replace_device_dtb") for value in (0, 0.0)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            for name, value in changes:
                policy = copy.deepcopy(ci.APPROVED_POLICY)
                policy[name] = value
                ci.write_json(path, policy)
                with self.subTest(name=name, value=value), patch.object(ci, "POLICY_PATH", path):
                    with self.assertRaisesRegex(PermissionError, "approved internal"):
                        ci.enforce_build_policy()

    def test_policy_rejects_broader_targets_goals_and_exports(self):
        for name, value in (("TARGETS", {**ci.TARGETS, "compile": "//common:kernel_aarch64_dist"}),
                            ("MAKE_GOALS", ci.MAKE_GOALS + ["dtbs"]),
                            ("EXPORT_FILES", ci.EXPORT_FILES + ("drivers/of/empty_root.dtb",))):
            with self.subTest(name=name), patch.object(ci, name, value):
                with self.assertRaisesRegex(PermissionError, "Build policy"):
                    ci.enforce_build_policy()

    def test_policy_requires_original_pinned_micode_inputs(self):
        lock = ci.load_json(ci.LOCK_PATH)
        lock["projects"][2]["revision"] = "a" * 40
        with patch.object(ci, "load_json", side_effect=[copy.deepcopy(ci.APPROVED_POLICY), lock]):
            with self.assertRaisesRegex(ValueError, "Critical source"):
                ci.enforce_build_policy()

    def test_build_args_keep_scope_and_exit_status_safe_wrapper(self):
        args = ci.bazel_args("compile", PurePosixPath("/ci/resolved.xml"))
        self.assertEqual(args[-1], "//common:kernel_aarch64")
        self.assertIn("--repo_manifest=/ci/resolved.xml", args)
        self.assertIn("--config=stamp", args)
        self.assertIn("--noenable_bzlmod", args)
        self.assertIn(f"--jobs={ci.JOBS}", args)
        self.assertIn(f"--make_jobs={ci.JOBS}", args)
        self.assertNotIn("--strip_execroot", args)
        with self.assertRaises(ValueError):
            ci.bazel_args("distribution", Path("/ci/resolved.xml"))

    def test_local_kernel_operations_rejected(self):
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "false"}):
            with self.assertRaisesRegex(ValueError, "only in GitHub Actions"):
                ci.ci_paths()

    def test_diagnostics_survives_invalid_inputs_and_no_kernel_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": ci.REPOSITORY,
                   "RUNNER_TEMP": str(root)}
            with patch.dict(os.environ, env, clear=True), \
                 patch.object(ci.platform, "system", return_value="Linux"), \
                 patch.object(ci, "CHECKOUT", root), patch.object(ci, "LOCK_PATH", root / "missing-lock"), \
                 patch.object(sys, "argv", ["stock_ci.py", "diagnostics"]):
                ci.main()
            self.assertTrue((root / "ci-evidence/summary.md").is_file())

    def test_summary_distinguishes_loading_and_graph_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ci.write_json(root / "package-loading.json", {"status": "success"})
            ci.write_json(root / "query.json", {"status": "failed", "error": "graph mismatch"})
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}):
                ci.diagnostics(root / "kernel-not-created", root)
            result = ci.load_json(root / "milestones.json")
            self.assertEqual(result["query"], "failed")
            self.assertEqual(result["package-loading"], "success")
            summary = (root / "summary.md").read_text(encoding="utf-8")
            self.assertIn("internal drivers/of/empty_root.dtb", summary)
            self.assertIn("no partition writes are authorized", summary)
            self.assertNotIn("Policy blocker", summary)

    def test_subprocess_failure_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = subprocess.CompletedProcess(["fake"], 7, stdout=b"synthetic failure\n")
            with patch.object(ci.subprocess, "run", return_value=result):
                with self.assertRaises(subprocess.CalledProcessError) as caught:
                    ci.run_logged(root, root, "failed", ["fake"], capture=True)
            self.assertEqual(caught.exception.returncode, 7)
            self.assertEqual(ci.load_json(root / "failed.json")["returncode"], 7)


class ArtifactTests(unittest.TestCase):
    def test_only_explicit_files_exported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            (source / "Image").write_bytes(b"synthetic-image-fixture")
            (source / "not-exported.txt").write_text("not in allowlist")
            records = ci.collect_files(source, root / "output", ["Image"])
            self.assertEqual([item["path"] for item in records], ["Image"])
            self.assertEqual({path.name for path in (root / "output").iterdir()}, {"Image"})
            self.assertEqual(records[0]["sha256"], hashlib.sha256(b"synthetic-image-fixture").hexdigest())

    def test_forbidden_and_private_key_names_rejected_without_writing_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("board.dtb", "board.dtbo", "vbmeta.img", "signing_key.pem", "../Image",
                         "drivers/of/empty_root.dtb", "drivers/of/empty_root.dtb.S", "drivers/of/empty_root.dtb.o"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    ci.collect_files(root, root / "output", [name])
            self.assertFalse((root / "output").exists())

    def test_missing_file_and_overwrite_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(ValueError, "Missing"):
                ci.collect_files(root, root / "output", ["Image"])
            with self.assertRaises(FileExistsError):
                ci.collect_files(root, root, ["Image"])


class WorkflowTests(unittest.TestCase):
    def test_policy_gate_precedes_mutating_ci_steps(self):
        workflow = (ci.CHECKOUT / ".github/workflows/micode-common.yml").read_text()
        self.assertLess(workflow.index("stock_ci.py policy"), workflow.index("apt-get update"))
        self.assertLess(workflow.index("stock_ci.py policy"), workflow.index("stock_ci.py bootstrap"))
        self.assertIn("workflow_dispatch:", workflow)
        self.assertNotIn("\n  push:", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertIn("contents: read", workflow)
        self.assertNotIn("contents: write", workflow)
        self.assertNotIn("stock_ci.py dist", workflow)


if __name__ == "__main__":
    unittest.main()
