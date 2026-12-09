"""提取工作流实际执行的 Python，以本地假 API 验证日志保留策略。"""

import base64
import contextlib
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import textwrap
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/cleanup-handoffs-v2.yml"
NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
REPO = "isprocess/bundle-depot"
SHA = "a" * 40
ARCHIVE_SHA = "b" * 64
ARCHIVE_FINGERPRINT = hashlib.sha256(ARCHIVE_SHA.encode()).hexdigest()
HOLD_SHA = "c" * 64
SELF = ".github/workflows/cleanup-handoffs-v2.yml"
WORKFLOW_ENDPOINT = "/actions/workflows/cleanup-handoffs-v2.yml"
TOKEN = "fixture-token"
SCOPE = {"repository_id": 17, "workflow_sha": SHA, "run_id": 90, "run_attempt": 1}
REDIRECT = "https://actions-results.blob.core.windows.net/path?sig=fixture"
TAG = "handoff-p5-b-1.2.3-aaaaaaaaaaaa-20261208T060000Z"
CONTROL_HEAD = "e" * 40
RATE_HEADER = {"X-RateLimit-Remaining": "999"}


def reply(status, body=None, headers=None):
    return status, {**RATE_HEADER, **(headers or {})}, json.dumps(body).encode() if body is not None else b""


def utc(moment):
    return moment.isoformat().replace("+00:00", "Z")


def control_document(now=NOW, hold=None, **overrides):
    """管理员在专用分支提交的初始化示例；解除前须对账并保留当前 hold。"""
    document = {
        "schema": "bundle-depot.cleanup-control.v1", "repository": REPO, "repository_id": 17,
        "issued_at": utc(now - timedelta(hours=1)), "valid_until": utc(now + timedelta(days=1)),
        "state": "ready", "inflight": None,
        "policy": {"schedule_legacy": False, "schedule_logs": False},
        "hold": hold if hold is not None else {"run_ids": [], "handoff_tags": [], "archives": {
            "1": {"attempt": 1},
        }},
    }
    document.update(overrides)
    return document


def example_inflight(now=NOW):
    return {"run_id": 90, "run_attempt": 1, "started_at": utc(now), "action": "logs_only",
            "target": {"run_id": 1, "run_attempt": 1}}


class FakeApi:
    def __init__(self, case, rate_limits=None):
        self.case = case
        self.calls = []
        self.responses = {}
        self.artifacts = {}
        self.control = None
        self.control_head = CONTROL_HEAD
        self.control_reads = 0
        self.control_writes = []
        self.after_control_read = None
        self.control_update_result = None
        self.rate_limits = rate_limits

    def route(self, method, path, *responses):
        self.responses[(method, path)] = list(responses)

    def request(self, method, url, token, data=None):
        self.case.assertEqual(token, TOKEN, "回读必须使用相同身份")
        parsed = urlsplit(url)
        self.case.assertEqual(parsed.netloc, "api.github.com", "禁止跟随日志跳转")
        path = parsed.path.removeprefix("/repos/" + REPO)
        if parsed.query:
            path += "?" + parsed.query
        key = method, path
        self.calls.append(key)
        if key == ("POST", "/graphql"):
            response = self.graphql(data)
            kind = "graphql"
        else:
            self.case.assertIn(key, self.responses, "意外的 API 写入或读取")
            self.case.assertTrue(self.responses[key], "意外重试")
            response = self.responses[key].pop(0)
            kind = "rest"
        if self.rate_limits is None:
            return response
        self.case.assertGreater(self.rate_limits[kind], 0, "不允许在 API 配额耗尽后继续发送")
        self.rate_limits[kind] -= 1
        status, headers, body = response
        return status, {**headers, "X-RateLimit-Remaining": str(self.rate_limits[kind])}, body

    def graphql(self, payload):
        if "query ReadCleanupControl" in payload["query"]:
            self.control_reads += 1
            if self.after_control_read is not None:
                self.after_control_read(self)
            ref = None
            if self.control is not None:
                text = json.dumps(self.control)
                ref = {"name": "cleanup-control", "prefix": "refs/heads/", "target": {
                    "__typename": "Commit", "oid": self.control_head,
                    "file": {"name": "cleanup-control.json", "type": "blob", "mode": 0o100644, "object": {
                        "__typename": "Blob", "isBinary": False, "isTruncated": False,
                        "byteSize": len(text.encode()), "text": text,
                    }},
                }}
            return reply(200, {"data": {"repository": {"nameWithOwner": REPO, "databaseId": 17, "ref": ref}}})
        self.case.assertIn("createCommitOnBranch", payload["query"])
        data = payload["variables"]["input"]
        self.case.assertEqual(data["branch"], {"repositoryNameWithOwner": REPO, "branchName": "cleanup-control"})
        self.case.assertEqual(data["message"], {"headline": "ci:upate"})
        addition, = data["fileChanges"]["additions"]
        self.case.assertEqual(addition["path"], "cleanup-control.json")
        if self.control_update_result == "conflict" or data["expectedHeadOid"] != self.control_head:
            return reply(200, {"errors": [{"message": "fixture stale ref"}]})
        self.control = json.loads(base64.b64decode(addition["contents"], validate=True))
        self.control_head = hashlib.sha1(addition["contents"].encode()).hexdigest()
        self.control_writes.append(self.control)
        if self.control_update_result == "lost_ack":
            return reply(0)
        return reply(200, {"data": {"createCommitOnBranch": {"commit": {"oid": self.control_head},
            "ref": {"name": "cleanup-control", "prefix": "refs/heads/", "target": {"oid": self.control_head}}}}})

    def read_artifact(self, location):
        self.case.assertIn(location, self.artifacts, "仅允许读取固定计划 artifact")
        return self.artifacts[location]

    def deletes(self):
        return [path for method, path in self.calls if method == "DELETE"]


def entrypoint(job):
    """按 job 读取内嵌脚本，避免复制一份生产逻辑到测试。"""
    workflow = WORKFLOW.read_text(encoding="utf-8")
    job_pattern = rf"^  {job}:\n(?P<job>.*?)(?=^  [a-z][a-z-]+:\n|\Z)"
    job_source = re.search(job_pattern, workflow, re.MULTILINE | re.DOTALL)
    if job_source is None:
        raise AssertionError(f"未找到工作流 job {job}")
    parts = re.findall(
        r"^          [^\n]*<<'PY'\n(.*?)^          PY$",
        job_source["job"],
        re.MULTILINE | re.DOTALL,
    )
    if not parts:
        raise AssertionError(f"未找到 {job} 的 Python 入口")
    if any(len(part) > 20_000 for part in parts):
        raise AssertionError(f"{job} 的内嵌脚本超过单个 run 步骤的安全长度")
    namespace = {"__name__": "cleanup_fixture"}
    source = "".join(textwrap.dedent(part) for part in parts)
    exec(compile(source, str(WORKFLOW), "exec"), namespace)
    return namespace


def sample(run_id, updated_at="2026-11-01T12:00:00Z", **overrides):
    run = {
        "repository": {"id": 17, "full_name": REPO},
        "head_repository": {"id": 17, "full_name": REPO},
        "id": run_id,
        "workflow_id": 77,
        "path": ".github/workflows/p9.yml",
        "run_attempt": 1,
        "event": "schedule",
        "status": "completed",
        "conclusion": "success",
        "head_branch": "main",
        "head_sha": SHA,
        "created_at": "2026-10-01T00:00:00Z",
        "run_started_at": "2026-10-01T00:00:00Z",
        "updated_at": updated_at,
    }
    run.update(overrides)
    return run


def archive_hold(runs, held_ids=()):
    return {"run_ids": set(held_ids),
            "archive_fingerprints": {(run["id"], 1): ARCHIVE_FINGERPRINT for run in runs}}


class CleanupActionsLogsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.actions = entrypoint("cleanup-actions")

    def setUp(self):
        pace = patch.object(self.actions["BudgetedApi"], "pace_write")
        pace.start()
        self.addCleanup(pace.stop)

    def test_logs_apply_does_not_enter_legacy_delete_jobs(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("options: [legacy, logs_only]", workflow)
        self.assertNotIn("\n  cleanup:\n", workflow, "没有不受串行控制的旧删除 job")
        self.assertNotIn("bundle-depot-logs-paused", workflow)
        resolve = self.actions.get("cleanup_mode")
        self.assertTrue(callable(resolve), "缺少独立的 logs_only 入口")
        self.assertEqual(resolve("workflow_dispatch", "logs_only", True, True), (False, True))
        self.assertEqual(resolve("workflow_dispatch", "legacy", True, True), (True, False))
        self.assertEqual(resolve("schedule", "", False, False), (True, False))
        self.assertEqual(resolve("schedule", "", False, True), (True, True))

    def test_logs_age_uses_latest_attempt_terminal_time_and_keeps_diagnostic_samples(self):
        select = self.actions.get("select_logs")
        self.assertTrue(callable(select), "缺少按终态时间筛选 logs_only 候选的策略")
        runs = [
            sample(1, "2026-11-08T11:59:59Z"),
            sample(2, "2026-11-08T12:00:01Z", run_attempt=2),
            sample(3, "2026-12-08T11:00:00Z"),
            sample(4, "2026-11-05T00:00:00Z", conclusion="failure"),
            sample(5, "2026-11-06T00:00:00Z", conclusion="failure"),
            sample(6, "2026-11-04T00:00:00Z"),
            sample(7, "2026-11-03T00:00:00Z"),
            sample(8, "2026-11-02T00:00:00Z"),
        ]
        hold = {
            "run_ids": {6},
            "archive_fingerprints": {(run["id"], run["run_attempt"]): ARCHIVE_FINGERPRINT for run in runs},
        }
        result = select(runs, {7}, hold, NOW, 8)
        self.assertEqual([item["run_id"] for item in result["candidates"]], [4, 1])
        self.assertEqual(result["protected_ids"], {3, 5, 6})

    def test_unknown_timestamps_running_and_unarchived_attempts_are_retained(self):
        select = self.actions["select_logs"]
        runs = [
            sample(1, updated_at=None),
            sample(2, "2026-09-30T00:00:00Z"),
            sample(3, status="in_progress", run_attempt=2),
            sample(4, conclusion="failure", run_attempt=2),
            sample(5, "2026-12-08T09:00:00Z"),
            sample(6, conclusion="cancelled", run_attempt=2),
            sample(7, conclusion="cancelled"),
            sample(8, "2026-12-08T08:00:00Z", conclusion="failure"),
        ]
        hold = {"run_ids": set(), "archive_fingerprints": {(run["id"], 1): ARCHIVE_FINGERPRINT for run in runs}}
        result = select(runs, set(), hold, NOW, 90)
        self.assertEqual([item["run_id"] for item in result["candidates"]], [7])
        self.assertEqual(result["archives_missing"], 2)

    def test_archiving_only_latest_attempt_does_not_allow_whole_log_delete(self):
        runs = [sample(1, run_attempt=2, conclusion="cancelled"),
                sample(2, "2026-12-08T11:00:00Z")]
        hold = {"run_ids": set(), "archive_fingerprints": {(1, 2): ARCHIVE_FINGERPRINT}}
        result = self.actions["select_logs"](runs, set(), hold, NOW, 90)
        self.assertEqual(result["candidates"], [], "日志 DELETE 同时作用于未保全的 attempt 1")

    def test_recent_terminal_time_protects_whole_runs_and_diagnostic_samples(self):
        path = ".github/workflows/p9.yml"
        runs = [
            sample(i, "2026-11-05T00:00:00Z", path=path,
                   created_at="2026-10-23T00:00:00Z", run_started_at="2026-10-23T00:00:00Z")
            for i in range(1, 21)
        ]
        runs += [
            sample(21, "2026-12-03T10:00:00Z", path=path),
            sample(22, "2026-12-08T10:00:00Z", path=path, conclusion="cancelled"),
            sample(23, path=path, updated_at=None, conclusion="cancelled"),
            sample(24, path=path, run_attempt=2, conclusion="cancelled"),
        ]
        api = FakeApi(self)
        api.route("GET", "/actions/runs?per_page=100&page=1",
                  reply(200, {"total_count": len(runs), "workflow_runs": runs}))
        whole = self.actions["collect_candidates"](api, REPO, TOKEN, NOW, archive_hold(runs))["candidates"]
        self.assertTrue(whole)
        self.assertLessEqual({item["id"] for item in whole}, set(range(1, 21)))
        logs = self.actions["select_logs"](runs, set(), {"run_ids": set(), "archive_fingerprints": {}}, NOW, 90)
        self.assertIn(21, logs["protected_ids"])

    def test_both_delete_paths_require_a_closed_initial_rerun_window(self):
        path = ".github/workflows/p9.yml"
        older = utc(NOW - timedelta(days=40))
        outside = utc(NOW - timedelta(days=30, seconds=1))
        edge = utc(NOW - timedelta(days=30))
        runs = [
            sample(1, outside, path=path, conclusion="cancelled", created_at=older, run_started_at=older),
            sample(2, edge, path=path, conclusion="cancelled", created_at=older, run_started_at=older),
            sample(3, outside, path=path, conclusion="cancelled", created_at=None, run_started_at=older),
            sample(4, outside, path=path, conclusion="cancelled", created_at=older, run_started_at=None),
            sample(5, outside, path=path, conclusion="cancelled", created_at=edge, run_started_at=older),
            sample(6, outside, path=path, conclusion="cancelled", created_at=older, run_started_at=older,
                   run_attempt=2),
        ]
        hold = archive_hold(runs)
        api = FakeApi(self)
        api.route("GET", "/actions/runs?per_page=100&page=1",
                  reply(200, {"total_count": len(runs), "workflow_runs": runs}))
        whole = self.actions["collect_candidates"](api, REPO, TOKEN, NOW, hold)
        logs = self.actions["select_logs"](runs, set(), hold, NOW, 90)
        self.assertEqual({"run": [item["id"] for item in whole["candidates"]],
                          "logs": [item["run_id"] for item in logs["candidates"]]},
                         {"run": [1], "logs": [1]})
        self.assertEqual(whole["skipped"]["rerun_window_unverified"], 4)
        self.assertEqual(logs["rerun_window_unverified"], 4)

    def test_whole_run_checks_frozen_initial_times_again_after_persisting_intent(self):
        api, client, control = self.control_fixture()
        target = sample(1, conclusion="cancelled")
        guard = sample(4)
        runs = [target, guard]
        api.route("GET", "/actions/runs?per_page=100&page=1",
                  reply(200, {"total_count": len(runs), "workflow_runs": runs}))
        whole = self.actions["collect_candidates"](client, REPO, TOKEN, NOW, archive_hold(runs))["candidates"]
        api.route("GET", "/actions/runs/1", reply(200, target), reply(200, {**target, "run_started_at": None}))
        api.route("GET", "/actions/runs/4", reply(200, guard))
        outcome = self.actions["delete_candidates"](
            client, TOKEN, whole, True, SCOPE, [4], self.actions["DeleteBudget"](), control)
        self.assertEqual(outcome["changed"], 1)
        self.assertEqual(api.deletes(), [])
        self.assertEqual([item["state"] for item in api.control_writes], ["inflight", "ready"])
        self.assertEqual(api.control["hold"]["archives"], {"1": {"attempt": 1}})

    def test_migrated_workflow_protects_both_histories_and_rejects_old_identity(self):
        legacy = ".github/workflows/cleanup-handoffs.yml"
        migrated = ".github/workflows/cleanup-handoffs-v2.yml"
        ended = utc(NOW - timedelta(days=31))
        first = utc(NOW - timedelta(days=40))
        runs = [
            sample(1, ended, path=legacy, workflow_id=364231983, conclusion="cancelled",
                   created_at=first, run_started_at=first),
            sample(2, ended, path=migrated, workflow_id=43, conclusion="cancelled",
                   created_at=first, run_started_at=first),
            sample(3, ended, path=".github/workflows/renamed.yml", workflow_id=364231983, conclusion="cancelled",
                   created_at=first, run_started_at=first),
            sample(4, path=migrated, workflow_id=43, status="in_progress"),
        ]
        hold = archive_hold(runs)
        api = FakeApi(self)
        api.route("GET", "/actions/runs?per_page=100&page=1",
                  reply(200, {"total_count": len(runs), "workflow_runs": runs}))
        whole = self.actions["collect_candidates"](api, REPO, TOKEN, NOW, hold)
        logs = self.actions["select_logs"](runs, set(), hold, NOW, 90)
        self.assertEqual((whole["candidates"], logs["candidates"], logs["protected_ids"]), ([], [], {1, 2, 3, 4}))
        api.route("GET", WORKFLOW_ENDPOINT, reply(200, {"id": 43, "path": migrated}),
                  reply(200, {"id": 364231983, "path": migrated}))
        verify = self.actions["verified_workflow_id"]
        self.assertEqual(verify(api, TOKEN), 43)
        self.assert_stops(lambda: verify(api, TOKEN))
        source = sample(90, path=legacy, workflow_id=364231983, event="workflow_dispatch")
        self.assert_stops(lambda: self.actions["verify_issuer"](source, SCOPE, 364231983, 90, "workflow_dispatch"))

    def test_only_the_migrated_workflow_owns_the_six_hour_schedule(self):
        root = WORKFLOW.parents[2]
        legacy = (root / ".github/workflows/cleanup-handoffs.yml").read_text(encoding="utf-8")
        migrated = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("schedule:", legacy)
        self.assertIn('schedule:\n    - cron: "17 */6 * * *"', migrated)
        self.assertIn("workflow_dispatch:", legacy)
        self.assertIn("workflow_dispatch:", migrated)

    def test_no_durable_control_prevents_log_delete_even_with_valid_snapshot(self):
        _, plan, result = self.frozen()
        api = FakeApi(self)
        run = reply(200, sample(1, conclusion="cancelled"))
        api.route("GET", "/actions/runs/1", run, run, run)
        api.route("GET", "/actions/runs/1/logs", self.logs_present(), reply(404))
        api.route("GET", "/actions/runs/4/logs", self.logs_present(), self.logs_present())
        api.route("DELETE", "/actions/runs/1/logs", reply(204))
        try:
            self.actions["delete_frozen_logs"](api, TOKEN, plan, result, SCOPE, 250)
        except SystemExit as error:
            self.assertEqual(error.code, 1)
        self.assertEqual(api.deletes(), [], "没有持久控制状态时不得发出 DELETE")

    def test_many_missing_logs_have_bounded_preview_reads(self):
        runs = [sample(i, conclusion="cancelled") for i in range(1, 501)]
        runs.append(sample(1000, "2026-12-08T11:00:00Z"))
        hold = {"run_ids": set(), "archive_fingerprints": {(run["id"], 1): ARCHIVE_FINGERPRINT for run in runs}}
        result = self.actions["select_logs"](runs, set(), hold, NOW, 900)
        api = FakeApi(self)
        for run in runs[:-1]:
            api.route("GET", f"/actions/runs/{run['id']}/logs", reply(404))
            api.route("GET", f"/actions/runs/{run['id']}", reply(200, run))
        api.route("GET", "/actions/runs/1000/logs", self.logs_present())
        client = self.actions["BudgetedApi"](api)
        client.limit, client.rest = 90, 90
        plan = self.actions["make_plan"](client, TOKEN, SCOPE, result, self.preview(), NOW, HOLD_SHA)
        self.assertLess(len(api.calls), 600)
        self.assertGreater(plan["deferred"], 0)
        self.assertLessEqual(len(api.calls), 90)

    def test_schedule_probe_window_reaches_runs_beyond_missing_old_logs(self):
        count = self.actions["PROBE_CAP"]
        runs = [sample(run_id, conclusion="cancelled") for run_id in range(1, count + 4)]
        hold = {"run_ids": set(), "archive_fingerprints": {(run["id"], 1): ARCHIVE_FINGERPRINT for run in runs}}
        result = self.actions["select_logs"](runs, set(), hold, NOW, 900)
        observed = set()
        stride = self.actions["SCHEDULE_SCAN_BLOCK"]
        for slot in range((len(runs) + stride - 1) // stride):
            api = FakeApi(self)
            for run in runs:
                api.route("GET", f"/actions/runs/{run['id']}/logs", self.logs_present())
            scheduled = sample(90, path=SELF, workflow_id=42)
            self.actions["make_plan"](api, TOKEN, SCOPE, result, scheduled, NOW + timedelta(hours=6 * slot), HOLD_SHA)
            observed.update(path for _, path in api.calls)
        self.assertTrue(f"/actions/runs/{count + 3}/logs" in observed, "下一时间窗口仍未访问队尾")

    def test_schedule_rotates_even_when_the_delete_cap_exceeds_the_probe_budget(self):
        count = self.actions["MAX_DELETE"]
        runs = [sample(run_id, conclusion="cancelled") for run_id in range(1, count + 1)]
        runs.append(sample(1000, "2026-12-08T11:00:00Z"))
        result = self.actions["select_logs"](runs, set(), archive_hold(runs), NOW, 900)
        observed = set()
        stride = self.actions["SCHEDULE_SCAN_BLOCK"]
        for slot in range((count + stride - 1) // stride):
            api = FakeApi(self)
            for run in runs[:-2]:
                api.route("GET", f"/actions/runs/{run['id']}/logs", reply(404))
                api.route("GET", f"/actions/runs/{run['id']}", reply(200, run))
            api.route("GET", f"/actions/runs/{count}/logs", self.logs_present())
            api.route("GET", "/actions/runs/1000/logs", self.logs_present())
            client = self.actions["BudgetedApi"](api, limit=490)
            client.rest = 490
            plan = self.actions["make_plan"](client, TOKEN, SCOPE, result, sample(90, path=SELF, workflow_id=42),
                                             NOW + timedelta(hours=6 * slot), HOLD_SHA)
            observed.update(item["run_id"] for item in plan["candidates"])
            self.assertLessEqual(len(api.calls), 490)
        self.assertEqual(observed, {count}, "低读预算不能让最后一个可读目标一直留在队尾")

    def test_alternating_rest_quota_does_not_skip_an_interior_log_candidate(self):
        target_id = 130
        runs = [sample(run_id, conclusion="cancelled") for run_id in range(1, 251)]
        runs.append(sample(1000, "2026-12-08T11:00:00Z"))
        result = self.actions["select_logs"](runs, set(), archive_hold(runs), NOW, 900)
        scheduled = sample(90, path=SELF, workflow_id=42)
        observed = set()
        for quotas, slots in (((257, 265), 6), ((3, 3), 256)):
            with self.subTest(quotas=quotas):
                observed.clear()
                for slot in range(slots):
                    rest = quotas[slot % 2]
                    api = FakeApi(self, {"rest": rest, "graphql": 1000})
                    for run in runs[:-1]:
                        run_id = run["id"]
                        if run_id == target_id:
                            api.route("GET", f"/actions/runs/{run_id}/logs", self.logs_present())
                        else:
                            api.route("GET", f"/actions/runs/{run_id}/logs", reply(404))
                            api.route("GET", f"/actions/runs/{run_id}", reply(200, run))
                    api.route("GET", "/actions/runs/1000/logs", self.logs_present())
                    client = self.actions["BudgetedApi"](api)
                    client.rest = rest
                    plan = self.actions["make_plan"](client, TOKEN, SCOPE, result, scheduled,
                                                     NOW + timedelta(hours=6 * slot), HOLD_SHA)
                    observed.update(item["run_id"] for item in plan["candidates"])
                    self.assertLessEqual(len(api.calls), rest)
                    if observed:
                        break
                self.assertEqual(observed, {target_id}, "实时配额只准一项时仍须轮到区间内的目标")

    def test_logs_only_probes_past_already_missing_rows_with_a_250_cap(self):
        count = self.actions["MAX_DELETE"]
        runs = [sample(run_id, conclusion="cancelled") for run_id in range(1, count + 4)]
        runs.append(sample(1000, "2026-12-08T11:00:00Z"))
        hold = {"run_ids": set(), "archive_fingerprints": {(run["id"], 1): ARCHIVE_FINGERPRINT for run in runs}}
        result = self.actions["select_logs"](runs, set(), hold, NOW, 900)
        api = FakeApi(self)
        api.route("GET", "/actions/runs/1/logs", reply(404))
        api.route("GET", "/actions/runs/1", reply(200, runs[0]))
        api.route("GET", "/actions/runs/1000/logs", self.logs_present())
        for run_id in range(2, count + 2):
            api.route("GET", f"/actions/runs/{run_id}/logs", self.logs_present())
        plan = self.actions["make_plan"](api, TOKEN, SCOPE, result, self.preview(), NOW, HOLD_SHA)
        self.assertEqual(plan["before_plan_missing"], 1)
        self.assertEqual(len(plan["candidates"]), 250)
        self.assertEqual(plan["deferred"], 2)
        self.assertEqual(plan["candidates"][0]["run_id"], 2)
        self.assertEqual(plan["candidates"][-1]["run_id"], 251)
        self.assertEqual(api.deletes(), [])

    def test_legacy_hold_and_failed_delete_share_the_budget(self):
        api, client, control = self.control_fixture()
        runs = [sample(1, path=".github/workflows/p9.yml", conclusion="cancelled"),
                sample(2, path=".github/workflows/p9.yml", conclusion="cancelled"),
                sample(4, path=".github/workflows/p9.yml")]
        api.route("GET", "/actions/runs?per_page=100&page=1",
                  reply(200, {"total_count": len(runs), "workflow_runs": runs}))
        result = self.actions["collect_candidates"](client, REPO, TOKEN, NOW, archive_hold(runs, {2}))
        self.assertEqual([candidate["id"] for candidate in result["candidates"]], [1])
        self.assertEqual(result["skipped"]["ops_hold"], 1)
        api.route("GET", "/actions/runs/1", reply(200, runs[0]), reply(200, runs[0]), reply(404))
        api.route("GET", "/actions/runs/4", reply(200, runs[2]), reply(200, runs[2]))
        api.route("DELETE", "/actions/runs/1", reply(404))
        budget = self.actions["DeleteBudget"]()
        self.assert_stops(lambda: self.actions["delete_candidates"](
            client, TOKEN, result["candidates"], True, SCOPE, [4], budget, control))
        self.assertEqual(budget.remaining, 249)
        self.assertEqual(api.control["state"], "inflight")
        self.assertEqual(api.deletes(), ["/actions/runs/1"])

    def test_pagination_rejects_partial_or_shifted_lists(self):
        for second_count, duplicate, partial, expected_failure in [
            (101, False, False, False), (102, False, False, True),
            (101, True, False, True), (101, False, True, True),
        ]:
            with self.subTest(second_count=second_count, duplicate=duplicate, partial=partial):
                api = FakeApi(self)
                api.route("GET", "/actions/runs?per_page=100&page=1",
                          reply(200, {"total_count": 101, "workflow_runs": [sample(i) for i in range(1, 101)]},
                                {"Link": '<fixture>; rel="next"'}))
                api.route("GET", "/actions/runs?per_page=100&page=2",
                          reply(200, {"total_count": second_count, "workflow_runs": [] if partial else [
                              sample(100 if duplicate else 101)
                          ]}))
                if expected_failure:
                    self.assert_stops(lambda: self.actions["collect_candidates"](api, REPO, TOKEN, NOW, archive_hold([])))
                else:
                    self.assertEqual(
                        len(self.actions["collect_candidates"](api, REPO, TOKEN, NOW, archive_hold([]))["runs"]), 101)
                self.assertEqual(api.deletes(), [])

    def test_manual_apply_requires_trusted_preview_artifact_and_exact_bytes(self):
        api = FakeApi(self)
        raw, _, _ = self.frozen()
        preview = self.preview()
        api.route("GET", WORKFLOW_ENDPOINT, reply(200, {"id": 42, "path": SELF}))
        api.route("GET", "/actions/runs/90", reply(200, preview))
        item = {
            "id": 91, "name": "bundle-depot-logs-plan-1", "expired": False, "size_in_bytes": 128,
            "workflow_run": {"id": 90, "repository_id": 17, "head_repository_id": 17, "head_sha": SHA},
        }
        api.route("GET", "/actions/artifacts/91", reply(200, item))
        api.route("GET", "/actions/artifacts/91/zip", reply(302, headers={"Location": REDIRECT}))
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("logs-plan.json", raw)
        api.artifacts[REDIRECT] = bundle.getvalue()
        loaded, source = self.actions["download_frozen_plan"](api, TOKEN, SCOPE, 90, 91)
        self.assertEqual(loaded, raw)
        self.assertEqual(source, preview)
        digest = hashlib.sha256(raw).hexdigest()
        verified, _ = self.actions["verify_plan"](loaded, digest, SCOPE, source, 1, NOW)
        self.assertEqual([item["run_id"] for item in verified["candidates"]], [1])
        self.assert_stops(lambda: self.actions["verify_plan"](loaded + b" ", digest, SCOPE, source, 1, NOW))
        self.assert_stops(lambda: self.actions["verify_plan"](loaded, digest, SCOPE, source, 2, NOW))
        self.assert_stops(lambda: self.actions["verify_plan"](loaded, digest, {**SCOPE, "repository_id": 16},
                                                             source, 1, NOW))
        self.assert_stops(lambda: self.actions["verify_plan"](loaded, digest, SCOPE,
                                                             {**source, "run_attempt": 2}, 1, NOW))
        self.assertEqual(api.deletes(), [])

    def test_manual_apply_rejects_artifact_from_different_attempt_or_repo(self):
        for name, repo in [("bundle-depot-logs-plan-2", 17), ("bundle-depot-logs-plan-1", 18)]:
            with self.subTest(name=name, repo=repo):
                api = FakeApi(self)
                api.route("GET", WORKFLOW_ENDPOINT, reply(200, {"id": 42, "path": SELF}))
                api.route("GET", "/actions/runs/90", reply(200, self.preview()))
                api.route("GET", "/actions/artifacts/91",
                          reply(200, {"id": 91, "name": name, "expired": False, "size_in_bytes": 128,
                                      "workflow_run": {"id": 90, "repository_id": repo,
                                                       "head_repository_id": 17, "head_sha": SHA}}))
                self.assert_stops(lambda: self.actions["download_frozen_plan"](api, TOKEN, SCOPE, 90, 91))
                self.assertEqual(api.deletes(), [])

    def test_same_identity_verifies_only_the_frozen_target(self):
        _, plan, result = self.frozen()
        new_run = sample(2, conclusion="cancelled")
        result["candidates"] += self.actions["select_logs"](
            [new_run], set(), {"run_ids": set(), "archive_fingerprints": {(2, 1): ARCHIVE_FINGERPRINT}}, NOW, 90
        )["candidates"]
        api, client, control = self.control_fixture()
        run = reply(200, sample(1, conclusion="cancelled"))
        api.route("GET", "/actions/runs/1", run, run, run, run)
        api.route("GET", "/actions/runs/1/logs", self.logs_present(), reply(404))
        api.route("GET", "/actions/runs/4/logs", self.logs_present(), self.logs_present())
        api.route("DELETE", "/actions/runs/1/logs", reply(204))
        transcript = io.StringIO()
        with contextlib.redirect_stdout(transcript):
            outcome = self.actions["delete_frozen_logs"](client, TOKEN, plan, result, SCOPE, 250, control)
        self.assertEqual(outcome["verified_deleted"], 1)
        self.assertEqual(outcome["remaining"], 0)
        self.assertEqual(api.deletes(), ["/actions/runs/1/logs"])
        self.assertIn("before_logs=302 delete=204 after_run=200 after_logs=404", transcript.getvalue())
        self.assertIn("control_logs=302", transcript.getvalue())
        self.assertNotIn(REDIRECT, transcript.getvalue())
        self.assertEqual([item["state"] for item in api.control_writes], ["inflight", "ready"])
        self.assertEqual(api.control_writes[0]["inflight"]["target"], {"run_id": 1, "run_attempt": 1})

    def test_current_hold_rerun_and_combined_budget_prevent_delete(self):
        _, plan, result = self.frozen()
        api = FakeApi(self)
        api.route("GET", "/actions/runs/1", reply(200, sample(1, run_attempt=2, conclusion="cancelled")))
        changed = self.actions["delete_frozen_logs"](api, TOKEN, plan, result, SCOPE, 250)
        self.assertEqual(changed["changed_or_protected"], 1)
        protected = self.actions["delete_frozen_logs"](
            api, TOKEN, plan, {**result, "candidates": [], "protected_ids": {1, 4}}, SCOPE, 250
        )
        self.assertEqual(protected["changed_or_protected"], 1)
        budget = self.actions["delete_frozen_logs"](api, TOKEN, plan, result, SCOPE, 0)
        self.assertEqual(budget["remaining"], 1)
        self.assertEqual(api.deletes(), [])

    def test_a_missing_log_requires_an_authenticated_protected_control(self):
        _, plan, result = self.frozen()
        run = reply(200, sample(1, conclusion="cancelled"))
        for control_status, reported in [(302, "already_missing"), (404, "witness_unavailable")]:
            with self.subTest(control_status=control_status):
                api = FakeApi(self)
                api.route("GET", "/actions/runs/1", run)
                api.route("GET", "/actions/runs/1/logs", reply(404))
                api.route("GET", "/actions/runs/4/logs",
                          self.logs_present() if control_status == 302 else reply(control_status))
                with contextlib.redirect_stdout(io.StringIO()):
                    outcome = self.actions["delete_frozen_logs"](api, TOKEN, plan, result, SCOPE, 250)
                self.assertEqual(outcome[reported], 1)
                self.assertEqual(outcome["verified_deleted"], 0)
                self.assertEqual(api.deletes(), [])

    def test_permission_errors_and_transport_unknown_are_not_verified_deletes(self):
        _, plan, result = self.frozen()
        run = reply(200, sample(1, conclusion="cancelled"))
        for delete_status, reason in [(0, "transport_unknown"), (403, "permission_or_limit"), (500, "http_500")]:
            with self.subTest(delete_status=delete_status):
                api, client, control = self.control_fixture()
                api.route("GET", "/actions/runs/1", run, run, run, run)
                api.route("GET", "/actions/runs/1/logs", self.logs_present(), reply(404))
                api.route("GET", "/actions/runs/4/logs", self.logs_present(), self.logs_present())
                api.route("DELETE", "/actions/runs/1/logs", reply(delete_status))
                outcome = self.actions["delete_frozen_logs"](client, TOKEN, plan, result, SCOPE, 250, control)
                self.assertEqual(outcome[reason], 1)
                self.assertEqual(outcome["stopped"], 1)
                self.assertEqual(outcome["verified_deleted"], 0)
                self.assertEqual(api.deletes(), ["/actions/runs/1/logs"])
                self.assertEqual(api.control["state"], "inflight")

    def test_attempt_change_after_delete_stops_the_batch(self):
        _, plan, result = self.frozen()
        run = reply(200, sample(1, conclusion="cancelled"))
        api, client, control = self.control_fixture()
        api.route("GET", "/actions/runs/1", run, run, reply(200, sample(1, run_attempt=2)))
        api.route("GET", "/actions/runs/1/logs", self.logs_present())
        api.route("GET", "/actions/runs/4/logs", self.logs_present())
        api.route("DELETE", "/actions/runs/1/logs", reply(204))
        with contextlib.redirect_stdout(io.StringIO()):
            outcome = self.actions["delete_frozen_logs"](client, TOKEN, plan, result, SCOPE, 250, control)
        self.assertEqual(outcome["rerun_or_state_race"], 1)
        self.assertEqual(outcome["stopped"], 1)
        self.assertEqual(outcome["verified_deleted"], 0)
        second = self.actions["CleanupControl"](
            client, TOKEN, SCOPE, self.actions["read_control"](client, TOKEN, SCOPE),
            self.actions["load_hold"]("{}"))
        self.assert_stops(second.require_ready)
        self.assertEqual([item["state"] for item in api.control_writes], ["inflight"])

    def test_final_run_recheck_requires_the_frozen_identity_after_log_witness(self):
        _, plan, result = self.frozen()
        target_run = sample(1, conclusion="cancelled")
        run = reply(200, target_run)
        for final in (reply(0), reply(200, {**target_run, "run_attempt": 2}),
                      reply(200, {**target_run, "created_at": None}),
                      reply(200, {**target_run, "repository": {"id": 18, "full_name": REPO}})):
            with self.subTest(status=final[0], body=final[2]):
                api, client, control = self.control_fixture()
                api.route("GET", "/actions/runs/1", run, run, run, final)
                api.route("GET", "/actions/runs/1/logs", self.logs_present(), reply(404))
                api.route("GET", "/actions/runs/4/logs", self.logs_present(), self.logs_present())
                api.route("DELETE", "/actions/runs/1/logs", reply(204))
                with contextlib.redirect_stdout(io.StringIO()):
                    outcome = self.actions["delete_frozen_logs"](client, TOKEN, plan, result, SCOPE, 250, control)
                self.assertEqual(outcome["verified_deleted"], 0)
                self.assertEqual(outcome["stopped"], 1)
                self.assertEqual(api.deletes(), ["/actions/runs/1/logs"])
                self.assertEqual(api.calls[-3:], [
                    ("GET", "/actions/runs/1/logs"), ("GET", "/actions/runs/4/logs"), ("GET", "/actions/runs/1"),
                ])
                self.assertEqual([item["state"] for item in api.control_writes], ["inflight"])

    def test_logs_delete_reserves_the_final_run_read_before_persisting_intent(self):
        _, plan, result = self.frozen()
        api, client, control = self.control_fixture(limit=13)
        run = reply(200, sample(1, conclusion="cancelled"))
        api.route("GET", "/actions/runs/1", run, run, run, run)
        api.route("GET", "/actions/runs/1/logs", self.logs_present(), reply(404))
        api.route("GET", "/actions/runs/4/logs", self.logs_present(), self.logs_present())
        api.route("DELETE", "/actions/runs/1/logs", reply(204))
        with contextlib.redirect_stdout(io.StringIO()):
            outcome = self.actions["delete_frozen_logs"](client, TOKEN, plan, result, SCOPE, 250, control)
        self.assertEqual(outcome["request_budget_deferred"], 1)
        self.assertEqual(api.control_writes, [])
        self.assertEqual(api.deletes(), [])

    def test_sudden_graphql_drop_before_log_delete_preserves_inflight_without_deleting(self):
        _, plan, result = self.frozen()
        api, client, control = self.control_fixture()
        api.rate_limits = {"rest": 999, "graphql": 999}

        def reduce_quota(current):
            # 最后一次控制分支读取后只剩一次 GraphQL，无法完成清除与回读。
            if current.control_reads == 3:
                current.rate_limits["graphql"] = 2

        api.after_control_read = reduce_quota
        target = reply(200, sample(1, conclusion="cancelled"))
        api.route("GET", "/actions/runs/1", target, target, target, target)
        api.route("GET", "/actions/runs/1/logs", self.logs_present(), reply(404))
        api.route("GET", "/actions/runs/4/logs", self.logs_present(), self.logs_present())
        api.route("DELETE", "/actions/runs/1/logs", reply(204))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assert_stops(lambda: self.actions["delete_frozen_logs"](
                client, TOKEN, plan, result, SCOPE, 250, control
            ))
        self.assertEqual([item["state"] for item in api.control_writes], ["inflight"])
        self.assertEqual(api.deletes(), [])

    def test_uninitialized_expired_paused_and_inflight_control_are_read_only(self):
        now = datetime.now(timezone.utc)
        for document in (None, control_document(now - timedelta(days=2)), control_document(now, state="paused"),
                         control_document(now, state="inflight", inflight=example_inflight(now))):
            with self.subTest(state=None if document is None else document["state"]):
                api = FakeApi(self)
                api.control = document
                client = self.actions["BudgetedApi"](api)
                view = self.actions["read_control"](client, TOKEN, SCOPE)
                control = self.actions["CleanupControl"](client, TOKEN, SCOPE, view, self.actions["load_hold"](""))
                self.assert_stops(control.require_ready)
                self.assertEqual(api.control_writes, [])
                self.assertEqual(api.deletes(), [])

    def test_schedule_can_preview_all_actions_with_no_initialized_control(self):
        api = FakeApi(self)
        now = datetime.now(timezone.utc)
        run = sample(1, utc(now - timedelta(days=10)), path=".github/workflows/p9.yml",
                     created_at=utc(now - timedelta(days=11)), run_started_at=utc(now - timedelta(days=11)),
                     conclusion="cancelled")
        api.route("GET", "/actions/runs?per_page=100&page=1",
                  reply(200, {"total_count": 1, "workflow_runs": [run]}))
        api.route("GET", "/releases?per_page=100&page=1", reply(200, []))
        api.route("GET", "/git/matching-refs/tags/handoff-", reply(200, []))
        api.route("GET", WORKFLOW_ENDPOINT, reply(200, {"id": 42, "path": SELF}))
        api.route("GET", "/actions/runs/90", reply(200, sample(90, path=SELF, workflow_id=42, status="in_progress")))
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "step-output"
            env = {
                "GITHUB_TOKEN": TOKEN, "GITHUB_REPOSITORY": REPO, "REPOSITORY_ID": "17",
                "CURRENT_RUN_ID": "90", "CURRENT_RUN_ATTEMPT": "1", "WORKFLOW_REF": "refs/heads/main",
                "WORKFLOW_SHA": SHA, "EVENT_NAME": "schedule", "GITHUB_OUTPUT": str(target),
                "RUNNER_TEMP": root, "SCHEDULE_LOGS_APPLY": "true",
            }
            transcript = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", ["cleanup", "plan"]), \
                    patch.dict(self.actions, {"HttpClient": lambda: api}), contextlib.redirect_stdout(transcript):
                self.actions["main"]()
            self.assertIn("apply_logs=false", target.read_text())
            self.assertIn("skip_reason reason=archive_missing count=1", transcript.getvalue())
            self.assertIn("state=uninitialized", transcript.getvalue())
        self.assertEqual(api.deletes(), [])
        self.assertEqual(api.control_writes, [])

    def test_manual_control_permission_check_reads_held_run_and_keeps_pause(self):
        api = FakeApi(self)
        now = datetime.now(timezone.utc)
        hold = {"run_ids": [4], "handoff_tags": [TAG], "archives": {}}
        api.control = control_document(now, hold=hold, state="paused")
        previous = api.control
        api.route("GET", WORKFLOW_ENDPOINT, reply(200, {"id": 42, "path": SELF}))
        api.route("GET", "/actions/runs/90", reply(200, {**self.preview(), "status": "in_progress"}))
        api.route("GET", "/actions/runs/4", reply(200, sample(4)))
        api.route("GET", "/actions/runs/4/logs", self.logs_present())
        with tempfile.TemporaryDirectory() as root:
            env = {
                "GITHUB_TOKEN": TOKEN, "GITHUB_REPOSITORY": REPO, "REPOSITORY_ID": "17",
                "CURRENT_RUN_ID": "90", "CURRENT_RUN_ATTEMPT": "1", "WORKFLOW_REF": "refs/heads/main",
                "WORKFLOW_SHA": SHA, "EVENT_NAME": "workflow_dispatch", "ACTION_INPUT": "legacy",
                "CONTROL_CHECK_INPUT": "true", "CONTROL_CHECK_RUN_ID": "4", "RUNNER_TEMP": root,
            }
            transcript = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", ["cleanup", "plan"]), \
                    patch.dict(self.actions, {"HttpClient": lambda: api}), contextlib.redirect_stdout(transcript):
                self.actions["main"]()
            self.assertIn("control_logs=302 delete_requests=0", transcript.getvalue())
        self.assertEqual(api.deletes(), [])
        self.assertEqual(len(api.control_writes), 1)
        self.assertEqual({**api.control, "issued_at": previous["issued_at"]}, previous)

    def test_run_archive_hold_and_handoff_hold_use_same_operator_payload(self):
        document = control_document(hold={"run_ids": [21], "handoff_tags": [TAG], "archives": {"1": {"attempt": 1}}})
        _, live = self.actions["parse_control"](json.dumps(document), 17)
        empty = self.actions["load_hold"]("")
        extra = self.actions["load_hold"](json.dumps({"run_ids": [22], "archives": {
            "1": {"attempt": 1, "sha256": ARCHIVE_SHA}, "27": {"attempt": 1, "sha256": ARCHIVE_SHA},
        }}))
        combined = self.actions["effective_hold"](live, extra)
        self.assertEqual(combined["run_ids"], {21, 22})
        self.assertEqual(combined["handoff_tags"], {TAG})
        self.assertEqual(combined["archive_fingerprints"], {(1, 1): ARCHIVE_FINGERPRINT})
        self.assertEqual(self.actions["effective_hold"](live, empty)["archive_fingerprints"], {})
        self.assertEqual(self.actions["effective_hold"](None, extra)["archive_fingerprints"], {})
        for hold in ({}, {**document["hold"], "extra": 1},
                     {**document["hold"], "archives": {"1": {"attempt": 1, "sha256": ARCHIVE_SHA}}}):
            self.assert_stops(lambda: self.actions["parse_control"](json.dumps({**document, "hold": hold}), 17))

    def test_live_hold_change_or_revocation_stops_a_legacy_write(self):
        for transition in ("new_hold", "revoked", "absent"):
            with self.subTest(transition=transition):
                api, _, control = self.control_fixture()
                if transition == "new_hold":
                    api.control["hold"]["handoff_tags"].append(TAG)
                elif transition == "revoked":
                    api.control["state"] = "paused"
                else:
                    api.control = None
                api.control_head = "f" * 40
                control.client.rest = 999
                self.assert_stops(lambda: control.acquire(
                    "handoff_tag", {"tag": TAG}, self.actions["DeleteBudget"](), rest=5))
                self.assertEqual(api.deletes(), [])
                self.assertEqual(api.control_writes, [])

    def test_version_change_after_inflight_blocks_delete(self):
        api, _, control = self.control_fixture()
        control.client.rest = 999
        target = {"run_id": 1, "run_attempt": 1}
        self.assertTrue(control.acquire("logs_only", target, self.actions["DeleteBudget"](), rest=5))
        api.control["hold"]["run_ids"].append(1)
        api.control_head = "f" * 40
        self.assert_stops(lambda: control.authorize_delete(rest=5))
        self.assertEqual(api.deletes(), [])
        self.assertEqual(api.control["state"], "inflight")

    def test_compare_conflict_and_lost_inflight_ack_send_no_delete(self):
        for mode, state in (("conflict", "ready"), ("lost_ack", "inflight")):
            with self.subTest(mode=mode):
                api, _, control = self.control_fixture()
                control.client.rest = 999
                api.control_update_result = mode
                self.assert_stops(lambda: control.acquire(
                    "run", {"run_id": 1, "run_attempt": 1}, self.actions["DeleteBudget"](), rest=4))
                self.assertEqual(api.deletes(), [])
                self.assertEqual(api.control["state"], state)

    def test_low_rest_graphql_and_combined_budget_do_not_mark_inflight(self):
        configured = {"rest": 9, "graphql": 9, "limit": 15}
        for resource, cap in (("rest", 3), ("graphql", 4), ("limit", 8)):
            with self.subTest(resource=resource):
                api, client, control = self.control_fixture()
                for key, value in {**configured, resource: cap}.items():
                    setattr(client, key, value)
                self.assertFalse(control.acquire(
                    "run", {"run_id": 1, "run_attempt": 1}, self.actions["DeleteBudget"](), rest=4))
                self.assertEqual(api.deletes(), [])
                self.assertEqual(api.control_writes, [])

    def test_handoff_release_read_uses_an_authenticated_list_to_include_drafts(self):
        api = FakeApi(self)
        body = self.actions["CANONICAL_TEMPLATE"] % (
            "5", TAG, SHA, TAG.split("-p5-", 1)[1], 17, ARCHIVE_SHA,
        )
        draft = {"id": 31, "tag_name": TAG, "name": TAG, "draft": True, "body": body,
                 "created_at": utc(NOW - timedelta(hours=6)),
                 "assets": [{"id": 23, "name": "release-bundle.zip", "size": 17}]}
        api.route("GET", "/releases?per_page=100&page=1", reply(200, [draft]))
        self.assertEqual(self.actions["read_handoff_release"](api, TOKEN, TAG),
                         self.actions["release_identity"](draft))
        self.assertEqual(api.deletes(), [])

    def test_handoff_release_and_tag_each_require_persisted_authorization(self):
        for protected in (True, False):
            with self.subTest(protected=protected):
                api, client, control = self.control_fixture()
                api.control["hold"]["handoff_tags"] = [TAG] if protected else []
                view = self.actions["read_control"](client, TOKEN, SCOPE)
                control = self.actions["CleanupControl"](client, TOKEN, SCOPE, view, control.extra)
                body = self.actions["CANONICAL_TEMPLATE"] % ("5", TAG, SHA, TAG.split("-p5-", 1)[1], 17, ARCHIVE_SHA)
                package = {"id": 31, "tag_name": TAG, "name": TAG, "draft": True, "body": body,
                           "created_at": utc(NOW - timedelta(hours=6)),
                           "assets": [{"id": 23, "name": "release-bundle.zip", "size": 17}]}
                ref = {"ref": f"refs/tags/{TAG}", "object": {"type": "commit", "sha": SHA}}
                api.route("GET", "/releases?per_page=100&page=1",
                          reply(200, [package]), reply(200, [package]), reply(200, [package]),
                          reply(200, []), reply(200, []), reply(200, []))
                api.route("GET", "/git/matching-refs/tags/handoff-", reply(200, [ref]))
                api.route("GET", f"/git/ref/tags/{TAG}",
                          reply(200, ref), reply(200, ref), reply(200, ref), reply(200, ref), reply(404))
                api.route("DELETE", f"/git/refs/tags/{TAG}", reply(204))
                api.route("DELETE", "/releases/31", reply(204))
                items = self.actions["collect_handoffs"](client, TOKEN, NOW, set(api.control["hold"]["handoff_tags"]))
                budget = self.actions["DeleteBudget"](2)
                self.actions["delete_handoffs"](client, TOKEN, items, True, budget, control)
                if protected:
                    self.assertEqual(api.deletes(), [])
                    self.assertEqual(api.control_writes, [])
                    self.assertEqual(budget.remaining, 2)
                else:
                    self.assertEqual(api.deletes(), ["/releases/31", f"/git/refs/tags/{TAG}"])
                    self.assertEqual([item["inflight"]["action"] for item in api.control_writes if item["inflight"]],
                                     ["handoff_release", "handoff_tag"])
                    self.assertEqual(budget.remaining, 0)

    def test_legacy_deletes_stop_if_final_readback_budget_drops(self):
        handoff_rest = self.actions["HANDOFF_PAGE_CAP"] + 2
        for action, required_rest in (("run", 3), ("handoff_release", handoff_rest), ("handoff_tag", handoff_rest)):
            for resource, rest, graphql in (("rest", required_rest - 1, 2), ("graphql", required_rest, 1)):
                with self.subTest(action=action, resource=resource):
                    api, delete, _ = self.legacy_delete_fixture(action, rest, graphql)
                    self.assert_stops(delete)
                    self.assertEqual(api.deletes(), [])
                    self.assertEqual([item["state"] for item in api.control_writes], ["inflight"])

    def test_legacy_deletes_succeed_with_exact_final_readback_budget(self):
        handoff_rest = self.actions["HANDOFF_PAGE_CAP"] + 2
        for action, rest in (("run", 3), ("handoff_release", handoff_rest), ("handoff_tag", handoff_rest)):
            with self.subTest(action=action):
                api, delete, endpoint = self.legacy_delete_fixture(action, rest, 2)
                delete()
                self.assertEqual(api.deletes(), [endpoint])
                self.assertEqual([item["state"] for item in api.control_writes], ["inflight", "ready"])
                self.assertEqual(api.control_reads, 4)
                self.assertEqual(api.rate_limits, {"rest": 0, "graphql": 0})

    def test_scheduled_legacy_then_logs_share_budget_and_ignore_own_removed_runs(self):
        for graphql, legacy_deleted in ((12, True), (11, False)):
            with self.subTest(graphql=graphql):
                self.assert_legacy_and_logs_share_budget(graphql, legacy_deleted)

    def assert_legacy_and_logs_share_budget(self, graphql, legacy_deleted):
        api = FakeApi(self, {"rest": 1000, "graphql": graphql})
        now = datetime.now(timezone.utc)
        old = utc(now - timedelta(days=31))
        started = utc(now - timedelta(days=32))
        whole = sample(2, old, path=".github/workflows/p9.yml", conclusion="cancelled",
                       created_at=started, run_started_at=started)
        logs_path = ".github/workflows/p10.yml"
        logs = sample(1, old, path=logs_path, workflow_id=78, created_at=started, run_started_at=started)
        witness = sample(4, utc(now - timedelta(hours=1)), path=logs_path, workflow_id=78)
        current = sample(90, utc(now), path=SELF, workflow_id=42, status="in_progress")
        api.control = control_document(
            now, hold={"run_ids": [], "handoff_tags": [], "archives": {"1": {"attempt": 1}, "2": {"attempt": 1}}},
            policy={"schedule_legacy": True, "schedule_logs": True})
        apply_runs = [logs, witness] if legacy_deleted else [whole, logs, witness]
        api.route("GET", "/actions/runs?per_page=100&page=1",
                  reply(200, {"total_count": 3, "workflow_runs": [whole, logs, witness]}),
                  reply(200, {"total_count": len(apply_runs), "workflow_runs": apply_runs}))
        api.route("GET", "/releases?per_page=100&page=1", reply(200, []))
        api.route("GET", "/git/matching-refs/tags/handoff-", reply(200, []))
        api.route("GET", WORKFLOW_ENDPOINT,
                  *(reply(200, {"id": 42, "path": SELF}) for _ in range(3)))
        api.route("GET", "/actions/runs/90", *(reply(200, current) for _ in range(3)))
        api.route("GET", "/actions/runs/2", reply(200, whole), reply(200, whole), reply(404))
        api.route("GET", "/actions/runs/4", reply(200, witness), reply(200, witness))
        api.route("GET", "/actions/runs/4/logs", self.logs_present(), self.logs_present())
        api.route("GET", "/actions/runs/1", *(reply(200, logs) for _ in range(4)))
        api.route("GET", "/actions/runs/1/logs", self.logs_present(), self.logs_present(), reply(404))
        api.route("DELETE", "/actions/runs/2", reply(204))
        api.route("DELETE", "/actions/runs/1/logs", reply(204))
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "output"
            env = {
                "GITHUB_TOKEN": TOKEN, "GITHUB_REPOSITORY": REPO, "REPOSITORY_ID": "17",
                "CURRENT_RUN_ID": "90", "CURRENT_RUN_ATTEMPT": "1", "WORKFLOW_REF": "refs/heads/main",
                "WORKFLOW_SHA": SHA, "EVENT_NAME": "schedule", "GITHUB_OUTPUT": str(path),
                "RUNNER_TEMP": root, "SCHEDULE_LOGS_APPLY": "true",
                "CLEANUP_HOLD": json.dumps({"archives": {
                    "1": {"attempt": 1, "sha256": ARCHIVE_SHA}, "2": {"attempt": 1, "sha256": ARCHIVE_SHA},
                }}),
            }
            transcript = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", ["cleanup", "plan"]), \
                    patch.dict(self.actions, {"HttpClient": lambda: api}), contextlib.redirect_stdout(transcript):
                self.actions["main"]()
                state = json.loads((Path(root) / "cleanup-budget.json").read_bytes())
                self.assertEqual(state["remaining_delete"], 249 if legacy_deleted else 250)
                os.environ["PLAN_DIGEST"] = hashlib.sha256((Path(root) / "logs-plan.json").read_bytes()).hexdigest()
                sys.argv[1] = "apply"
                self.actions["main"]()
            self.assertIn("verified_deleted=1", transcript.getvalue())
        if legacy_deleted:
            self.assertEqual(api.deletes(), ["/actions/runs/2", "/actions/runs/1/logs"])
            self.assertEqual([entry["state"] for entry in api.control_writes], ["inflight", "ready"] * 2)
        else:
            self.assertEqual(api.deletes(), ["/actions/runs/1/logs"])
            self.assertEqual([entry["state"] for entry in api.control_writes], ["inflight", "ready"])

    def test_scheduled_plan_leaves_enough_requests_to_execute_one_frozen_candidate(self):
        for resource_limits, expected in (
            ({"rest": 1000, "graphql": 1000}, True),
            ({"rest": 450, "graphql": 1000}, True),
            ({"rest": 450, "graphql": 7}, True),
            ({"rest": 450, "graphql": 6}, False),
            ({"rest": 137, "graphql": 7}, True),
            ({"rest": 23, "graphql": 1000}, False),
            ({"rest": 9, "graphql": 7}, False),
        ):
            with self.subTest(resource_limits=resource_limits):
                self.assert_scheduled_log_budget(resource_limits, expected)

    def assert_scheduled_log_budget(self, rate_limits, expected):
        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return NOW if tz is not None else NOW.replace(tzinfo=None)

        api = FakeApi(self, rate_limits.copy())
        current = sample(90, utc(NOW), path=SELF, workflow_id=42, status="in_progress")
        targets = []
        guards = {}
        for index in range(241):
            workflow_id = 200 + index // 10
            path = f".github/workflows/p{workflow_id}.yml"
            run = sample(1001 + index, path=path, workflow_id=workflow_id)
            targets.append(run)
            guards[workflow_id] = sample(2000 + workflow_id, utc(NOW - timedelta(hours=1)),
                                         path=path, workflow_id=workflow_id)
        witness = guards[max(guards)]["id"]
        target = targets[-1]
        target_id = target["id"]
        archives = {str(run["id"]): {"attempt": 1} for run in targets}
        api.control = control_document(
            hold={"run_ids": [], "handoff_tags": [], "archives": archives},
            policy={"schedule_legacy": False, "schedule_logs": True},
        )
        # 初始列表正好三页。执行前有新的未完成运行进入第四页，冻结候选不变。
        running = [sample(3000 + index, status="in_progress") for index in range(33)]
        runs = [current, *guards.values(), *targets, *running]
        self.assertEqual(len(runs), 300)
        apply_runs = [sample(3100, status="in_progress"), *runs]
        for page in range(4):
            start = 100 * page
            responses = [reply(200, {"total_count": len(apply_runs), "workflow_runs": apply_runs[start:start + 100]})]
            if start < len(runs):
                responses.insert(0, reply(200, {"total_count": len(runs), "workflow_runs": runs[start:start + 100]}))
            api.route("GET", f"/actions/runs?per_page=100&page={page + 1}", *responses)
        api.route("GET", "/releases?per_page=100&page=1", reply(200, []))
        api.route("GET", "/git/matching-refs/tags/handoff-", reply(200, []))
        api.route("GET", WORKFLOW_ENDPOINT, *(reply(200, {"id": 42, "path": SELF}) for _ in range(2)))
        api.route("GET", "/actions/runs/90", reply(200, current), reply(200, current))
        for run in targets[:-1]:
            api.route("GET", f"/actions/runs/{run['id']}/logs", reply(404))
            api.route("GET", f"/actions/runs/{run['id']}", reply(200, run))
        api.route("GET", f"/actions/runs/{target_id}", *(reply(200, target) for _ in range(4)))
        api.route("GET", f"/actions/runs/{target_id}/logs", self.logs_present(), self.logs_present(), reply(404))
        for guard in list(guards.values())[-8:]:
            guard_id = guard["id"]
            if guard_id == witness - 7:
                api.route("GET", f"/actions/runs/{guard_id}/logs", *(self.logs_present() for _ in range(3)))
            else:
                api.route("GET", f"/actions/runs/{guard_id}/logs", reply(404), reply(404))
        api.route("DELETE", f"/actions/runs/{target_id}/logs", reply(204))
        secret = {"archives": {key: {**archive, "sha256": ARCHIVE_SHA} for key, archive in archives.items()}}
        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / "output"
            env = {
                "GITHUB_TOKEN": TOKEN, "GITHUB_REPOSITORY": REPO, "REPOSITORY_ID": "17",
                "CURRENT_RUN_ID": "90", "CURRENT_RUN_ATTEMPT": "1", "WORKFLOW_REF": "refs/heads/main",
                "WORKFLOW_SHA": SHA, "EVENT_NAME": "schedule", "GITHUB_OUTPUT": str(output),
                "RUNNER_TEMP": root, "SCHEDULE_LOGS_APPLY": "true", "CLEANUP_HOLD": json.dumps(secret),
            }
            transcript = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", ["cleanup", "plan"]), \
                    patch.dict(self.actions, {"HttpClient": lambda: api, "datetime": FrozenDateTime}), \
                    contextlib.redirect_stdout(transcript):
                self.actions["main"]()
                plan = Path(root) / "logs-plan.json"
                self.assertIn(f"apply_logs={str(expected).lower()}", output.read_text())
                if expected:
                    self.assertEqual([item["run_id"] for item in json.loads(plan.read_bytes())["candidates"]],
                                     [target_id])
                    os.environ["PLAN_DIGEST"] = hashlib.sha256(plan.read_bytes()).hexdigest()
                    sys.argv[1] = "apply"
                    self.actions["main"]()
        if expected:
            self.assertIn("verified_deleted=1", transcript.getvalue())
            self.assertEqual(api.deletes(), [f"/actions/runs/{target_id}/logs"])
            self.assertEqual([entry["state"] for entry in api.control_writes], ["inflight", "ready"])
        else:
            self.assertEqual(api.deletes(), [])
            self.assertEqual(api.control_writes, [])
        self.assertEqual(api.calls.count(("GET", "/actions/runs?per_page=100&page=3")), 2 if expected else 1)
        self.assertEqual(api.calls.count(("GET", "/actions/runs?per_page=100&page=4")), 1 if expected else 0)
        self.assertLessEqual(len(api.calls), 500, "计划和执行共用每轮请求上限")

    def test_verified_log_cleanup_removes_public_archive_eligibility_atomically(self):
        api, _, control = self.control_fixture()
        control.client.rest = 999
        target = {"run_id": 1, "run_attempt": 1}
        self.assertTrue(control.acquire("logs_only", target, self.actions["DeleteBudget"](), rest=5))
        control.clear(completed=True)
        self.assertEqual(api.control["state"], "ready")
        self.assertEqual(api.control["hold"]["archives"], {})
        self.assertEqual(control.view["hold"]["archives"], {})

    def test_manual_dispatch_uses_only_its_verified_preview_target(self):
        preview = self.preview()
        now = datetime.now(timezone.utc)
        api = FakeApi(self)
        api.control = control_document(now)
        secret = json.dumps({"archives": {"1": {"attempt": 1, "sha256": ARCHIVE_SHA}}})
        _, live = self.actions["parse_control"](json.dumps(api.control), 17)
        hold = self.actions["effective_hold"](live, self.actions["load_hold"](secret))
        started = (now - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ended = (now - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ")
        run = sample(1, ended, created_at=started, run_started_at=started)
        control = sample(4, (now - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        result = self.actions["select_logs"](
            [run, control], set(), {"run_ids": set(), "archive_fingerprints": {(1, 1): ARCHIVE_FINGERPRINT}}, now, 90
        )
        api.route("GET", "/actions/runs/1/logs", self.logs_present())
        plan = self.actions["make_plan"](api, TOKEN, SCOPE, result, preview, now, hold["digest"], target=1,
                                         control_head=CONTROL_HEAD)
        self.assertEqual(len(plan["candidates"]), 1)
        raw = self.actions["plan_bytes"](plan)
        api.route("GET", WORKFLOW_ENDPOINT,
                  reply(200, {"id": 42, "path": SELF}), reply(200, {"id": 42, "path": SELF}))
        api.route("GET", "/actions/runs/90", reply(200, preview), reply(200, preview))
        api.route("GET", "/actions/runs/99", reply(200, {**preview, "id": 99, "status": "in_progress"}))
        api.route("GET", "/actions/artifacts/91",
                  reply(200, {"id": 91, "name": "bundle-depot-logs-plan-1", "expired": False,
                              "size_in_bytes": 128, "workflow_run": {
                                  "id": 90, "repository_id": 17, "head_repository_id": 17, "head_sha": SHA,
                              }}))
        api.route("GET", "/actions/artifacts/91/zip", reply(302, headers={"Location": REDIRECT}))
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("logs-plan.json", raw)
        api.artifacts[REDIRECT] = bundle.getvalue()
        api.route("GET", "/actions/runs?per_page=100&page=1",
                  reply(200, {"total_count": 2, "workflow_runs": [run, control]}))
        api.route("GET", "/actions/runs/1", *(reply(200, run) for _ in range(4)))
        api.route("GET", "/actions/runs/1/logs", self.logs_present(), reply(404))
        api.route("GET", "/actions/runs/4/logs", self.logs_present(), self.logs_present())
        api.route("DELETE", "/actions/runs/1/logs", reply(204))
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "step-output"
            env = {
                "GITHUB_TOKEN": TOKEN, "GITHUB_REPOSITORY": REPO, "REPOSITORY_ID": "17",
                "CURRENT_RUN_ID": "99", "CURRENT_RUN_ATTEMPT": "1", "WORKFLOW_REF": "refs/heads/main",
                "WORKFLOW_SHA": SHA, "EVENT_NAME": "workflow_dispatch", "ACTION_INPUT": "logs_only",
                "APPLY_INPUT": "true", "LOGS_TARGET_RUN_ID": "1", "LOGS_PREVIEW_RUN_ID": "90",
                "LOGS_ARTIFACT_ID": "91", "CONFIRM_DIGEST": hashlib.sha256(raw).hexdigest(),
                "GITHUB_OUTPUT": str(target), "RUNNER_TEMP": root,
                "CLEANUP_HOLD": secret,
            }
            before = list(api.calls)
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.dict(self.actions, {"HttpClient": lambda: api}), \
                    contextlib.redirect_stdout(stdout), patch.object(sys, "argv", ["cleanup", "plan"]):
                self.actions["main"]()
                self.assertEqual(api.calls, before)
                self.assertIn("apply_logs=true", target.read_text())
                sys.argv[1] = "apply"
                self.actions["main"]()
            self.assertIn("verified_deleted=1", stdout.getvalue())
        self.assertEqual(api.deletes(), ["/actions/runs/1/logs"])
        self.assertTrue(all("/releases" not in path and "/git/" not in path for _, path in api.calls))

    def control_fixture(self, limit=None):
        api = FakeApi(self)
        api.control = control_document(datetime.now(timezone.utc))
        client = self.actions["BudgetedApi"](api)
        view = self.actions["read_control"](client, TOKEN, SCOPE)
        if limit is not None:
            client.limit = limit
        extra = self.actions["load_hold"](json.dumps({"archives": {"1": {"attempt": 1, "sha256": ARCHIVE_SHA}}}))
        control = self.actions["CleanupControl"](client, TOKEN, SCOPE, view, extra)
        return api, client, control

    def legacy_delete_fixture(self, action, rest, graphql):
        """在持久化意图后公布降低的配额，并让发布物回读用满分页上界。"""
        api, client, control = self.control_fixture()
        api.rate_limits = {"rest": 999, "graphql": 999}
        budget = self.actions["DeleteBudget"]()

        def reduce_graphql(current):
            if current.control_reads == 3:
                current.rate_limits["graphql"] = graphql + 1

        def reduce_rest():
            if api.control_reads == 2 and api.control["state"] == "ready":
                # REST 余量随最后一组目标重读返回。GraphQL 响应只更新自己的额度。
                api.rate_limits["rest"] = rest + (1 if action == "run" else 2)

        api.after_control_read = reduce_graphql

        if action == "run":
            target = sample(1, conclusion="cancelled")
            guard = sample(4)
            api.route("GET", "/actions/runs?per_page=100&page=1",
                      reply(200, {"total_count": 2, "workflow_runs": [target, guard]}))
            candidates = self.actions["collect_candidates"](
                client, REPO, TOKEN, NOW, archive_hold([target, guard]))["candidates"]
            endpoint = "/actions/runs/1"
            api.route("GET", endpoint, reply(200, target), reply(200, target), reply(404))
            api.route("GET", "/actions/runs/4", reply(200, guard), reply(200, guard))
            delete = self.actions["delete_candidates"]
            args = client, TOKEN, candidates, True, SCOPE, [4], budget, control
        else:
            body = self.actions["CANONICAL_TEMPLATE"] % ("5", TAG, SHA, TAG.split("-p5-", 1)[1], 17, ARCHIVE_SHA)
            package = {"id": 31, "tag_name": TAG, "name": TAG, "draft": True, "body": body,
                       "created_at": utc(NOW - timedelta(hours=6)),
                       "assets": [{"id": 23, "name": "release-bundle.zip", "size": 17}]}
            ref = {"ref": f"refs/tags/{TAG}", "object": {"type": "commit", "sha": SHA}}
            is_release = action == "handoff_release"
            initial = [package] if is_release else []
            refs = [ref] if not is_release else []
            api.route("GET", "/git/matching-refs/tags/handoff-", reply(200, refs))
            page_cap = self.actions["HANDOFF_PAGE_CAP"]
            for page in range(1, page_cap + 1):
                items = [{"id": page * 100 + offset} for offset in range(100)] if page < page_cap else []
                previous = [reply(200, initial)] * 3 if page == 1 else []
                api.route("GET", f"/releases?per_page=100&page={page}", *previous, reply(200, items))
            tag_state = reply(404) if is_release else reply(200, ref)
            api.route("GET", f"/git/ref/tags/{TAG}", tag_state, tag_state, reply(404))
            candidates = self.actions["collect_handoffs"](client, TOKEN, NOW, set())
            endpoint = "/releases/31" if is_release else f"/git/refs/tags/{TAG}"
            delete = self.actions["delete_handoffs"]
            args = client, TOKEN, candidates, True, budget, control

        api.route("DELETE", endpoint, reply(204))
        self.assertEqual(len(candidates), 1)

        def apply():
            with (patch.object(client, "pace_write", side_effect=reduce_rest),
                  patch.object(self.actions["time"], "sleep"), contextlib.redirect_stdout(io.StringIO())):
                return delete(*args)

        return api, apply, endpoint

    @staticmethod
    def logs_present():
        return reply(302, headers={"location": REDIRECT})

    @staticmethod
    def preview():
        return sample(90, "2026-12-08T10:00:00Z", path=SELF, workflow_id=42, event="workflow_dispatch")

    def frozen(self):
        runs = [sample(1, conclusion="cancelled"), sample(4, "2026-12-08T11:00:00Z")]
        hold = {"run_ids": set(), "archive_fingerprints": {(1, 1): ARCHIVE_FINGERPRINT}}
        result = self.actions["select_logs"](runs, set(), hold, NOW, 90)
        api = FakeApi(self)
        api.route("GET", "/actions/runs/1/logs", self.logs_present())
        plan = self.actions["make_plan"](api, TOKEN, SCOPE, result, self.preview(), NOW, HOLD_SHA, target=1)
        return self.actions["plan_bytes"](plan), plan, result

    def assert_stops(self, call):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as failure:
            call()
        self.assertEqual(failure.exception.code, 1)


if __name__ == "__main__":
    unittest.main()
