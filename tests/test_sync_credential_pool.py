"""Regression coverage for OpenCode and SiliconFlow credential probing."""

from __future__ import annotations

import importlib.util
import io
import sys
import unittest
from pathlib import Path
from urllib.error import HTTPError


SCRIPT = Path(__file__).parents[1] / "scripts" / "sync_credential_pool.py"
SPEC = importlib.util.spec_from_file_location("sync_credential_pool_test", SCRIPT)
assert SPEC and SPEC.loader
sync = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = sync
SPEC.loader.exec_module(sync)


class OpenCodeAndSiliconFlowTests(unittest.TestCase):
    def test_opencode_uses_exact_configured_route_and_browser_user_agent(self) -> None:
        base_url = "https://opencode.ai/zen/go/v1/chat/completions"
        self.assertEqual(sync.try_url_variants(base_url), ["https://opencode.ai/zen/go/v1"])
        self.assertEqual(sync.endpoint_candidates(base_url, "open code"), [base_url])

        captured = []
        original_request = sync._health_request
        sync._health_request = lambda request, timeout: (captured.append(request) or (200, b'{"choices":[{"message":{"role":"assistant","content":"ok"}}]}'))
        try:
            self.assertEqual(sync.tk("open code", "key", base_url, "ox-alpha-free")[0], True)
        finally:
            sync._health_request = original_request

        self.assertEqual(captured[0].get_header("User-agent"), sync.UPSTREAM_USER_AGENT)

    def test_siliconflow_messages_route_is_probed_as_anthropic(self) -> None:
        base_url = "https://api.siliconflow.cn/v1/messages"
        self.assertEqual(sync.endpoint_candidates(base_url, "siliconflow"), [base_url])

        captured = []
        original_request = sync._health_request
        sync._health_request = lambda request, timeout: (captured.append(request) or (200, b'{"type":"message","content":[]}'))
        try:
            self.assertEqual(sync.tk("siliconflow", "key", base_url, "zai-org/GLM-4.5V")[0], True)
        finally:
            sync._health_request = original_request

        headers = {name.lower(): value for name, value in captured[0].header_items()}
        self.assertEqual(headers["x-api-key"], "key")
        self.assertNotIn("authorization", headers)

    def test_402_balance_is_rate_limited_but_other_402_is_not_key_invalid(self) -> None:
        base_url = "https://api.siliconflow.cn/v1/messages"
        original_request = sync._health_request
        sync._health_request = lambda request, timeout: (_ for _ in ()).throw(
            HTTPError(request.full_url, 402, "Payment Required", {}, io.BytesIO(b'{"code":30001,"message":"account balance is insufficient"}'))
        )
        try:
            valid, status, error, _ = sync.tk("siliconflow", "key", base_url, "zai-org/GLM-4.5V")
        finally:
            sync._health_request = original_request

        self.assertFalse(valid)
        self.assertEqual(status, sync.S_R)
        self.assertIn("balance", error)
        self.assertEqual(sync.health_status(False, sync.S_U, "HTTP 402: payment restriction"), sync.S_U)
        self.assertEqual(sync.health_status(False, sync.S_U, "HTTP 402: balance is insufficient"), sync.S_R)

    def test_provider_labels_remain_distinct_in_hermes_custom_pool(self) -> None:
        self.assertEqual(sync._hermes_pool_key("open code"), "custom:open-code")
        self.assertEqual(sync._hermes_pool_key("siliconflow"), "custom:siliconflow")

    def test_active_tier_stops_before_unneeded_balance_limited_tier(self) -> None:
        records = {tier: [] for tier in range(10)}
        records[0] = [{"provider": "open code", "label": "open", "api_key": "a", "base_url": "https://open", "model": "ox", "record_id": "r0", "status": ""}]
        records[1] = [{"provider": "minimax", "label": "mini", "api_key": "b", "base_url": "https://mini", "model": "mini", "record_id": "r1", "status": ""}]
        records[2] = [{"provider": "siliconflow", "label": "sf", "api_key": "c", "base_url": "https://sf", "model": "glm", "record_id": "r2", "status": ""}]
        calls = []
        original_tk = sync.tk

        def fake_tk(provider, *_args):
            calls.append(provider)
            return (provider == "minimax", sync.S_A if provider == "minimax" else sync.S_I, None, "https://used")

        sync.tk = fake_tk
        try:
            tier, active, *_ = sync.collect_active_tier(
                records, current_identity=("", "", ""), agent_name="Hermes"
            )
        finally:
            sync.tk = original_tk

        self.assertEqual(tier, 1)
        self.assertEqual([record["label"] for record in active], ["mini"])
        self.assertEqual(calls, ["open code", "minimax"])


if __name__ == "__main__":
    unittest.main()
