"""Regression coverage for Claude Code credential-pool UI state changes."""

from __future__ import annotations

import importlib.util
import json
import sys
import time
import unittest
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / "scripts" / "claude_credential_proxy.py"
SPEC = importlib.util.spec_from_file_location("claude_credential_proxy_test", SCRIPT)
assert SPEC and SPEC.loader
proxy = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = proxy
SPEC.loader.exec_module(proxy)


def credential(record_id: str, label: str) -> proxy.Credential:
    return proxy.Credential(record_id, f"key-{record_id}", "https://example.test/v1", "claude-test", 0, label)


class CredentialPoolUiStateTests(unittest.TestCase):
    def _capture_feishu_put(self, pool: proxy.CredentialPool, current_status: str) -> list[object]:
        """Return captured PUT requests while serving one current status."""
        pool._read_record_status = lambda candidate: current_status
        pool._token = lambda: "test-token"
        requests: list[object] = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                return None

            def read(self):
                return b'{"code": 0}'

        original_urlopen = proxy.urlopen
        proxy.urlopen = lambda request, timeout: requests.append(request) or Response()
        self.addCleanup(setattr, proxy, "urlopen", original_urlopen)
        return requests

    def test_f_p01_in_use_credential_is_retained_from_recent_health_cache(self) -> None:
        active = credential("r1", "A")
        pool = proxy.CredentialPool()
        identity = proxy.credential_identity(active)
        pool._known_status[identity] = proxy.CLAUDE_IN_USE_STATUS
        pool._last_probe[identity] = time.time()

        self.assertEqual(pool._health_filter([active]), [active])

    def test_f_p02_probe_success_does_not_overwrite_claude_in_use_status(self) -> None:
        active = credential("r1", "A")
        pool = proxy.CredentialPool()
        pool._known_status[proxy.credential_identity(active)] = proxy.CLAUDE_IN_USE_STATUS
        writes: list[tuple[object, ...]] = []
        pool._write_ui_state = lambda *args: writes.append(args)
        original_forward = proxy.forward
        proxy.forward = lambda *args, **kwargs: (200, {}, b"{}")
        try:
            self.assertEqual(pool._health_filter([active]), [active])
        finally:
            proxy.forward = original_forward

        self.assertEqual(writes, [])

    def test_f_p03_delayed_dashboard_update_preserves_active_marker(self) -> None:
        active = credential("r1", "A")
        pool = proxy.CredentialPool()
        pool._active_record_id = active.record_id
        pool._read_record_status = lambda candidate: proxy.CLAUDE_IN_USE_STATUS
        pool._token = lambda: "test-token"
        requests = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                return None

            def read(self):
                return b'{"code": 0}'

        original_urlopen = proxy.urlopen
        proxy.urlopen = lambda request, timeout: requests.append(request) or Response()
        try:
            pool._write_ui_state(active, "✅ 正常", "delayed health result")
        finally:
            proxy.urlopen = original_urlopen

        payload = json.loads(requests[0].data.decode("utf-8"))
        self.assertEqual(payload["fields"][proxy.FIELD_ALIASES["status"][0]], proxy.CLAUDE_IN_USE_STATUS)

    def test_f_p04_verified_fallback_moves_claude_in_use_marker(self) -> None:
        active = credential("r1", "A")
        standby = credential("r2", "B")
        pool = proxy.CredentialPool()
        pool._credentials = [active, standby]
        pool._by_tier = {0: [active, standby]}
        pool._active_record_id = active.record_id
        pool._probe_credential = lambda candidate: candidate is standby
        writes: list[tuple[object, ...]] = []
        pool._write_ui_state = lambda *args: writes.append(args)

        self.assertIs(pool.current(verify=True), standby)
        self.assertEqual(pool._active_record_id, standby.record_id)
        self.assertEqual(
            [(call[0].label, call[1]) for call in writes],
            [("A", "✅ 正常"), ("B", proxy.CLAUDE_IN_USE_STATUS)],
        )

    def test_f_p05_tier_advance_moves_marker_from_previous_tier(self) -> None:
        active = credential("r1", "A")
        fallback = proxy.Credential("r2", "key-r2", "https://example.test/v1", "claude-test", 1, "B")
        pool = proxy.CredentialPool()
        pool._credentials = [active]
        pool._by_tier = {0: [active], 1: [fallback]}
        pool._active_record_id = active.record_id
        writes: list[tuple[object, ...]] = []
        pool._write_ui_state = lambda *args: writes.append(args)

        self.assertIs(pool.next_after(active), fallback)
        self.assertEqual(pool._active_tier, 1)
        self.assertEqual(pool._active_record_id, fallback.record_id)
        self.assertEqual(
            [(call[0].label, call[1]) for call in writes],
            [("A", "✅ 正常"), ("B", proxy.CLAUDE_IN_USE_STATUS)],
        )

    def test_f_p06_stale_marker_move_is_discarded_after_waiting_for_ui_lock(self) -> None:
        previous = credential("r1", "A")
        stale_candidate = credential("r2", "B")
        newer_candidate = credential("r3", "C")
        pool = proxy.CredentialPool()
        pool._active_record_id = stale_candidate.record_id
        writes: list[tuple[object, ...]] = []
        pool._write_ui_state = lambda *args: writes.append(args)

        class AdvancingUiLock:
            def __enter__(self) -> None:
                pool._active_record_id = newer_candidate.record_id

            def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
                return None

        pool._ui_lock = AdvancingUiLock()
        pool._move_active_in_use(previous, stale_candidate, "stale")

        self.assertEqual(writes, [])

    def test_f_p07_refresh_clears_stale_claude_marker_from_standby(self) -> None:
        active = credential("r1", "A")
        stale = credential("r2", "B")
        pool = proxy.CredentialPool()
        pool._known_status[proxy.credential_identity(stale)] = proxy.CLAUDE_IN_USE_STATUS
        pool._consecutive_successes[proxy.credential_identity(stale)] = proxy.PROBE_SUCCESS_TOLERANCE
        writes: list[tuple[object, ...]] = []
        pool._write_ui_state = lambda *args: writes.append(args)

        pool._sync_dashboard([active, stale], active)

        self.assertEqual(
            [(call[0].label, call[1]) for call in writes],
            [("B", "✅ 正常")],
        )

    def test_f_p08_standby_cleanup_preserves_other_agent_marker(self) -> None:
        standby = credential("r2", "B")
        pool = proxy.CredentialPool()
        requests = self._capture_feishu_put(pool, f"🔄 Hermes+{proxy.CLAUDE_LEGACY_AGENT_NAME}使用中")

        pool._write_ui_state(standby, "✅ 正常", "standby")

        payload = json.loads(requests[0].data.decode("utf-8"))
        self.assertEqual(payload["fields"][proxy.FIELD_ALIASES["status"][0]], "🔄 Hermes使用中")

    def test_f_p09_active_marker_merge_preserves_other_agent_marker(self) -> None:
        active = credential("r1", "A")
        pool = proxy.CredentialPool()
        pool._active_record_id = active.record_id
        requests = self._capture_feishu_put(pool, "🔄 Hermes使用中")

        pool._move_active_in_use(None, active, "request")

        payload = json.loads(requests[0].data.decode("utf-8"))
        self.assertEqual(
            payload["fields"][proxy.FIELD_ALIASES["status"][0]],
            f"🔄 Hermes+{proxy.CLAUDE_AGENT_NAME}使用中",
        )

    def test_f_p10_legacy_token_stripped_from_non_active_standby(self) -> None:
        # P-07: 旧格式 "Claude Code"（无主机名）在非 active 行被剥离并落到 ✅ 正常。
        standby = credential("r2", "B")
        pool = proxy.CredentialPool()
        requests = self._capture_feishu_put(pool, f"🔄 {proxy.CLAUDE_LEGACY_AGENT_NAME}使用中")

        pool._write_ui_state(standby, "✅ 正常", "standby")

        payload = json.loads(requests[0].data.decode("utf-8"))
        self.assertEqual(payload["fields"][proxy.FIELD_ALIASES["status"][0]], "✅ 正常")

    def test_f_p11_legacy_strip_preserves_other_agents_and_other_hosts(self) -> None:
        # P-07: 剥离本代理旧格式 token 时保留其他 Agent 标记（Hermes）与
        # 其他机器按新格式写的标记（Claude Code(他机)），不误清。
        standby = credential("r2", "B")
        pool = proxy.CredentialPool()
        other_host = "Claude Code(OTHER-HOST)"
        current = f"🔄 Hermes+{proxy.CLAUDE_LEGACY_AGENT_NAME}+{other_host}使用中"
        requests = self._capture_feishu_put(pool, current)

        pool._write_ui_state(standby, "✅ 正常", "standby")

        payload = json.loads(requests[0].data.decode("utf-8"))
        self.assertEqual(payload["fields"][proxy.FIELD_ALIASES["status"][0]], f"🔄 Hermes+{other_host}使用中")

    def test_f_p12_active_marker_replaces_legacy_without_double_token(self) -> None:
        # P-07: active 行仍带旧格式 "Claude Code" 标记时，落新标记应替换而非并列双写。
        active = credential("r1", "A")
        pool = proxy.CredentialPool()
        pool._active_record_id = active.record_id
        requests = self._capture_feishu_put(pool, f"🔄 {proxy.CLAUDE_LEGACY_AGENT_NAME}使用中")

        pool._move_active_in_use(None, active, "request")

        payload = json.loads(requests[0].data.decode("utf-8"))
        self.assertEqual(payload["fields"][proxy.FIELD_ALIASES["status"][0]], proxy.CLAUDE_IN_USE_STATUS)

    def test_f_p13_failure_write_replaces_active_marker(self) -> None:
        # F-P1: 失败态必须写穿 is_active 守卫，覆盖 active 行上的"使用中"标记。
        active = credential("r1", "A")
        pool = proxy.CredentialPool()
        pool._active_record_id = active.record_id
        requests = self._capture_feishu_put(pool, proxy.CLAUDE_IN_USE_STATUS)

        pool._write_ui_state(active, "⛔ 限流", "HTTP 429；限流")

        payload = json.loads(requests[0].data.decode("utf-8"))
        self.assertEqual(payload["fields"][proxy.FIELD_ALIASES["status"][0]], "⛔ 限流")

    def test_f_p14_clear_previous_preserves_failure_status(self) -> None:
        # F-P4: 上一凭证最新落库状态为失败态时，不得用"✅ 正常"覆写。
        previous = credential("r1", "A")
        candidate = credential("r2", "B")
        pool = proxy.CredentialPool()
        pool._known_status[proxy.credential_identity(previous)] = "⛔ 限流"
        writes: list[tuple[object, ...]] = []
        pool._write_ui_state = lambda *args: writes.append(args)

        pool._clear_previous_in_use(previous, candidate)

        self.assertEqual(writes, [])

    def test_f_p15_bad_discarded_on_probe_recovery(self) -> None:
        # F-P3a: _bad 凭证探活通过即恢复，不再被 next_after/rotate 长期挡下。
        active = credential("r1", "A")
        pool = proxy.CredentialPool()
        identity = proxy.credential_identity(active)
        pool._bad.add(identity)
        pool._known_status[identity] = "⛔ 限流"
        writes: list[tuple[object, ...]] = []
        pool._write_ui_state = lambda *args: writes.append(args)
        original_forward = proxy.forward
        proxy.forward = lambda *args, **kwargs: (200, {}, b"{}")
        try:
            self.assertEqual(pool._health_filter([active]), [active])
        finally:
            proxy.forward = original_forward

        self.assertNotIn(identity, pool._bad)

    def test_f_p16_dashboard_skips_bad(self) -> None:
        # F-P3b: _bad 中的待命凭证不被 dashboard 写"✅ 正常"翻绿。
        active = credential("r1", "A")
        standby = credential("r2", "B")
        pool = proxy.CredentialPool()
        identity = proxy.credential_identity(standby)
        pool._bad.add(identity)
        pool._consecutive_successes[identity] = proxy.PROBE_SUCCESS_TOLERANCE
        writes: list[tuple[object, ...]] = []
        pool._write_ui_state = lambda *args: writes.append(args)

        pool._sync_dashboard([active, standby], active)

        self.assertEqual(writes, [])

    def test_f_p17_first_refresh_marks_active(self) -> None:
        # F-P2: 首次启动（previous is None）也要补写 active 的"使用中"标记。
        pool = proxy.CredentialPool()
        pool._token = lambda: "test-token"
        record = {
            "record_id": "r1",
            "fields": {
                "API Key": "key-r1",
                "Base URL": "https://example.test/v1",
                "模型": "claude-test",
                "优先级": "0",
                "Label": "A",
                "状态": "",
            },
        }

        class Response:
            def __enter__(self) -> "Response":
                return self

            def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps({"code": 0, "data": {"items": [record], "has_more": False}}).encode()

        original_urlopen = proxy.urlopen
        proxy.urlopen = lambda request, timeout: Response()
        try:
            pool._health_filter = lambda credentials: credentials
            pool._group_by_tier = lambda credentials: {0: list(credentials)}
            writes: list[tuple[object, ...]] = []
            pool._write_ui_state = lambda *args: writes.append(args)

            pool.refresh()
        finally:
            proxy.urlopen = original_urlopen

        self.assertTrue(any(call[1] == proxy.CLAUDE_IN_USE_STATUS for call in writes))

    def test_f_p18_multiple_incomplete_records_all_written(self) -> None:
        # F-P6: 不完整记录按 record_id 构造唯一 identity，去重不再吞掉第二条。
        pool = proxy.CredentialPool()
        writes: list[tuple[object, ...]] = []
        pool._write_ui_state = lambda *args: writes.append(args)

        pool._mark_incomplete_records([("r1", "A"), ("r2", "B")])

        self.assertEqual([call[0].record_id for call in writes], ["r1", "r2"])
        self.assertEqual([call[1] for call in writes], ["⚪ 未配置", "⚪ 未配置"])
        identities = [proxy.credential_identity(call[0]) for call in writes]
        self.assertEqual(len(set(identities)), 2)

    @staticmethod
    def _pool_record(record_id: str, api_key: str = "key-shared", status: str = "") -> dict:
        return {
            "record_id": record_id,
            "fields": {
                "API Key": api_key,
                "Base URL": "https://example.test/v1",
                "模型": "claude-test",
                "优先级": "0",
                "Label": "A",
                "状态": status,
            },
        }

    def test_f_p2_r2_record_id_swap_moves_in_use_marker(self) -> None:
        # F-P2(Round2): 删除 r1 后重建为 r2（Key/URL/模型不变）时，第二轮刷新
        # 仅因 record_id 变化也必须把"使用中"标记迁移到新行；且第二轮唯一状态
        # 写入是 r2 + 使用中。相同 identity 的旧行不会被发 PUT（clear 跳过）。
        pool = proxy.CredentialPool()
        pool._token = lambda: "test-token"
        holder = {"records": [self._pool_record("r1")]}

        class Response:
            def __enter__(self) -> "Response":
                return self

            def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps({"code": 0, "data": {"items": holder["records"], "has_more": False}}).encode()

        original_urlopen = proxy.urlopen
        proxy.urlopen = lambda request, timeout: Response()
        try:
            pool._health_filter = lambda credentials: credentials
            pool._group_by_tier = lambda credentials: {0: list(credentials)}

            writes_first: list[tuple[object, ...]] = []
            pool._write_ui_state = lambda *args: writes_first.append(args)
            pool.refresh()
            self.assertEqual(pool._active_record_id, "r1")
            self.assertEqual(
                [(call[0].record_id, call[1]) for call in writes_first],
                [("r1", proxy.CLAUDE_IN_USE_STATUS)],
            )

            holder["records"] = [self._pool_record("r2")]
            writes_second: list[tuple[object, ...]] = []
            pool._write_ui_state = lambda *args: writes_second.append(args)
            pool.refresh()
        finally:
            proxy.urlopen = original_urlopen

        self.assertEqual(pool._active_record_id, "r2")
        self.assertEqual(
            [(call[0].record_id, call[1]) for call in writes_second],
            [("r2", proxy.CLAUDE_IN_USE_STATUS)],
        )

    def test_f_p3_r2_pending_failure_closed_loop_recovery(self) -> None:
        # F-P3(Round2) 闭环：失败 PUT 失败产生 pending → 重放失败态成功（cached/
        # live 与目标不一致时确有 PUT，备注原样保留）→ pending 清、_bad 留 →
        # 2xx 探活及恢复写成功 → _bad 清并重新可选。
        active = credential("r1", "A")
        pool = proxy.CredentialPool()
        identity = proxy.credential_identity(active)

        def failing_write(*_args: object) -> None:
            raise RuntimeError("feishu down")

        pool._write_ui_state = failing_write
        pool.mark_failure(active, 429, "quota gone")
        self.assertEqual(
            pool._pending_status["r1"],
            (identity, "⛔ 限流", "HTTP 429；quota gone"),
        )
        self.assertIn(identity, pool._bad)

        del pool._write_ui_state
        requests = self._capture_feishu_put(pool, proxy.CLAUDE_IN_USE_STATUS)
        pool._known_status[identity] = "✅ 正常"
        pool._known_note[identity] = "Claude Code 凭证池待命"

        pool._replay_pending_failures([active])

        self.assertEqual(len(requests), 1)
        payload = json.loads(requests[0].data.decode("utf-8"))
        self.assertEqual(payload["fields"][proxy.FIELD_ALIASES["status"][0]], "⛔ 限流")
        self.assertEqual(payload["fields"][proxy.FIELD_ALIASES["note"][0]], "HTTP 429；quota gone")
        self.assertEqual(pool._pending_status, {})
        self.assertIn(identity, pool._bad)
        self.assertEqual(pool._known_status[identity], "⛔ 限流")

        pool._last_probe[identity] = 0.0
        pool._active_record_id = "r1"
        recoveries: list[tuple[object, ...]] = []
        pool._write_ui_state = lambda *args: recoveries.append(args)
        original_forward = proxy.forward
        proxy.forward = lambda *args, **kwargs: (200, {}, b"{}")
        try:
            self.assertEqual(pool._health_filter([active]), [active])
        finally:
            proxy.forward = original_forward

        self.assertNotIn(identity, pool._bad)
        self.assertNotIn(identity, pool._pending_identities())
        self.assertEqual(
            [(call[0].record_id, call[1]) for call in recoveries],
            [("r1", proxy.CLAUDE_IN_USE_STATUS)],
        )

    def test_f_p3_r2_recovery_write_failure_keeps_unselectable(self) -> None:
        # F-P3(Round2): 恢复写失败时 _bad 保留，凭证继续不可选。
        standby = credential("r1", "A")
        pool = proxy.CredentialPool()
        identity = proxy.credential_identity(standby)
        pool._bad.add(identity)
        pool._known_status[identity] = "⛔ 限流"

        def failing_write(*_args: object) -> None:
            raise RuntimeError("feishu down")

        pool._write_ui_state = failing_write
        original_forward = proxy.forward
        proxy.forward = lambda *args, **kwargs: (200, {}, b"{}")
        try:
            healthy = pool._health_filter([standby])
        finally:
            proxy.forward = original_forward

        self.assertEqual(healthy, [standby])
        self.assertIn(identity, pool._bad)
        self.assertEqual(
            [c for c in healthy if proxy.credential_identity(c) not in pool._bad],
            [],
        )

    def test_f_p3_r2_refresh_prefers_selectable_same_tier(self) -> None:
        # F-P3(Round2): 同档旧 active 已是 _bad 时，刷新选择同档正常行并迁移
        # "使用中"标记；运行候选（_credentials/_by_tier）不再包含坏行，且坏行
        # 不被任何 UI 写触碰。
        pool = proxy.CredentialPool()
        pool._token = lambda: "test-token"
        records = [
            self._pool_record("r1", api_key="key-bad", status="⛔ 限流"),
            self._pool_record("r2", api_key="key-good"),
        ]

        class Response:
            def __enter__(self) -> "Response":
                return self

            def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps({"code": 0, "data": {"items": records, "has_more": False}}).encode()

        bad_cred = proxy.Credential("r1", "key-bad", "https://example.test/v1", "claude-test", 0, "A")
        good_cred = proxy.Credential("r2", "key-good", "https://example.test/v1", "claude-test", 0, "A")
        bad_id = proxy.credential_identity(bad_cred)
        pool._credentials = [bad_cred]
        pool._by_tier = {0: [bad_cred]}
        pool._index = 0
        pool._active_record_id = "r1"
        pool._bad.add(bad_id)
        pool._known_status[bad_id] = "⛔ 限流"
        pool._last_probe[bad_id] = time.time()

        original_urlopen = proxy.urlopen
        original_forward = proxy.forward
        proxy.urlopen = lambda request, timeout: Response()
        proxy.forward = lambda *args, **kwargs: (200, {}, b"{}")
        writes: list[tuple[object, ...]] = []
        pool._write_ui_state = lambda *args: writes.append(args)
        try:
            pool.refresh()
        finally:
            proxy.urlopen = original_urlopen
            proxy.forward = original_forward

        self.assertEqual(pool._active_record_id, "r2")
        self.assertEqual(pool._credentials, [good_cred])
        self.assertEqual(pool._by_tier, {0: [good_cred]})
        self.assertTrue(writes)
        for call in writes:
            self.assertNotEqual(call[0].record_id, "r1")
        self.assertEqual(
            writes[-1],
            (good_cred, proxy.CLAUDE_IN_USE_STATUS, "定时刷新切换成功；当前模型：claude-test"),
        )

    def test_forward_replaces_cli_user_agent_with_cloudflare_compatible_agent(self) -> None:
        active = credential("r1", "A")
        captured = []

        class Response:
            status = 200
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                return None

            def read(self, *_args):
                return b"{}"

        original_urlopen = proxy.urlopen
        proxy.urlopen = lambda request, timeout: captured.append(request) or Response()
        try:
            proxy.forward(active, "/v1/chat/completions", b'{"model":"test"}', {"User-Agent": "Python-urllib/3"})
        finally:
            proxy.urlopen = original_urlopen

        self.assertEqual(captured[0].get_header("User-agent"), proxy.UPSTREAM_USER_AGENT)


if __name__ == "__main__":
    unittest.main()
