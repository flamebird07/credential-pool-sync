"""Regression coverage for disable_claude_credential_pool hostname-marker matching."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path


SCRIPTS = Path(__file__).parents[1] / "scripts"

PROXY_SPEC = importlib.util.spec_from_file_location("claude_credential_proxy", SCRIPTS / "claude_credential_proxy.py")
assert PROXY_SPEC and PROXY_SPEC.loader
proxy = importlib.util.module_from_spec(PROXY_SPEC)
sys.modules[PROXY_SPEC.name] = proxy
PROXY_SPEC.loader.exec_module(proxy)

DISABLE_SPEC = importlib.util.spec_from_file_location("disable_claude_credential_pool", SCRIPTS / "disable_claude_credential_pool.py")
assert DISABLE_SPEC and DISABLE_SPEC.loader
disable = importlib.util.module_from_spec(DISABLE_SPEC)
sys.modules[DISABLE_SPEC.name] = disable
DISABLE_SPEC.loader.exec_module(disable)


class DisableClaudeCredentialPoolTests(unittest.TestCase):
    def test_disable_matches_hostname_marker(self) -> None:
        # F-P5: 只重置本机（当前主机名）与遗留旧格式的标记，其他机器/Hermes 不误清。
        self.assertTrue(disable._is_proxy_status(f"🔄 {proxy.CLAUDE_AGENT_NAME}使用中"))
        self.assertTrue(disable._is_proxy_status("🔄 Claude Code 使用中"))
        self.assertFalse(disable._is_proxy_status("🔄 Claude Code(OTHER-HOST)使用中"))


class ResetTableStatusesTests(unittest.TestCase):
    """F-P5(Round2): 捕获 reset_table_statuses 的最终 PUT，验证组合标记只剥离
    本代理两种名字、共享行不写备注、计数只统计落为空闲的行。"""

    def _run_reset(self, statuses: list[str]) -> list[tuple[str, str, dict | None]]:
        records = [
            {"record_id": f"r{index}", "fields": {"状态": status}}
            for index, status in enumerate(statuses)
        ]
        calls: list[tuple[str, str, dict | None]] = []

        def fake_bitable(token: str, path: str, method: str = "GET", payload: dict | None = None) -> dict:
            calls.append((path, method, payload))
            if method == "GET":
                return {"items": records, "has_more": False}
            return {}

        original_token = disable.feishu_token
        original_bitable = disable.bitable
        disable.feishu_token = lambda: "test-token"
        disable.bitable = fake_bitable
        try:
            disable.reset_table_statuses("app-token", "table-id")
        finally:
            disable.feishu_token = original_token
            disable.bitable = original_bitable
        return [call for call in calls if call[1] == "PUT"]

    def test_own_host_marker_resets_to_idle_with_note(self) -> None:
        # 本机-only：整格回到空闲并沿用"代理已停用"备注。
        puts = self._run_reset([f"🔄 {proxy.CLAUDE_AGENT_NAME}使用中"])
        self.assertEqual(len(puts), 1)
        fields = puts[0][2]["fields"]
        self.assertEqual(fields["状态"], "⚪ 空闲")
        self.assertEqual(fields["备注"], "Claude Code 代理已停用")

    def test_combined_marker_keeps_other_agents_without_note(self) -> None:
        # 本机 + Hermes + 他机：仅剥离本代理两种标记，剩余组合原样保留且不含备注。
        status = f"🔄 {proxy.CLAUDE_AGENT_NAME}+Hermes+Claude Code(OTHER-HOST)使用中"
        puts = self._run_reset([status])
        self.assertEqual(len(puts), 1)
        fields = puts[0][2]["fields"]
        self.assertEqual(fields["状态"], "🔄 Hermes+Claude Code(OTHER-HOST)使用中")
        self.assertNotIn("备注", fields)

    def test_legacy_combo_keeps_hermes_without_note(self) -> None:
        # 遗留旧格式 + Hermes：剥离旧格式后仍剩 Hermes，只回写剩余组合、无备注。
        puts = self._run_reset([f"🔄 {proxy.CLAUDE_LEGACY_AGENT_NAME}+Hermes使用中"])
        self.assertEqual(len(puts), 1)
        fields = puts[0][2]["fields"]
        self.assertEqual(fields["状态"], "🔄 Hermes使用中")
        self.assertNotIn("备注", fields)

    def test_foreign_or_manual_statuses_are_untouched(self) -> None:
        # Hermes-only / 他机-only / 未知人工状态：继续不处理，无任何 PUT。
        puts = self._run_reset([
            "🔄 Hermes使用中",
            "🔄 Claude Code(OTHER-HOST)使用中",
            "🚫 人工停用",
        ])
        self.assertEqual(puts, [])

    def test_proxy_lifecycle_statuses_return_to_idle(self) -> None:
        # 代理自有的失败/正常/未配置状态与旧格式标记：按原语义回到空闲并带备注。
        puts = self._run_reset([
            "⛔ 限流", "⚠️ 额度耗尽", "❌ 无效", "❌ Claude 不兼容",
            "⚠️ 不可用", "✅ 正常", "⚪ 未配置",
            f"🔄 {proxy.CLAUDE_LEGACY_AGENT_NAME}使用中",
        ])
        self.assertEqual(len(puts), 8)
        for _path, _method, payload in puts:
            fields = payload["fields"]
            self.assertEqual(fields["状态"], "⚪ 空闲")
            self.assertEqual(fields["备注"], "Claude Code 代理已停用")


if __name__ == "__main__":
    unittest.main()
