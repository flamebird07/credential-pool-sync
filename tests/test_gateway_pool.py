"""Offline regressions for Hermes gateway and scheduled pool selection."""
import io
import json
import os
from unittest import mock
from urllib.error import HTTPError

import yaml
from test_runtime_failure_status import Harness, rec, sync, OLD_AK, OLD_MODEL, NEW_AK, NEW_MODEL, BASE, S_A, S_R


probe_route = sync.tk

class PoolRouting(Harness):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for key in ("FEISHU_BITABLE_APP_TOKEN", "FEISHU_BITABLE_TABLE_ID", "HERMES_POOL_FAILED_ROUTES"):
            os.environ.pop(key, None)
        self._patch(sync.time, "sleep", lambda _: None)
        self._patch(sync, "cleanup_custom_providers", lambda: None)
        self._patch(sync, "cleanup_fallback_chain", lambda *a: None)

    def test_document_and_table_are_atomic(self):
        self.cfg_path.write_text("credential_pool_sync: {app_token: base, table_id: table}", encoding="utf8")
        os.environ["FEISHU_BITABLE_APP_TOKEN"] = "unrelated"
        self.assertEqual(sync.load_bitable_ids(), ("base", "table"))
        os.environ["FEISHU_BITABLE_TABLE_ID"] = "explicit"
        self.assertEqual(sync.load_bitable_ids(), ("unrelated", "explicit"))

    def test_incomplete_sources_are_not_combined(self):
        self.cfg_path.write_text("credential_pool_sync: {app_token: base}\nfeishu: {table_id: table}", encoding="utf8")
        with self.assertRaises(RuntimeError):
            sync.load_bitable_ids()

    def test_realtime_success_and_non_message_responses(self):
        for body in (b'{"status_message":"Success.","status_name":"Success"}',
                     b'{"choices":[]}', b'{"error":{"message":"unavailable"}}', b'<html>'):
            self._patch(sync, "_health_request", lambda *a, **k: (200, body))
            self.assertFalse(probe_route("custom", OLD_AK, BASE, OLD_MODEL)[0])

    def test_quota_403_is_not_invalid_key(self):
        def blocked(*a, **k):
            raise HTTPError(BASE, 403, "", {}, io.BytesIO(b'{"error":{"code":"insufficient_quota"}}'))
        self._patch(sync, "_health_request", blocked)
        self.assertEqual(probe_route("custom", OLD_AK, BASE, OLD_MODEL)[1], S_R)

    def test_failure_skips_exact_key_and_promotes_lower_tier_without_self_fallback(self):
        self.records = [rec("a", "a", OLD_AK, OLD_MODEL, S_A, "0"),
                        rec("b", "b", NEW_AK, OLD_MODEL, S_A, "8")]
        os.environ["HERMES_POOL_FAILED_ROUTES"] = json.dumps([[OLD_AK, BASE, OLD_MODEL, "rate_limit"]])
        probe = mock.Mock(return_value=(True, S_A, None, BASE + "/chat/completions"))
        self._patch(sync, "tk", probe)
        sync._sync_unlocked()
        self.assertEqual([c.args[1] for c in probe.call_args_list], [NEW_AK])
        config = yaml.safe_load(self.cfg_path.read_text(encoding="utf8"))
        self.assertEqual(config["model"]["api_key"], NEW_AK)
        self.assertFalse(config.get("fallback_providers"))
        self.assertIn(S_R, self.records[0]["fields"]["状态"])

    def test_all_failed_no_unverified_fallback(self):
        self.records = [rec("a", "a", OLD_AK, OLD_MODEL, S_A), rec("b", "b", NEW_AK, NEW_MODEL, S_A)]
        self._patch(sync, "tk", lambda *a: (False, sync.S_U, "missing chat message", BASE))
        sync._sync_unlocked()
        self.assertFalse(yaml.safe_load(self.cfg_path.read_text(encoding="utf8")).get("fallback_providers"))
