"""Runtime failure status display: offline regression for the credential pool.

Covers the behavior shipped for the "Feishu status display" fix:
- reconcile_agent_status / status_remove keep the in-use marker with a health
  suffix on the credential the runtime config still points at, even when it is
  rate limited; other agents' markers and health suffixes survive stripping.
- mark_runtime_failure holds the production workflow lock, re-reads config and
  the full table inside the lock, fails closed on ambiguous identities, never
  touches the new route's marker when a late failure arrives after a switch,
  and writes back only the records it actually changed (stripped-then-target).
- a full sync that auto-switches the main model strips the old record's
  in-use marker afterwards.

Fully offline: every network entry point is patched (and tk / the HTTP retry
helper fail the test if called). Synthetic fixtures only. The workflow lock is
a recording context manager — the real lock file is never touched.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sync_credential_pool.py"
SPEC = importlib.util.spec_from_file_location("sync_runtime_failure_status_test", SCRIPT)
assert SPEC and SPEC.loader
sync = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = sync
SPEC.loader.exec_module(sync)

AGENT = "Hermes(test)"
OTHER_AGENT = "AgentB(test)"
BASE = "https://example.test/v1"
OLD_AK, NEW_AK = "fake-key-old", "fake-key-new"
OLD_MODEL, NEW_MODEL = "synthetic-model-old", "synthetic-model-new"

S_A, S_I, S_R, S_U = sync.S_A, sync.S_I, sync.S_R, sync.S_U


def rec(rid, label, key, model, status, priority="1"):
    return {"record_id": rid, "fields": {
        "Label": label, "Provider": "TEST", "API Key": key, "Base URL": BASE,
        "模型": model, "优先级": priority, "状态": status, "备注": "备注保持"}}


class Harness(unittest.TestCase):
    """Shared offline harness: temp config/auth, recorded writes, mock lock."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmpdir = Path(tmp.name)
        self.cfg_path = tmpdir / "config.yaml"
        self.auth_path = tmpdir / "auth.json"
        self.write_config(OLD_MODEL, OLD_AK)

        self.writes = []
        self.lock_paths = []

        self._patch(sync, "get_runtime_config_path", lambda: self.cfg_path)
        self._patch(sync, "get_agent_name", lambda: AGENT)
        self._patch(sync, "AUTH_JSON", self.auth_path)
        self._patch(sync, "gt", lambda: "fake-token")
        self._patch(sync, "gr", lambda t: [json.loads(json.dumps(r)) for r in self.records])
        self._patch(sync, "us", self._record_write)
        self._patch(sync, "tk", self._fail_network)
        self._patch(sync, "request_with_retry", self._fail_network)
        self._patch(sync, "locked_path", self._mock_lock)

    def _patch(self, obj, name, value):
        patcher = mock.patch.object(obj, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _fail_network(*args, **kwargs):
        raise AssertionError("network entry point must not be called in offline tests")

    @contextlib.contextmanager
    def _mock_lock(self, path, timeout=10):
        self.lock_paths.append(str(path))
        yield

    def _record_write(self, token, rid, s=None, note=None, **kwargs):
        self.writes.append((rid, s, note))
        for r in self.records:
            if r["record_id"] == rid and s is not None:
                r["fields"]["状态"] = s

    def write_config(self, model, key):
        self.cfg_path.write_text(
            f"model:\n  default: {model}\n  base_url: {BASE}\n  api_key: {key}\n",
            encoding="utf-8",
        )

    def run_failure(self, kind="rate_limit", key=OLD_AK, model=OLD_MODEL):
        env = {"HERMES_FAILURE_MODEL": model, "HERMES_FAILURE_BASE_URL": BASE,
               "HERMES_FAILURE_API_KEY": key}
        with mock.patch.dict(os.environ, env):
            sync.mark_runtime_failure(kind)


# ---------- 纯函数语义（原 S1 用例） ----------

class ReconcileSemanticsTests(unittest.TestCase):
    def test_active_rate_limited_keeps_marker_with_suffix(self):
        self.assertEqual(
            sync.reconcile_agent_status(S_R, AGENT, True, False, S_R),
            f"🔄 {AGENT}使用中 {S_R}",
        )

    def test_active_invalid_keeps_marker(self):
        self.assertEqual(
            sync.reconcile_agent_status("❌ 无效", AGENT, True, False, S_I),
            f"🔄 {AGENT}使用中 {S_I}",
        )

    def test_active_with_existing_marker_not_duplicated(self):
        merged = sync.reconcile_agent_status(f"🔄 {AGENT}使用中 {S_R}", AGENT, True, False, S_R)
        self.assertEqual(merged, f"🔄 {AGENT}使用中 {S_R}")
        self.assertEqual(merged.count(AGENT), 1)

    def test_inactive_invalid_still_strips_marker(self):
        self.assertEqual(
            sync.reconcile_agent_status(f"🔄 {AGENT}使用中", AGENT, False, False, S_I), S_I)

    def test_valid_active_adds_marker(self):
        self.assertEqual(sync.reconcile_agent_status(S_R, AGENT, True, True, S_A), f"🔄 {AGENT}使用中")

    def test_valid_inactive_strips_marker(self):
        self.assertEqual(sync.reconcile_agent_status(f"🔄 {AGENT}使用中", AGENT, False, True, S_A), S_A)

    def test_status_remove_leaves_health_suffix_when_empty(self):
        self.assertEqual(sync.status_remove(f"🔄 {AGENT}使用中 {S_R}", AGENT), S_R)

    def test_status_remove_keeps_other_agents_and_suffix(self):
        self.assertEqual(
            sync.status_remove(f"🔄 {AGENT}+{OTHER_AGENT}使用中 {S_R}", AGENT),
            f"🔄 {OTHER_AGENT}使用中 {S_R}",
        )

    def test_status_remove_absent_agent_keeps_status(self):
        self.assertEqual(sync.status_remove(S_I, AGENT), S_I)


# ---------- mark_runtime_failure 并发语义（原 S2/S3 用例） ----------

class MarkRuntimeFailureTests(Harness):
    def setUp(self):
        super().setUp()
        self.records = []

    def test_uses_production_workflow_lock(self):
        self.records = [rec("recT", "目标", OLD_AK, OLD_MODEL, S_R)]
        self.run_failure()
        expected = (Path(__file__).resolve().parents[1] / "scripts"
                    / "credential-pool-sync.workflow.lock")
        self.assertEqual([Path(p) for p in self.lock_paths], [expected])

    def test_current_route_failure_exclusive_and_suffix(self):
        self.records = [
            rec("recT", "目标", OLD_AK, OLD_MODEL, S_R),
            rec("recS", "残留", "fake-key-x", "model-x", f"🔄 {AGENT}使用中"),
            rec("recO", "他人+后缀", "fake-key-y", "model-y",
                f"🔄 {AGENT}+{OTHER_AGENT}使用中 {S_R}"),
        ]
        self.run_failure()
        status = {rid: s for rid, s, _ in self.writes}
        self.assertEqual(status["recT"], f"🔄 {AGENT}使用中 {S_R}")
        self.assertEqual(status["recS"], S_A)
        self.assertEqual(status["recO"], f"🔄 {OTHER_AGENT}使用中 {S_R}")
        # 先清旧标记再写新目标
        self.assertEqual([rid for rid, _, _ in self.writes][-1], "recT")

    def test_late_failure_after_switch_does_not_touch_new_route(self):
        self.records = [
            rec("recOLD", "旧路由", OLD_AK, OLD_MODEL, f"🔄 {AGENT}使用中"),
            rec("recNEW", "新路由", NEW_AK, NEW_MODEL, f"🔄 {AGENT}使用中"),
        ]
        self.write_config(NEW_MODEL, NEW_AK)  # 切换已发生
        self.run_failure(key=OLD_AK, model=OLD_MODEL)
        touched = {rid for rid, _, _ in self.writes}
        self.assertIn("recOLD", touched)
        self.assertNotIn("recNEW", touched)
        old_status = next(s for rid, s, _ in self.writes if rid == "recOLD")
        self.assertNotIn(AGENT, old_status)
        self.assertIn(S_R, old_status)

    def test_duplicate_triple_fails_closed_zero_writes(self):
        self.records = [
            rec("recD1", "重复", OLD_AK, OLD_MODEL, S_A),
            rec("recD2", "重复", OLD_AK, OLD_MODEL, S_A),
        ]
        with self.assertRaises(ValueError):
            self.run_failure()
        self.assertEqual(self.writes, [])

    def test_zero_match_fails_closed(self):
        self.records = [rec("recZ", "无关", "fake-key-z", "model-z", S_A)]
        with self.assertRaises(ValueError):
            self.run_failure()
        self.assertEqual(self.writes, [])


class MinimalWritesTests(Harness):
    """S3 核心最小写入：只写目标与确实被剥标记的行。"""

    def setUp(self):
        super().setUp()
        self.records = [
            rec("recTARGET", "目标", OLD_AK, OLD_MODEL, S_R),
            rec("recSTRAY1", "残留1", "fake-key-1", "model-1", f"🔄 {AGENT}使用中"),
            rec("recOTHER", "他人", "fake-key-2", "model-2", f"🔄 {OTHER_AGENT}使用中"),
            rec("recOTHER2", "他人+后缀", "fake-key-3", "model-3",
                f"🔄 {AGENT}+{OTHER_AGENT}使用中 {S_R}"),
            rec("recPLAIN", "无标记", "fake-key-4", "model-4", S_A),
            rec("recSTRAY2", "残留2", "fake-key-5", "model-5", f"🔄 {AGENT}使用中 {S_I}"),
        ]

    def test_only_target_and_actually_stripped_written(self):
        self.run_failure()
        written = {rid for rid, _, _ in self.writes}
        self.assertEqual(written, {"recTARGET", "recSTRAY1", "recOTHER2", "recSTRAY2"})
        status = {rid: s for rid, s, _ in self.writes}
        self.assertEqual(status["recOTHER2"], f"🔄 {OTHER_AGENT}使用中 {S_R}")
        self.assertEqual(status["recSTRAY2"], S_I)
        self.assertEqual([rid for rid, _, _ in self.writes][-1], "recTARGET")

    def test_no_stray_markers_writes_only_target_and_stripped(self):
        for r in self.records:
            if r["record_id"].startswith("recSTRAY"):
                r["fields"]["状态"] = S_A
        self.run_failure()
        written = {rid for rid, _, _ in self.writes}
        self.assertEqual(written, {"recTARGET", "recOTHER2"})


# ---------- sync 自动切换后清旧标记（原 S2 用例） ----------

class SyncAutoSwitchStripsOldMarkerTests(Harness):
    def test_sync_autoswitch_strips_old_marker(self):
        self.records = [
            rec("recOLD", "旧主模型", OLD_AK, OLD_MODEL, S_R),
            rec("recNEW", "新路由", NEW_AK, NEW_MODEL, S_A),
        ]
        self._patch(sync, "tk", lambda p, ak, bu, m: (
            (False, S_R, "额度已用完", bu) if ak == OLD_AK else (True, S_A, None, bu)))
        switched = []
        self._patch(sync, "update_runtime_main_model",
                    lambda record: switched.append(record) or "cfg-path")
        self._patch(sync, "sync_fallback_providers", lambda *a, **k: None)
        self._patch(sync, "cleanup_custom_providers", lambda: None)
        self._patch(sync, "cleanup_fallback_chain", lambda *a, **k: None)

        sync._sync_unlocked(skip_health_rotate=False)

        old_final = next(
            (s for rid, s, _ in reversed(self.writes) if rid == "recOLD" and s is not None), None)
        self.assertIsNotNone(old_final)
        self.assertNotIn(AGENT, old_final, "切换成功后旧记录不得残留使用中标记")
        self.assertIn(S_R, old_final, "剥除后保留限流健康后缀")
        self.assertTrue(switched, "应发生自动切换")
        # AUTH_JSON 只落在临时目录
        self.assertTrue(str(sync.AUTH_JSON).startswith(str(self.auth_path.parent)))


if __name__ == "__main__":
    unittest.main()
