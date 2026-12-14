# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Regression tests for evaluator FD management, XML error retries, scoring, and container lifecycle."""

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from programbench.cli.main import app
from programbench.container import ContainerEnvironment
from programbench.eval.eval import EvaluationResult, Evaluator, TestBranchError, TestResult
from programbench.eval.eval_batch import _evaluate_instance
from programbench.submission import score_instance
from programbench.submission import test_results_map as results_map
from programbench.verify import verify_tier0, verify_tier1

VALID_XML_B2 = """\
<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" errors="0" failures="0" skipped="0" tests="1">
    <testcase classname="eval" name="t2" time="0.01"/>
  </testsuite>
</testsuites>
"""


def _open_fd_count() -> int:
    fd_dir = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"
    return len(os.listdir(fd_dir))


class TestCopyFileFromContainerFdLeak:
    def test_does_not_leak_file_descriptors(self, monkeypatch):
        evaluator = Evaluator(tests_branches=["b1"])
        env = MagicMock()
        env.executable = "docker"
        env.container_id = "cid123"

        def fake_run(cmd, **_kwargs):
            # cmd = ["docker", "cp", "cid123:/workspace/eval/results.xml", host_tmp]
            Path(cmd[-1]).write_text("<testsuites/>")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr("programbench.eval.eval.subprocess.run", fake_run)

        before = _open_fd_count()
        for _ in range(25):
            content = evaluator._copy_file_from_container(
                env=env,
                log_buf=[],
                container_path="/workspace/eval/results.xml",
                step_name="results_read",
            )
            assert content == "<testsuites/>"
        after = _open_fd_count()
        assert after - before < 5, f"Leaked {after - before} file descriptors across 25 copies"


class TestEvaluateBranchXmlErrors:
    def test_xml_parse_error_retries_and_isolates_sibling_branches(self, monkeypatch):
        calls = {"b1": 0, "b2": 0}

        def fake_run_test_branch(self, branch, image, log_buf, *, serial_pytest=False):
            calls[branch] += 1
            if branch == "b1":
                return "<truncated"
            return VALID_XML_B2

        monkeypatch.setattr(Evaluator, "_run_test_branch", fake_run_test_branch)

        evaluator = Evaluator(
            tests_branches=["b1", "b2"],
            tests_by_branch={"b1": ["eval.t1"], "b2": ["eval.t2"]},
            branch_retries=1,
        )
        evaluator._evaluate_branch("b1", "img:tag")
        evaluator._evaluate_branch("b2", "img:tag")

        # b1 should be attempted twice (initial + 1 retry), recorded as branch error + not_run.
        assert calls["b1"] == 2
        assert calls["b2"] == 1
        assert "b1" in evaluator.result.test_branch_errors
        assert evaluator.result.test_branch_errors["b1"][0].error_code == "xml_parse_error"
        by_full = {t.full_name: t.status for t in evaluator.result.test_results}
        assert by_full == {"b1/eval.t1": "not_run", "b2/eval.t2": "passed"}

    def test_empty_xml_recovers_on_retry(self, monkeypatch):
        attempts = {"count": 0}

        def fake_run_test_branch(self, branch, image, log_buf, *, serial_pytest=False):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return "   "
            return VALID_XML_B2

        monkeypatch.setattr(Evaluator, "_run_test_branch", fake_run_test_branch)

        evaluator = Evaluator(
            tests_branches=["b2"],
            tests_by_branch={"b2": ["eval.t2"]},
            branch_retries=1,
        )
        evaluator._evaluate_branch("b2", "img:tag")

        assert attempts["count"] == 2
        assert "b2" not in evaluator.result.test_branch_errors
        assert [(t.full_name, t.status) for t in evaluator.result.test_results] == [("b2/eval.t2", "passed")]


class TestScoringAndVerify:
    def test_missing_expected_tests_default_to_false(self, tmp_path):
        eval_json = tmp_path / "inst.eval.json"
        eval_json.write_text(
            json.dumps(
                {
                    "test_branches": ["b1"],
                    "test_results": [
                        {"name": "eval.t1", "branch": "b1", "status": "passed", "extra": {}},
                    ],
                }
            )
        )
        instance = {
            "branches": {
                "b1": {"tests": ["eval.t1", "eval.t2", "eval.t3"], "ignored_tests": [{"name": "eval.t3"}]},
                "b2": {"tests": ["eval.t4"]},
            }
        }
        assert results_map(eval_json, instance) == {
            "b1/eval.t1": True,
            "b1/eval.t2": False,
            "b2/eval.t4": False,
        }
        assert score_instance(eval_json, instance) == pytest.approx(1 / 3)

    def test_error_code_forces_all_expected_tests_false(self, tmp_path):
        eval_json = tmp_path / "inst.eval.json"
        eval_json.write_text(
            json.dumps(
                {
                    "error_code": "compile_failed",
                    "test_branches": ["b1"],
                    "test_results": [
                        {"name": "eval.t1", "branch": "b1", "status": "passed", "extra": {}},
                    ],
                }
            )
        )
        instance = {"branches": {"b1": {"tests": ["eval.t1", "eval.t2"]}}}
        assert results_map(eval_json, instance) == {"b1/eval.t1": False, "b1/eval.t2": False}
        assert score_instance(eval_json, instance) == 0.0

    def test_info_cli_uses_full_expected_denominator(self, tmp_path, monkeypatch):
        iid = "org__tool.abc1234"
        inst_dir = tmp_path / iid
        inst_dir.mkdir()
        (inst_dir / f"{iid}.eval.json").write_text(
            json.dumps(
                {
                    "test_branches": ["b1"],
                    "test_results": [
                        {"name": "eval.t1", "branch": "b1", "status": "passed", "extra": {}},
                    ],
                }
            )
        )
        fake_instance = {
            "instance_id": iid,
            "branches": {"b1": {"tests": ["eval.t1", "eval.t2"]}},
        }
        monkeypatch.setattr("programbench.utils.load_data.load_all_instances", lambda **_kw: [fake_instance])

        res = CliRunner().invoke(app, ["info", str(tmp_path)])
        assert res.exit_code == 0
        row = next(line for line in res.output.splitlines() if iid in line)
        assert "✅" not in row
        assert "50" in row
        assert "2 tests" in row

    def test_verify_tier0_rejects_empty_score_json(self, tmp_path):
        (tmp_path / "_stats").mkdir()
        (tmp_path / "_stats" / "score.json").write_text("{}")
        res = verify_tier0(tmp_path)
        assert not res.ok

    def test_verify_tier1_runs_tier0_precondition(self, tmp_path, monkeypatch):
        iid = "org__tool.abc1234"
        inst = {"instance_id": iid, "branches": {"b1": {"tests": ["eval.t1", "eval.t2"]}}}
        (tmp_path / "_stats").mkdir()
        # Tampered score.json claims both tests pass, while eval.json only passes 1/2.
        (tmp_path / "_stats" / "score.json").write_text(json.dumps({iid: {"b1/eval.t1": True, "b1/eval.t2": True}}))
        (tmp_path / iid).mkdir()
        (tmp_path / iid / f"{iid}.eval.json").write_text(
            json.dumps(
                {
                    "test_branches": ["b1"],
                    "test_results": [
                        {"name": "eval.t1", "branch": "b1", "status": "passed", "extra": {}},
                        {"name": "eval.t2", "branch": "b1", "status": "failure", "extra": {}},
                    ],
                }
            )
        )
        monkeypatch.setattr("programbench.verify.benchmark_instances", lambda: {iid: inst})
        run_batch = MagicMock()
        monkeypatch.setattr("programbench.eval.eval_batch.run_eval_batch", run_batch)

        res = verify_tier1(tmp_path)
        assert not res.ok
        run_batch.assert_not_called()

    def test_verify_tier0_passes_when_consistent(self, tmp_path, monkeypatch):
        iid = "org__tool.abc1234"
        inst = {"instance_id": iid, "branches": {"b1": {"tests": ["eval.t1", "eval.t2"]}}}
        (tmp_path / "_stats").mkdir()
        (tmp_path / "_stats" / "score.json").write_text(json.dumps({iid: {"b1/eval.t1": True, "b1/eval.t2": False}}))
        (tmp_path / iid).mkdir()
        (tmp_path / iid / f"{iid}.eval.json").write_text(
            json.dumps(
                {
                    "test_branches": ["b1"],
                    "test_results": [
                        {"name": "eval.t1", "branch": "b1", "status": "passed", "extra": {}},
                        {"name": "eval.t2", "branch": "b1", "status": "failure", "extra": {}},
                    ],
                }
            )
        )
        monkeypatch.setattr("programbench.verify.benchmark_instances", lambda: {iid: inst})

        res = verify_tier0(tmp_path)
        assert res.ok
        assert len(res.checks) == 1


class TestIncrementalEvalBatch:
    def _make_instance(self):
        return {
            "instance_id": "org__tool.abc1234",
            "image_name": "org/tool",
            "branches": {
                "b1": {"tests": ["t1"]},
                "b2": {"tests": ["t2"]},
            },
        }

    def test_hash_mismatch_triggers_full_reeval_instead_of_stitching(self, tmp_path, monkeypatch):
        inst = self._make_instance()
        iid = inst["instance_id"]
        inst_dir = tmp_path / iid
        inst_dir.mkdir()
        (inst_dir / "submission.tar.gz").write_bytes(b"fake")

        existing = EvaluationResult(
            test_results=[TestResult(name="t1", branch="b1", status="passed", extra={})],
            test_branches=["b1", "b2"],
            test_branch_errors={"b2": [TestBranchError(error_code="timeout", error_details="")]},
            executable_hash="hash_old",
        )
        eval_json = inst_dir / f"{iid}.eval.json"
        eval_json.write_text(existing.model_dump_json())

        seen_branches: list[list[str]] = []

        def fake_run(self):
            seen_branches.append(list(self.tests_branches))
            if self.tests_branches == ["b2"]:
                return EvaluationResult(
                    test_results=[TestResult(name="t2", branch="b2", status="passed", extra={})],
                    test_branches=["b2"],
                    executable_hash="hash_new",
                )
            return EvaluationResult(
                test_results=[
                    TestResult(name="t1", branch="b1", status="failure", extra={}),
                    TestResult(name="t2", branch="b2", status="passed", extra={}),
                ],
                test_branches=["b1", "b2"],
                executable_hash="hash_new",
            )

        monkeypatch.setattr(Evaluator, "run", fake_run)
        monkeypatch.setattr("programbench.utils.blob_store.get_blob_dir", lambda _iid: None)

        summary = _evaluate_instance(
            instance_id=iid,
            instance=inst,
            source_dir=tmp_path,
            target_dir=tmp_path,
            force=False,
        )
        assert seen_branches == [["b2"], ["b1", "b2"]]
        saved = EvaluationResult.model_validate_json(eval_json.read_text())
        assert saved.executable_hash == "hash_new"
        assert {t.full_name: t.status for t in saved.test_results} == {"b1/t1": "failure", "b2/t2": "passed"}
        assert summary is not None and summary.score == 0.5

    def test_incremental_compile_failure_does_not_clobber_prior_branches(self, tmp_path, monkeypatch):
        inst = self._make_instance()
        iid = inst["instance_id"]
        inst_dir = tmp_path / iid
        inst_dir.mkdir()
        (inst_dir / "submission.tar.gz").write_bytes(b"fake")

        existing = EvaluationResult(
            test_results=[TestResult(name="t1", branch="b1", status="passed", extra={})],
            test_branches=["b1", "b2"],
            test_branch_errors={"b2": [TestBranchError(error_code="timeout", error_details="")]},
            executable_hash="hash_old",
        )
        eval_json = inst_dir / f"{iid}.eval.json"
        eval_json.write_text(existing.model_dump_json())

        def fake_run(self):
            return EvaluationResult(
                test_results=[
                    TestResult(name="t2", branch="b2", status="not_run", extra={"error_code": "compile_failed"})
                ],
                error_code="compile_failed",
                error_details="transient error",
                test_branches=list(self.tests_branches),
            )

        monkeypatch.setattr(Evaluator, "run", fake_run)
        monkeypatch.setattr("programbench.utils.blob_store.get_blob_dir", lambda _iid: None)

        summary = _evaluate_instance(
            instance_id=iid,
            instance=inst,
            source_dir=tmp_path,
            target_dir=tmp_path,
            force=False,
        )
        assert summary is not None and summary.error_code == "compile_failed"
        saved = EvaluationResult.model_validate_json(eval_json.read_text())
        assert saved.executable_hash == "hash_old"
        assert [(t.full_name, t.status) for t in saved.test_results] == [("b1/t1", "passed")]

    def test_matching_hash_merges_incremental_branches(self, tmp_path, monkeypatch):
        inst = self._make_instance()
        iid = inst["instance_id"]
        inst_dir = tmp_path / iid
        inst_dir.mkdir()
        (inst_dir / "submission.tar.gz").write_bytes(b"fake")

        existing = EvaluationResult(
            test_results=[TestResult(name="t1", branch="b1", status="passed", extra={})],
            test_branches=["b1", "b2"],
            test_branch_errors={"b2": [TestBranchError(error_code="timeout", error_details="")]},
            executable_hash="same_hash",
        )
        eval_json = inst_dir / f"{iid}.eval.json"
        eval_json.write_text(existing.model_dump_json())

        def fake_run(self):
            return EvaluationResult(
                test_results=[TestResult(name="t2", branch="b2", status="passed", extra={})],
                test_branches=list(self.tests_branches),
                executable_hash="same_hash",
            )

        monkeypatch.setattr(Evaluator, "run", fake_run)
        monkeypatch.setattr("programbench.utils.blob_store.get_blob_dir", lambda _iid: None)

        summary = _evaluate_instance(
            instance_id=iid,
            instance=inst,
            source_dir=tmp_path,
            target_dir=tmp_path,
            force=False,
        )
        assert summary is not None and summary.score == 1.0
        saved = EvaluationResult.model_validate_json(eval_json.read_text())
        assert {t.full_name: t.status for t in saved.test_results} == {"b1/t1": "passed", "b2/t2": "passed"}


class TestContainerLifecycle:
    def test_cleanup_is_idempotent(self):
        cmds: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            cmds.append(cmd)
            if cmd[1] == "run":
                return subprocess.CompletedProcess(cmd, 0, stdout="cid999\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("programbench.container.subprocess.run", side_effect=fake_run):
            env = ContainerEnvironment(image="img:v1")
            env.cleanup()
            env.cleanup()
            env.__del__()

        cleanup_cmds = [c for c in cmds if c[1] in ("stop", "rm")]
        assert cleanup_cmds == [["docker", "stop", "cid999"], ["docker", "rm", "-f", "cid999"]]

    def test_init_timeout_cleans_up_container_by_name(self):
        cmds: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            cmds.append(cmd)
            if cmd[1] == "run":
                raise subprocess.TimeoutExpired(cmd, 60)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("programbench.container.subprocess.run", side_effect=fake_run):
            with pytest.raises(subprocess.TimeoutExpired):
                ContainerEnvironment(image="img:v1")

        run_cmd = cmds[0]
        container_name = run_cmd[run_cmd.index("--name") + 1]
        cleanup_cmds = [c for c in cmds[1:] if c[1] in ("stop", "rm")]
        assert cleanup_cmds == [["docker", "stop", container_name], ["docker", "rm", "-f", container_name]]
