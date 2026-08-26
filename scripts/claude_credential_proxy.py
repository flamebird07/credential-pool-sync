#!/usr/bin/env python3
"""Claude Code credential-pool proxy v7.27.0.

The proxy keeps one stable local endpoint for Claude Code.  It reads its own
Feishu Bitable (never Hermes' table) and retries a request with the next
credential when the upstream rejects a key for quota/billing/rate
limit reasons.
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


FEISHU_API = "https://open.feishu.cn/open-apis"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 21435
RETRYABLE_STATUS = {402, 403, 429}
QUOTA_WORDS = ("quota", "balance", "billing", "insufficient", "credit", "额度", "余额", "欠费", "限流", "rate limit")
FIELD_ALIASES = {
    "api_key": ("API Key", "APIKEY", "Api Key"),
    "base_url": ("Base URL", "BaseURL", "Endpoint"),
    "model": ("模型", "Model"),
    "priority": ("优先级", "Priority"),
    "status": ("状态", "Status"),
    "note": ("备注", "Notes", "Note"),
    "label": ("Label", "标签"),
}
PROBE_MODEL = "__probe__"  # DEPRECATED: 仅作 credential.model 空值兜底，不再用于探活体主体
PROBE_TIMEOUT = 10
PROBE_INTERVAL_HEALTHY = 1500  # 健康凭证每 25 分钟重新探活一次（仅 UI 状态用，真实切换前会再实时检测）
PROBE_INTERVAL_DEGRADED = 120  # 探活失败凭证每 2 分钟重试一次（快速恢复，避免“不兼容”长时间残留）
PROBE_FAIL_TOLERANCE = 2  # 任意凭证连续失败达到该次数才降级写坏状态，避免瞬时抖动
PROBE_SUCCESS_TOLERANCE = 1  # 恢复对称容错：连续成功达到该次数才写回"✅ 正常"（1=立即恢复，因失败方向已有容错防抖动）
CLAUDE_MODEL_KEYWORDS = ("claude", "sonnet", "opus", "haiku", "fable", "mythos", "glm", "zai-org", "deepseek")
CLAUDE_AGENT_NAME = f"Claude Code({socket.gethostname()})"  # P-07: 标注主机名，区分多台机器的"使用中"标记
CLAUDE_LEGACY_AGENT_NAME = "Claude Code"  # P-07 前本代理写入的旧格式标记（无主机名），迁移时作为自身遗留剥离
CLAUDE_IN_USE_STATUS = f"🔄 {CLAUDE_AGENT_NAME}使用中"
# 代理写入的失败态：必须覆盖 active 行上的"使用中"标记，不能被子 is_active 守卫吞掉
FAILURE_STATUSES = {"⛔ 限流", "⚠️ 额度耗尽", "❌ 无效", "❌ Claude 不兼容", "⚠️ 不可用"}
UPSTREAM_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
CONFIG_PATH = Path(os.getenv("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "ClaudeCodeCredentialPool" / "config.json"


def local_config() -> dict[str, str]:
    """Read the wizard-created local configuration without ever logging it."""
    try:
        content = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return content if isinstance(content, dict) else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}


def hermes_config() -> dict[str, str]:
    """Reuse the locally configured Hermes Feishu bot; never ask for it again."""
    path = Path(os.getenv("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "hermes" / "config.yaml"
    try:
        import yaml
        config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        feishu = ((config.get("platforms") or {}).get("feishu") or {}).get("extra") or {}
        if not feishu:
            feishu = (config.get("secrets") or {}).get("feishu") or config.get("feishu") or {}
        return {
            "CLAUDE_POOL_FEISHU_APP_ID": str(feishu.get("app_id") or feishu.get("appId") or ""),
            "CLAUDE_POOL_FEISHU_APP_SECRET": str(feishu.get("app_secret") or feishu.get("appSecret") or ""),
            "CLAUDE_POOL_FEISHU_BITABLE_APP_TOKEN": str((config.get("credential_pool_sync") or {}).get("bitable_app_token") or ""),
        }
    except Exception:
        return {}


def env(name: str, required: bool = True) -> str:
    value = os.getenv(name, "").strip() or str(local_config().get(name, "")).strip() or str(hermes_config().get(name, "")).strip()
    if required and not value:
        raise RuntimeError(f"Missing environment variable: {name}")
    return value


def field(fields: dict[str, Any], name: str, default: str = "") -> str:
    for alias in FIELD_ALIASES[name]:
        value = fields.get(alias)
        if value is None:
            continue
        if isinstance(value, list):
            return "".join(
                str(item.get("text", "")) if isinstance(item, dict) else str(item) for item in value
            ).strip()
        return str(value).strip()
    return default


def is_in_use_by_agent(status: str, agent_name: str) -> bool:
    """Return True iff the status string contains the given Agent usage marker."""
    match = re.match(r"^🔄 (.+?)使用中", status or "")
    if not match:
        return False
    return agent_name in [name.strip() for name in match.group(1).split("+")]


def _agents(status: str) -> list[str]:
    """Extract Agent names from a multi-Agent usage marker string.

    The strip() + drop-empty ensures both the canonical ``"🔄 Claude Code 使用中"``
    (with the space that ``CLAUDE_IN_USE_STATUS`` ships) and the post-merge form
    ``"🔄 Claude Code使用中"`` (no space, written by ``_status_add``) parse into
    the same ``"Claude Code"`` name; ``_status_remove`` then compares cleanly.
    """
    match = re.fullmatch(r"🔄 (.+)使用中", status or "")
    if not match:
        return []
    return [name.strip() for name in match.group(1).split("+") if name.strip()]


def _status_add(status: str, agent_name: str) -> str:
    """Add Agent name to the status, preserving deduplication and order.

    Always emit the canonical format ``"🔄 a+b使用中"`` (no space before 使用中)
    so a subsequent add or remove does not flip the wire format.
    """
    names = list(dict.fromkeys(_agents(status) + [agent_name]))
    return f"🔄 {'+'.join(names)}使用中"


def _status_remove(status: str, agent_name: str) -> str:
    """Remove Agent name from the status; return the empty marker if no Agent remains."""
    names = [name for name in _agents(status) if name != agent_name]
    if names:
        return f"🔄 {'+'.join(names)}使用中"
    return ""


def feishu_token() -> str:
    payload = json.dumps({"app_id": env("CLAUDE_POOL_FEISHU_APP_ID"), "app_secret": env("CLAUDE_POOL_FEISHU_APP_SECRET")}).encode()
    request = Request(f"{FEISHU_API}/auth/v3/app_access_token/internal", data=payload, headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(request, timeout=15) as response:
        data = json.loads(response.read())
    if data.get("code") != 0:
        raise RuntimeError(f"Feishu authentication failed: {data.get('msg', 'unknown error')}")
    return data["app_access_token"]


@dataclass(frozen=True)
class Credential:
    record_id: str
    api_key: str
    base_url: str
    model: str
    priority: int
    label: str


def credential_identity(credential: Credential) -> tuple[str, str, str]:
    """Match Hermes' credential identity: API key + normalized URL + lowered model."""
    return (
        credential.api_key.strip(),
        credential.base_url.rstrip("/").strip().lower(),
        credential.model.strip().lower(),
    )


CredentialIdentity = tuple[str, str, str]


def _import_priority():
    """Import the Hermes-side priority() normaliser lazily to avoid hard-coding the
    0-9 tier scale in two places. Returns the function or None if the helper
    module is unavailable (e.g. running standalone without Hermes on PATH)."""
    try:
        from sync_credential_pool import priority as _normalise  # type: ignore
    except Exception:
        return None
    return _normalise


_NORMALISE_PRIORITY = _import_priority()


def _normalise_priority(value: Any) -> int:
    """Clamp text/numeric/rich-text Feishu priority into the 0-9 tier range."""
    if _NORMALISE_PRIORITY is not None:
        try:
            return _NORMALISE_PRIORITY(value)
        except Exception:
            pass
    if isinstance(value, list):
        text = "".join(
            str(item.get("text", "")) if isinstance(item, dict) else str(item) for item in value
        )
    elif isinstance(value, dict):
        text = str(value.get("text") or "")
    else:
        text = value
    try:
        numeric = float(text)
        if not numeric.is_integer():
            return 9
        p = int(numeric)
    except (TypeError, ValueError):
        return 9
    if not 0 <= p <= 9:
        return 9
    return p


class CredentialPool:
    def __init__(self) -> None:
        self.app_token = env("CLAUDE_POOL_FEISHU_BITABLE_APP_TOKEN")
        self.table_id = env("CLAUDE_POOL_FEISHU_BITABLE_TABLE_ID")
        self.control_token = os.getenv("CLAUDE_POOL_CONTROL_TOKEN", "").strip()
        self._credentials: list[Credential] = []
        self._incomplete_records: list[tuple[str, str]] = []
        self._degraded: list[Credential] = []
        self._known_status: dict[CredentialIdentity, str] = {}
        self._known_note: dict[CredentialIdentity, str] = {}
        self._known_incomplete: set[str] = set()
        self._pending_status: dict[str, tuple[CredentialIdentity, str, str]] = {}
        self._record_identities: dict[str, CredentialIdentity] = {}
        self._bad: set[CredentialIdentity] = set()
        self._index = 0
        self._active_tier: int = 0
        self._by_tier: dict[int, list[Credential]] = {}
        self._active_record_id: str = ""
        self._token_cache: str = ""
        self._token_ts: float = 0.0
        self._lock = threading.RLock()
        self._ui_lock = threading.RLock()
        self._last_probe: dict[CredentialIdentity, float] = {}
        self._consecutive_failures: dict[CredentialIdentity, int] = {}
        self._consecutive_successes: dict[CredentialIdentity, int] = {}
        self._auth_override: dict[CredentialIdentity, str] = {}

    def _token(self) -> str:
        """Reuse the Feishu app_access_token (valid ~2h) for ~110 minutes."""
        now = time.time()
        if not self._token_cache or now - self._token_ts > 6600:
            self._token_cache = feishu_token()
            self._token_ts = now
        return self._token_cache

    def refresh(self) -> list[Credential]:
        token = self._token()
        records: list[dict[str, Any]] = []
        page_token = ""
        while True:
            suffix = f"?page_size=500&page_token={page_token}" if page_token else "?page_size=500"
            request = Request(f"{FEISHU_API}/bitable/v1/apps/{self.app_token}/tables/{self.table_id}/records{suffix}", headers={"Authorization": f"Bearer {token}"})
            with urlopen(request, timeout=20) as response:
                result = json.loads(response.read())
            if result.get("code") != 0:
                raise RuntimeError(f"Feishu read failed: {result.get('msg', 'unknown error')}")
            data = result.get("data") or {}
            records.extend(data.get("items") or [])
            if not data.get("has_more"):
                break
            page_token = data.get("page_token", "")
        credentials = []
        incomplete_records: list[tuple[str, str]] = []
        parsed_identities: dict[str, CredentialIdentity] = {}
        for record in records:
            fields = record.get("fields") or {}
            api_key, base_url = field(fields, "api_key"), field(fields, "base_url")
            if not api_key or api_key == "***" or not base_url:
                record_id = str(record.get("record_id") or "")
                if record_id:
                    incomplete_records.append((record_id, field(fields, "label") or field(fields, "model")))
                continue
            priority = _normalise_priority(field(fields, "priority", "9"))
            status = field(fields, "status").lower()
            # Only rows the user manually disabled stay out of the pool.  Bad
            # states the proxy wrote itself ("❌ 无效" / "⚠️ 额度耗尽") are probed
            # again every cycle so they can auto-recover instead of being locked.
            if any(word in status for word in ("停用", "disabled")):
                continue
            record_id = str(record.get("record_id") or "")
            credential = Credential(
                record_id, api_key, base_url.rstrip("/"), field(fields, "model"), priority, field(fields, "label")
            )
            identity = credential_identity(credential)
            parsed_identities[record_id] = identity
            # 重启后恢复内存状态记忆：已健康凭证按 1500s 间隔探活、避免 _sync_dashboard
            # 对全量待命凭证误写"✅ 正常"；坏状态凭证保持降级间隔（120s）以便快速恢复（P10-OS）。
            # 状态键已经是 identity：同一 record_id 改了 API Key/Base URL/模型后，
            # 历史状态独立迁移到新 identity，不会跨记录污染。
            with self._lock:
                status_text = field(fields, "status")
                if status_text:
                    self._known_status.setdefault(identity, status_text)
            credentials.append(credential)
        credentials.sort(key=lambda item: item.priority)
        self._migrate_state_keys(parsed_identities)
        self._replay_pending_failures(credentials)
        healthy = self._health_filter(credentials)
        if not healthy:
            raise RuntimeError("No healthy credentials in the Claude Code Feishu table")
        with self._lock:
            previous = self._credentials[self._index] if self._credentials else None
            previous_record_id = previous.record_id if previous else ""
            pending_ids = self._pending_identities()
            # F-P3(Round2)：运行候选（_by_tier/_credentials）只来自
            # selectable_by_tier——已过滤 _bad 与 pending identity，保证坏行
            # 不再作为 active 或轮转候选；完整 healthy 仅用于本轮探活结果和
            # dashboard 展示。
            selectable_by_tier = self._group_by_tier([
                c for c in healthy
                if credential_identity(c) not in self._bad
                and credential_identity(c) not in pending_ids
            ])
            selectable_tier = self._select_active_tier(selectable_by_tier, set())
            if selectable_tier < 0:
                raise RuntimeError("No selectable credentials in the Claude Code Feishu table")
            current_tier_has_usable = self._active_tier in selectable_by_tier
            active_tier = self._active_tier if current_tier_has_usable else selectable_tier
            self._by_tier = selectable_by_tier
            self._active_tier = active_tier
            self._incomplete_records = incomplete_records
            current_identity = credential_identity(self._credentials[self._index]) if self._credentials else None
            self._credentials = list(selectable_by_tier[active_tier])
            self._index = next(
                (i for i, item in enumerate(self._credentials) if item.record_id == previous_record_id),
                next(
                    (i for i, item in enumerate(self._credentials) if credential_identity(item) == current_identity),
                    0,
                ),
            )
            active = self._credentials[self._index]
            self._active_record_id = active.record_id
            # F-P2(Round2)：删除后重建场景（r1 → r2，凭证内容不变）只换了
            # record_id，也必须迁移"使用中"标记到新行；identity 变化条件保留，
            # 避免同一行改 Key/URL/模型后丢失原有刷新行为。相同 identity 的
            # _clear_previous_in_use() 仍直接返回，不会对已消失的 r1 发 PUT。
            need_move = previous is not None and (
                previous.record_id != active.record_id
                or credential_identity(previous) != credential_identity(active)
            )
        if need_move:
            self._move_active_in_use(previous, active, "定时刷新切换成功")
        elif previous is None:
            self._move_active_in_use(None, active, "本机代理已连接")
        self._sync_dashboard(healthy, active)
        self._mark_incomplete_records(incomplete_records)
        return list(healthy)

    def _group_by_tier(self, credentials: list[Credential]) -> dict[int, list[Credential]]:
        """按 0-9 优先级分档（0 最高）。只含健康探活通过的凭证。"""
        by_tier: dict[int, list[Credential]] = {}
        for credential in credentials:
            by_tier.setdefault(credential.priority, []).append(credential)
        return by_tier

    def _select_active_tier(self, by_tier: dict[int, list[Credential]], bad: set[tuple[str, str, str]]) -> int:
        """返回最高优先（最低档号）且含 ≥1 健康未耗尽凭证的档；无则 -1。"""
        for tier in range(10):
            if any(credential_identity(credential) not in bad for credential in by_tier.get(tier, [])):
                return tier
        return -1

    def _pending_identities(self) -> set[CredentialIdentity]:
        """Return the identities whose failed status is pending a Feishu write."""
        return {identity for identity, _, _ in self._pending_status.values()}

    def _migrate_state_keys(self, current: dict[str, CredentialIdentity]) -> None:
        """Move per-record identity state when the row's API key/URL/model changes.

        Refresh diffs the new (record_id -> identity) map against the prior
        snapshot. Identities that vanished (e.g. user overwrote the API key) get
        their state migrated onto the new identity so probe history follows the
        actual credential. Rows that disappeared entirely have their state
        dropped so the dictionaries stay bounded.
        """
        states = (
            self._known_status,
            self._known_note,
            self._last_probe,
            self._consecutive_failures,
            self._consecutive_successes,
            self._auth_override,
        )
        with self._lock:
            for record_id, identity in current.items():
                previous = self._record_identities.get(record_id)
                if previous and previous != identity:
                    for state in states:
                        if previous in state:
                            state[identity] = state.pop(previous)
            stale = set(self._record_identities) - set(current)
            for record_id in stale:
                previous = self._record_identities.pop(record_id, None)
                if previous is None:
                    continue
                for state in states:
                    state.pop(previous, None)
                self._pending_status.pop(record_id, None)
            self._record_identities.update(current)
            for record_id, identity in current.items():
                pending = self._pending_status.get(record_id)
                if pending:
                    _, status, note = pending
                    self._pending_status[record_id] = (identity, status, note)

    def _replay_pending_failures(self, credentials: list[Credential]) -> None:
        """F-P3(Round2)：按 record_id 重放上次飞书写失败的失败状态。

        在 ``_migrate_state_keys`` 之后、``_health_filter`` 之前调用，使重放成功
        后同一轮就能完成探活与恢复写。重放失败：pending 与 ``_bad`` 均保留；
        重放成功（或实时状态已等于目标失败态）：只清 matching pending（由
        ``_write_ui_state`` 完成），暂不清 ``_bad``，等探活恢复写成功后再清。
        """
        by_record_id = {credential.record_id: credential for credential in credentials}
        with self._lock:
            pending_items = list(self._pending_status.items())
        for record_id, (identity, status, note) in pending_items:
            credential = by_record_id.get(record_id)
            if credential is None or credential_identity(credential) != identity:
                continue
            try:
                self._write_ui_state(credential, status, note)
            except Exception as error:
                print(f"WARNING: unable to replay failure status: {error}", file=sys.stderr)

    def _health_filter(self, credentials: list[Credential]) -> list[Credential]:
        """Probe the API family this credential's model speaks; each probe uses
        its own short timeout so a hung gateway cannot stall the refresh loop.
        Healthy standby credentials are only re-probed every PROBE_INTERVAL_HEALTHY
        seconds so the pool does not burn quota on credentials that are not used."""
        healthy: list[Credential] = []
        recoveries: list[tuple[Credential, str]] = []
        now = time.time()
        to_probe: list[Credential] = []
        stable_order = {credential.record_id: index for index, credential in enumerate(credentials)}
        with self._lock:
            self._degraded = []
            for credential in credentials:
                identity = credential_identity(credential)
                last = self._last_probe.get(identity, 0)
                cached_status = self._known_status.get(identity, "")
                status_ok = cached_status == "✅ 正常" or is_in_use_by_agent(cached_status, CLAUDE_AGENT_NAME)
                interval = PROBE_INTERVAL_HEALTHY if status_ok else PROBE_INTERVAL_DEGRADED
                if now - last < interval:
                    if status_ok:
                        healthy.append(credential)
                    else:
                        self._degraded.append(credential)
                    continue
                to_probe.append(credential)
        def probe(credential: Credential) -> tuple[Credential, int, bytes]:
            model = credential.model or PROBE_MODEL
            if is_claude_model(model) or is_anthropic_endpoint(credential.base_url):
                path = "/v1/messages"
                headers = {"Content-Type": "application/json", "anthropic-version": "2023-06-01"}
                body = json.dumps(
                    {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "ping"}]},
                    separators=(",", ":"),
                ).encode("utf-8")
            else:
                path = "/v1/chat/completions"
                headers = {"Content-Type": "application/json"}
                body = json.dumps(
                    {"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1},
                    separators=(",", ":"),
                ).encode("utf-8")
            identity = credential_identity(credential)
            scheme = self._auth_override.get(identity) or _auth_scheme(model, credential.base_url)
            status_code, _headers, response = forward(credential, path, body, headers, timeout=PROBE_TIMEOUT, auth_scheme=scheme)
            if status_code in (401, 403):
                # 网关对非 Claude 模型的鉴权头可能与默认选择相反；401/403 时用对侧
                # 鉴权头重试一次，并对命中方做持久学习，覆盖间歇性 401/403 抖动
                alt = "bearer" if scheme == "x-api-key" else "x-api-key"
                alt_status, alt_headers, alt_body = forward(credential, path, body, headers, timeout=PROBE_TIMEOUT, auth_scheme=alt)
                if 200 <= alt_status < 300:
                    with self._lock:
                        self._auth_override[identity] = alt
                    status_code, _headers, response = alt_status, alt_headers, alt_body
                else:
                    with self._lock:
                        self._auth_override.pop(identity, None)
            return credential, status_code, response

        with ThreadPoolExecutor(max_workers=min(8, len(to_probe) or 1)) as pool:
            results = list(pool.map(probe, to_probe))
        ui_updates: list[tuple[Credential, str, str]] = []
        with self._lock:
            for credential, status_code, response in results:
                identity = credential_identity(credential)
                self._last_probe[identity] = now
                if 200 <= status_code < 300:
                    self._consecutive_failures.pop(identity, None)
                    self._consecutive_successes[identity] = self._consecutive_successes.get(identity, 0) + 1
                    if identity in self._bad:
                        # F-P3(Round2)：恢复写闭环。只有恢复写真正落库后才清
                        # _bad；恢复写失败则继续保持不可选。当前 active 行恢复
                        # "使用中"标记，待命行恢复"✅ 正常"。
                        if credential.record_id == self._active_record_id:
                            recoveries.append((credential, CLAUDE_IN_USE_STATUS))
                        else:
                            recoveries.append((credential, "✅ 正常"))
                    elif self._consecutive_successes[identity] >= PROBE_SUCCESS_TOLERANCE:
                        cached_status = self._known_status.get(identity, "")
                        if not is_in_use_by_agent(cached_status, CLAUDE_AGENT_NAME):
                            ui_updates.append((credential, "✅ 正常", "Claude Code 凭证池待命（探活通过）"))
                    healthy.append(credential)
                    continue
                # Keep the failed credential in memory (not the active pool) so a
                # manual rotate() can still select it again despite bad health.
                self._degraded.append(credential)
                self._consecutive_successes.pop(identity, None)
                detail = response.decode("utf-8", "replace")[:180]
                if status_code == 429:
                    display_status = "⛔ 限流"
                    note = f"Claude Code 上游检查失败：HTTP 429；{detail or '额度或限流'}"
                elif status_code in (401, 403):
                    display_status = "❌ 无效"
                    note = f"Claude Code 上游检查失败：HTTP {status_code}；API Key 无效或无权限"
                elif status_code == 404:
                    display_status = "❌ Claude 不兼容"
                    note = "该 Base URL 不支持所需的探活接口；请换用 Anthropic / OpenAI 兼容地址"
                else:
                    display_status = "⚠️ 不可用"
                    note = f"Claude Code 上游检查失败：HTTP {status_code}；{detail or '请检查上游服务连通性'}"
                # 容错：无论当前 _known_status 为何值，连续失败未达阈值不写坏状态（P3-OS）
                self._consecutive_failures[identity] = self._consecutive_failures.get(identity, 0) + 1
                if self._consecutive_failures[identity] < PROBE_FAIL_TOLERANCE:
                    continue
                ui_updates.append((credential, display_status, note))
        # F-P3(Round2)：恢复写成功才清 _bad，失败则打印告警并继续保持不可选，
        # 等待下一个符合间隔的探活周期重试。
        for credential, status in recoveries:
            try:
                if status == CLAUDE_IN_USE_STATUS:
                    self._write_active_in_use(credential, "探活恢复")
                else:
                    self._write_ui_state(credential, status, "Claude Code 凭证池待命（探活通过）")
            except Exception as error:
                print(f"WARNING: unable to write recovery state: {error}", file=sys.stderr)
            else:
                with self._lock:
                    self._bad.discard(credential_identity(credential))
        # Do not acquire _ui_lock while holding _lock: ownership moves use the
        # opposite, _ui_lock -> _lock order to make their check-and-write atomic.
        for credential, status, note in ui_updates:
            try:
                self._write_ui_state(credential, status, note)
            except Exception as write_error:
                print(f"WARNING: unable to write health result: {write_error}", file=sys.stderr)
        healthy.sort(key=lambda credential: (credential.priority, stable_order.get(credential.record_id, 0)))
        return healthy

    def _write_ui_state(self, credential: Credential, status: str, note: str) -> None:
        """Keep the Claude-only Feishu table useful as a live status board.

        The write is wrapped in ``_ui_lock`` so concurrent do_POST / refresh /
        rotate paths serialise their PUTs. The status column is merged through
        ``status_add`` / ``status_remove`` so other Agent ownership markers
        on the same row are preserved. The Feishu record is re-read before
        the PUT so cached state is only as good as the last successful write.
        Deduplication compares the *post-merge* ``target_status`` against the
        cached status — a single refresh that needs to set ``✅ 正常`` on a row
        already marked ``🔄 Hermes 使用中`` will keep the Hermes marker in
        ``target_status`` and skip the PUT if the cache already agrees.
        """
        if not credential.record_id:
            return
        identity = credential_identity(credential)
        with self._ui_lock:
            current_status = self._read_record_status(credential)
            if status == CLAUDE_IN_USE_STATUS:
                # P-07: 落主机名限定的新标记前，先剥离本代理历史遗留的旧格式
                # "Claude Code"（无括号）token，避免与 "(主机名)" 新标记并列双写。
                target_status = _status_add(_status_remove(current_status, CLAUDE_LEGACY_AGENT_NAME), CLAUDE_AGENT_NAME)
            else:
                # A delayed health/dashboard result must never clear the
                # marker on the row that became active after it was queued.
                # Only an ownership move is allowed to remove that marker.
                with self._lock:
                    is_active = credential.record_id == self._active_record_id
                if status not in FAILURE_STATUSES and is_active and (
                    is_in_use_by_agent(current_status, CLAUDE_AGENT_NAME)
                    or is_in_use_by_agent(current_status, CLAUDE_LEGACY_AGENT_NAME)
                ):
                    target_status = current_status
                else:
                    # P-07: 非 active 行的待命清理——除新名字外，旧格式 "Claude Code"
                    # token 也一并剥离；其他机器按新格式写的标记（Claude Code(他机)）
                    # 与其他 Agent 标记（如 Hermes）因名字不同而保留，不会误清。
                    target_status = _status_remove(current_status, CLAUDE_AGENT_NAME)
                    target_status = _status_remove(target_status, CLAUDE_LEGACY_AGENT_NAME)
                    if not _agents(target_status):
                        target_status = status
            with self._lock:
                cached_status = self._known_status.get(identity, "")
                cached_note = self._known_note.get(identity, "")
                # F-P3(Round2)：缓存命中还必须与刚读取的实时状态一致，实时不符
                # 必须 PUT；且只有本次写入本身就是该行的失败 pending（identity
                # 与目标状态都匹配）时才允许消费它——普通 active/dashboard 写
                # 不得误清失败 pending。
                pending = self._pending_status.get(credential.record_id)
                pending_matches_write = pending is not None and pending[0] == identity and pending[1] == status
                if (
                    cached_status == target_status
                    and cached_note == note[:300]
                    and current_status == target_status
                ):
                    if pending is None or pending_matches_write:
                        self._pending_status.pop(credential.record_id, None)
                    return
            fields = {
                FIELD_ALIASES["status"][0]: target_status,
                FIELD_ALIASES["note"][0]: note[:300],
            }
            payload = json.dumps({"fields": fields}, ensure_ascii=False).encode("utf-8")
            token = self._token()
            last_error: str = ""
            for attempt in range(3):
                request = Request(
                    f"{FEISHU_API}/bitable/v1/apps/{self.app_token}/tables/{self.table_id}/records/{credential.record_id}",
                    data=payload,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"},
                    method="PUT",
                )
                try:
                    with urlopen(request, timeout=15) as response:
                        result = json.loads(response.read())
                except HTTPError as http_err:
                    body = http_err.read().decode("utf-8", "replace") if http_err.fp else ""
                    if http_err.code == 429 and attempt < 2:
                        time.sleep(1 + attempt)
                        continue
                    raise RuntimeError(f"Feishu PUT HTTP {http_err.code}: {body[:120]}")
                except URLError:
                    if attempt < 2:
                        time.sleep(1)
                        continue
                    raise
                if result.get("code") == 0:
                    with self._lock:
                        self._known_status[identity] = target_status
                        self._known_note[identity] = note[:300]
                        self._pending_status.pop(credential.record_id, None)
                    return
                last_error = str(result.get("msg", "unknown"))
                if result.get("code") == 429 and attempt < 2:
                    time.sleep(1 + attempt)
                    continue
                raise RuntimeError(last_error or "Feishu status update failed")
            if last_error:
                raise RuntimeError(last_error)

    def _read_record_status(self, credential: Credential) -> str:
        """Return the current 状态 field for the row, or empty string on failure."""
        if not credential.record_id:
            return ""
        request = Request(
            f"{FEISHU_API}/bitable/v1/apps/{self.app_token}/tables/{self.table_id}/records/{credential.record_id}",
            headers={"Authorization": f"Bearer {self._token()}"},
        )
        try:
            with urlopen(request, timeout=15) as response:
                result = json.loads(response.read())
        except (HTTPError, URLError, OSError, json.JSONDecodeError):
            return ""
        if result.get("code") != 0:
            return ""
        data = result.get("data") or {}
        record = data.get("record") or data
        fields = record.get("fields") or {}
        return field(fields, "status")

    def _sync_dashboard(self, credentials: list[Credential], active: Credential) -> None:
        """Mark standby routes healthy. A passing probe also restores 限流/额度耗尽
        rows back to 正常 (recovery), so a transient failure never freezes a key.
        Already-correct rows are skipped to avoid redundant Feishu writes."""
        for credential in credentials:
            try:
                if credential.record_id == active.record_id:
                    continue
                identity = credential_identity(credential)
                with self._lock:
                    if identity in self._bad:
                        continue
                cached = self._known_status.get(identity)
                if cached and cached.startswith("✅"):
                    continue
                # 成功恢复与失败降级对称：连续成功未达阈值不写回"✅ 正常"，
                # 防止 dashboard 同步绕过探活容错把状态提前翻绿（P13-OS）
                if self._consecutive_successes.get(identity, 0) < PROBE_SUCCESS_TOLERANCE:
                    continue
                # A non-active row may still carry a marker from an older
                # proxy process or a Feishu write that raced a previous
                # rotation.  Write it through the normal merge path so only
                # Claude Code is removed; markers owned by other agents stay.
                self._write_ui_state(credential, "✅ 正常", "Claude Code 凭证池待命（探活通过）")
            except Exception as error:
                print(f"WARNING: unable to update Claude credential dashboard: {error}", file=sys.stderr)

    def _mark_incomplete_records(self, records: list[tuple[str, str]]) -> None:
        for record_id, label in records:
            if record_id in self._known_incomplete:
                continue
            try:
                # 每条不完整记录用 record_id 构造唯一 identity，避免共享空 identity 导致
                # 去重只写第一条（P6）。
                credential = Credential(record_id, "", "", f"__incomplete__:{record_id}", 9, label)
                self._write_ui_state(
                    credential,
                    "⚪ 未配置",
                    "缺少 API Key 或 Base URL，未加入 Claude Code 凭证池",
                )
                self._known_incomplete.add(record_id)
            except Exception as error:
                print(f"WARNING: unable to mark incomplete credential: {error}", file=sys.stderr)

    def _probe_credential(self, credential: Credential) -> bool:
        """Real-time single-credential probe used before actually switching to it.
        The periodic probe only refreshes the UI status; a real switch must
        re-verify the key is currently usable so a stale (25-min-old) result
        never routes a real request to a now-dead credential."""
        model = credential.model or PROBE_MODEL
        if is_claude_model(model) or is_anthropic_endpoint(credential.base_url):
            path = "/v1/messages"
            headers = {"Content-Type": "application/json", "anthropic-version": "2023-06-01"}
            body = json.dumps(
                {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "ping"}]},
                separators=(",", ":"),
            ).encode("utf-8")
        else:
            path = "/v1/chat/completions"
            headers = {"Content-Type": "application/json"}
            body = json.dumps(
                {"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1},
                separators=(",", ":"),
            ).encode("utf-8")
        identity = credential_identity(credential)
        scheme = self._auth_override.get(identity) or _auth_scheme(model, credential.base_url)
        with self._lock:
            self._last_probe[identity] = time.time()
        status_code, _headers, response = forward(credential, path, body, headers, timeout=PROBE_TIMEOUT, auth_scheme=scheme)
        if status_code in (401, 403):
            alt = "bearer" if scheme == "x-api-key" else "x-api-key"
            alt_status, _headers, _ = forward(credential, path, body, headers, timeout=PROBE_TIMEOUT, auth_scheme=alt)
            if 200 <= alt_status < 300:
                with self._lock:
                    self._auth_override[identity] = alt
                    self._consecutive_failures.pop(identity, None)
                    self._consecutive_successes[identity] = self._consecutive_successes.get(identity, 0) + 1
                return True
            with self._lock:
                self._consecutive_successes.pop(identity, None)
                self._consecutive_failures[identity] = self._consecutive_failures.get(identity, 0) + 1
            return False
        # 4xx/5xx/网络失败：仅 2xx 视为成功，其他结果统一清空成功计数并累计
        # 失败计数；不要让 429/404/5xx 透过 _consecutive_successes 翻转状态。
        if 200 <= status_code < 300:
            with self._lock:
                self._consecutive_failures.pop(identity, None)
                self._consecutive_successes[identity] = self._consecutive_successes.get(identity, 0) + 1
            return True
        with self._lock:
            self._consecutive_successes.pop(identity, None)
            self._consecutive_failures[identity] = self._consecutive_failures.get(identity, 0) + 1
        return False

    def current(self, verify: bool = False) -> Credential:
        if not self._credentials:
            self.refresh()
        snapshot: list[Credential] = []
        with self._lock:
            snapshot = list(self._credentials)
        for offset in range(len(snapshot)):
            if offset == 0:
                with self._lock:
                    if not self._credentials:
                        break
                    candidate = self._credentials[self._index]
            else:
                with self._lock:
                    if not self._credentials:
                        break
                    candidate = self._credentials[(self._index + offset) % len(self._credentials)]
            identity = credential_identity(candidate)
            with self._lock:
                if identity in self._bad:
                    continue
            # 真实使用前实时探活确认（verify=True）：避免用 25 分钟前的探活
            # 结果选到已失效凭证。仅 UI/显示用途（/health）不探活。
            if not verify or self._probe_credential(candidate):
                with self._lock:
                    previous = self._credentials[self._index]
                    self._index = (self._index + offset) % len(self._credentials)
                    self._active_record_id = candidate.record_id
                    need_move = verify and credential_identity(previous) != credential_identity(candidate)
                if need_move:
                    self._move_active_in_use(previous, candidate, "实时探活切换成功")
                return candidate
        with self._lock:
            return self._credentials[self._index] if self._credentials else None

    def next_after(self, failed: Credential) -> Credential | None:
        with self._lock:
            if not self._credentials:
                return None
            failed_identity = credential_identity(failed)
            start = next(
                (i for i, item in enumerate(self._credentials) if credential_identity(item) == failed_identity),
                self._index,
            )
            candidate: Credential | None = None
            previous_index = self._index
            previous = self._credentials[previous_index] if self._credentials else None
            for offset in range(1, len(self._credentials)):
                candidate = self._credentials[(start + offset) % len(self._credentials)]
                identity = credential_identity(candidate)
                if identity == failed_identity:
                    continue
                with self._lock:
                    if identity in self._bad and candidate not in self._degraded:
                        continue
                if self._probe_credential(candidate):
                    with self._lock:
                        if identity not in self._pending_identities():
                            self._bad.discard(identity)
                        self._degraded = [c for c in self._degraded if credential_identity(c) != identity]
                        self._index = (start + offset) % len(self._credentials)
                        self._active_record_id = candidate.record_id
                    break
            else:
                if not self._advance_tier():
                    return None
                with self._lock:
                    candidate = self._credentials[self._index]
            need_move = previous is not None and candidate is not None and credential_identity(previous) != credential_identity(candidate)
        if need_move:
            self._move_active_in_use(previous, candidate, "自动切换成功")
        return candidate

    def rotate(self) -> Credential | None:
        """Manually advance within the active tier; advance a tier only when it is exhausted."""
        with self._lock:
            if not self._credentials:
                return None
            start = self._index
            candidate: Credential | None = None
            previous_index = self._index
            previous = self._credentials[previous_index] if self._credentials else None
            for offset in range(1, len(self._credentials)):
                candidate = self._credentials[(start + offset) % len(self._credentials)]
                identity = credential_identity(candidate)
                if identity == credential_identity(previous):
                    continue
                with self._lock:
                    if identity in self._bad and candidate not in self._degraded:
                        continue
                if self._probe_credential(candidate):
                    with self._lock:
                        if identity not in self._pending_identities():
                            self._bad.discard(identity)
                        self._degraded = [c for c in self._degraded if credential_identity(c) != identity]
                        self._index = (start + offset) % len(self._credentials)
                        self._active_record_id = candidate.record_id
                    break
            else:
                if not self._advance_tier():
                    return None
                with self._lock:
                    candidate = self._credentials[self._index]
            need_move = previous is not None and candidate is not None and credential_identity(previous) != credential_identity(candidate)
        if need_move:
            self._move_active_in_use(previous, candidate, "手动切换成功")
        return candidate

    def _advance_tier(self) -> bool:
        """active 档耗尽后推进到下一个仍含健康可选用凭证的档。"""
        with self._lock:
            for tier in sorted(self._by_tier):
                if tier <= self._active_tier:
                    continue
                available = [i for i, c in enumerate(self._by_tier[tier]) if credential_identity(c) not in self._bad]
                if available:
                    self._active_tier = tier
                    self._credentials = list(self._by_tier[tier])
                    self._index = available[0]
                    self._active_record_id = self._credentials[self._index].record_id
                    return True
        return False

    def _total_healthy(self) -> int:
        return sum(len(credentials) for credentials in self._by_tier.values())

    def _clear_previous_in_use(self, previous: Credential | None, candidate: Credential | None) -> None:
        """Remove the Claude Code in-use marker from the credential we just left."""
        if previous is None:
            return
        if candidate is not None and credential_identity(previous) == credential_identity(candidate):
            return
        identity = credential_identity(previous)
        with self._lock:
            if identity in self._bad:
                return
            if self._known_status.get(identity, "") in FAILURE_STATUSES:
                return
        try:
            self._write_ui_state(previous, "✅ 正常", "Claude Code 凭证池待命")
        except Exception as error:
            print(f"WARNING: unable to clear previous credential: {error}", file=sys.stderr)

    def _write_active_in_use(self, candidate: Credential, reason: str) -> None:
        try:
            self._write_ui_state(
                candidate,
                CLAUDE_IN_USE_STATUS,
                f"{reason}；当前模型：{candidate.model or '未填写'}",
            )
        except Exception as error:
            print(f"WARNING: unable to mark active credential: {error}", file=sys.stderr)

    def _move_active_in_use(self, previous: Credential | None, candidate: Credential, reason: str) -> None:
        """Move the Claude ownership marker as one serialised UI transition.

        The active check is performed after acquiring _ui_lock, so a stale
        A->B transition queued behind a newer B->C transition cannot write
        its old marker after C becomes active. The two Feishu PUTs and the
        check are serialised under _ui_lock; the brief state check takes
        _lock in the same _ui_lock -> _lock order as _write_ui_state.
        """
        with self._ui_lock:
            with self._lock:
                if candidate.record_id != self._active_record_id:
                    return
            self._clear_previous_in_use(previous, candidate)
            self._write_active_in_use(candidate, reason)

    def mark_failure(self, credential: Credential, status: int, reason: str) -> None:
        if not credential.record_id:
            return
        identity = credential_identity(credential)
        with self._lock:
            self._bad.add(identity)
        display_status = "⛔ 限流" if status == 429 else "⚠️ 额度耗尽"
        note = f"HTTP {status}；{reason[:160]}"
        try:
            self._write_ui_state(credential, display_status, note)
        except Exception as error:
            print(f"WARNING: unable to mark failed credential: {error}", file=sys.stderr)
            # 飞书写失败时，把待写失败状态记到 pending，避免下轮 refresh 把
            # _bad 误清除（_known_status 仍是旧的"✅ 正常"）。
            # F-P3(Round2)：pending 同时保存 status 与 note，供 refresh 开头
            # 按 record_id 重放，恢复"失败态落库 → 探活 → 恢复写 → 清 _bad"
            # 的完整闭环。
            with self._lock:
                self._pending_status[credential.record_id] = (identity, display_status, note)
                self._last_probe[identity] = time.time()


def is_quota_failure(status: int, body: bytes) -> bool:
    text = body.decode("utf-8", "replace").lower()
    return status in RETRYABLE_STATUS and (status == 429 or any(word in text for word in QUOTA_WORDS))


def is_claude_model(model: str) -> bool:
    """True when the model speaks Anthropic Messages; otherwise OpenAI-compatible."""
    name = model.strip().lower()
    if not name:
        return True
    return any(word in name for word in CLAUDE_MODEL_KEYWORDS)


def is_anthropic_endpoint(base_url: str) -> bool:
    """True when the base URL is an Anthropic-compatible endpoint (e.g. ends
    with /anthropic or contains /v1/messages), even if the pinned model name
    is not a Claude-family name (e.g. qwen / mimo / deepseek behind an
    Anthropic-compatible gateway)."""
    url = (base_url or "").lower()
    return "/anthropic" in url or "/v1/messages" in url


def _auth_scheme(model: str, base_url: str = "") -> str:
    """鉴权头方案由"模型名 + 端点"共同决定。Anthropic 兼容端点（base_url 含
    /v1/messages 或 /anthropic）用 x-api-key（Anthropic 惯例）；纯 OpenAI 兼容
    端点用 Bearer。opencode.ai / 小米 / DeepSeek 等 Anthropic 网关都期望 x-api-key，
    即使 pinned model 是非 Claude 名。"""
    if is_anthropic_endpoint(base_url):
        return "x-api-key"
    return "x-api-key" if is_claude_model(model) else "bearer"


def _apply_auth(outbound: dict[str, str], credential: Credential, scheme: str) -> None:
    if scheme == "x-api-key":
        outbound["x-api-key"] = credential.api_key
    else:
        outbound["Authorization"] = f"Bearer {credential.api_key}"


def join_target(base_url: str, path: str) -> str:
    """Join Base URL + request path without stacking duplicate version segments
    (https://host/v1 + /v1/messages -> https://host/v1/messages;
     https://host/v1/messages + /v1/messages -> https://host/v1/messages)."""
    base = base_url.rstrip("/")
    rel = path.lstrip("/")
    segment = rel.split("/", 1)[0]
    if segment[:1] == "v" and segment[1:].isdigit():
        if base.endswith("/" + segment):
            base = base[: -(len(segment) + 1)]
        elif ("/" + segment + "/") in base:
            base = base.split("/" + segment + "/", 1)[0]
    return base + "/" + rel


def forward(
    credential: Credential,
    path: str,
    body: bytes,
    headers: dict[str, str],
    on_headers: Any = None,
    on_chunk: Any = None,
    timeout: int = 600,
    auth_scheme: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    # Base URL may be https://host/api/anthropic or https://host/v1; preserve
    # the request path so every Anthropic / OpenAI compatible gateway works.
    target = join_target(credential.base_url, path)
    # A table row can pin the actual gateway model for this key.  Probes use
    # credential.model directly, but skip the rewrite when the body is our
    # short-lived ping payload (PROBE_MODEL) so the rewrite cannot feed bogus
    # model strings back into the upstream on the next refresh cycle.
    if credential.model:
        try:
            request_json = json.loads(body)
            if isinstance(request_json, dict) and request_json.get("model") != PROBE_MODEL:
                request_json["model"] = credential.model
                body = json.dumps(request_json, ensure_ascii=False, separators=(",", ":")).encode()
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
    outbound = {key: value for key, value in headers.items() if key.lower() not in {"host", "content-length", "x-api-key", "authorization", "connection", "user-agent"}}
    # OpenCode's gateway validates the user agent through Cloudflare.  Always
    # use the known browser-shaped value instead of forwarding a CLI/urllib UA.
    outbound["User-Agent"] = UPSTREAM_USER_AGENT
    # 鉴权方案默认按模型名决定（Claude→x-api-key，其余→Bearer）；显式 auth_scheme
    # 优先（探活学习到对侧方案或 401/403 重试时使用），见 _auth_override
    _apply_auth(outbound, credential, auth_scheme or _auth_scheme(credential.model, credential.base_url))
    outbound["Content-Length"] = str(len(body))
    request = Request(target, data=body, headers=outbound, method="POST")
    try:
        with urlopen(request, timeout=timeout) as response:
            status = response.status
            response_headers = dict(response.headers.items())
            if on_headers is not None:
                on_headers(status, response_headers)
            if on_chunk is not None:
                chunks = bytearray()
                data = response.read(65536)
                while data:
                    chunks.extend(data)
                    on_chunk(data)
                    data = response.read(65536)
                return status, response_headers, bytes(chunks)
            return status, response_headers, response.read()
    except HTTPError as error:
        return error.code, dict(error.headers.items()) if error.headers else {}, error.read()
    except URLError as error:
        return 503, {"Content-Type": "application/json"}, json.dumps({"error": {"message": str(error), "type": "proxy_error"}}).encode()
    except (TimeoutError, OSError) as error:
        return 503, {"Content-Type": "application/json"}, json.dumps({"error": {"message": str(error), "type": "proxy_timeout"}}).encode()


class Handler(BaseHTTPRequestHandler):
    pool: CredentialPool
    server_version = "ClaudeCredentialPool/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}")

    def _authorized(self) -> bool:
        token = self.pool.control_token
        if not token:
            return False
        supplied = self.headers.get("Authorization", "")
        return hmac.compare_digest(supplied, f"Bearer {token}")

    def do_GET(self) -> None:
        if self.path == "/health":
            try:
                current = self.pool.current()
                self._send(200, {"Content-Type": "application/json"}, json.dumps({"ok": True, "active_label": current.label, "active_model": current.model}).encode())
            except Exception as error:
                self._send(503, {"Content-Type": "application/json"}, json.dumps({"ok": False, "error": str(error)}).encode())
            return
        if self.path == "/shutdown":
            if not self._authorized():
                self._send(401, {"Content-Type": "application/json"}, b'{"ok":false,"error":"unauthorized"}')
                return
            self._send(200, {"Content-Type": "application/json"}, b'{"ok":true,"shutdown":true}')
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        self._send(404, {"Content-Type": "application/json"}, b'{"error":"not found"}')

    def do_POST(self) -> None:
        if self.path in ("/switch", "/rotate"):
            if not self._authorized():
                self._send(401, {"Content-Type": "application/json"}, b'{"ok":false,"error":"unauthorized"}')
                return
            try:
                previous = self.pool.current()
                switched = self.pool.rotate()
            except Exception as error:
                self._send(
                    503,
                    {"Content-Type": "application/json"},
                    json.dumps({"ok": False, "error": str(error)}).encode(),
                )
                return
            if switched is None:
                self._send(
                    503,
                    {"Content-Type": "application/json"},
                    json.dumps({"ok": False, "error": "No selectable credential in the next tier"}).encode(),
                )
                return
            self._send(
                200,
                {"Content-Type": "application/json"},
                json.dumps(
                    {
                        "ok": True,
                        "from": previous.label if previous else None,
                        "to": switched.label,
                        "model": switched.model,
                    }
                ).encode(),
            )
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        try:
            # 真实请求前实时探活确认，避免切到已失效凭证
            credential = self.pool.current(verify=True)
        except Exception as error:
            self._send(503, {"Content-Type": "application/json"}, json.dumps({"error": {"message": str(error), "type": "credential_pool_error"}}).encode())
            return
        # The request path may race a refresh or a quota-triggered rotate.
        # Route the marker through the serialised ownership transition so a
        # stale request cannot re-mark an older Feishu row as active.
        self.pool._move_active_in_use(None, credential, "本机代理已连接")
        # Retry every other key once.  Claude Code stays connected to this
        # process, so a quota event is invisible to its development session.
        attempts = 0
        all_failed = False
        # 档位跨档推进时循环上限取全部健康凭证总数，避免 active 档耗尽后提前退出
        total_healthy = self.pool._total_healthy()
        while credential and attempts < max(1, total_healthy):
            # Stream the first upstream 2xx straight back to Claude Code
            # instead of buffering the whole body; on_headers/on_chunk only
            # forward a 2xx, so quota failures still buffer for the retry loop.
            self._streaming = False
            status, response_headers, response_body = forward(
                credential,
                self.path,
                body,
                dict(self.headers.items()),
                on_headers=self._on_upstream_headers,
                on_chunk=self._on_upstream_chunk,
                auth_scheme=self.pool._auth_override.get(credential_identity(credential)),
            )
            if self._streaming:
                return
            if not is_quota_failure(status, response_body):
                self._send(status, response_headers, response_body)
                return
            all_failed = True
            self.pool.mark_failure(credential, status, response_body.decode("utf-8", "replace"))
            credential = self.pool.next_after(credential)
            attempts += 1
        if all_failed:
            body = json.dumps({"error": {"message": "All Claude Code credentials in the pool are exhausted or rate-limited", "type": "proxy_out_of_credentials"}}).encode()
            self._send(429, {"Content-Type": "application/json"}, body)
            return
        self._send(status, response_headers, response_body)

    def _on_upstream_headers(self, status: int, response_headers: dict[str, str]) -> None:
        """Stream only a 2xx upstream response; buffer anything else so the
        first attempt can still fall through to the quota retry loop."""
        self._streaming = 200 <= status < 300
        if not self._streaming:
            return
        self.send_response(status)
        for key, value in response_headers.items():
            if key.lower() not in {"transfer-encoding", "content-length", "connection", "content-encoding"}:
                self.send_header(key, value)
        self.send_header("Connection", "close")
        self.end_headers()

    def _on_upstream_chunk(self, data: bytes) -> None:
        if self._streaming:
            self.wfile.write(data)
            self.wfile.flush()

    def _send(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.send_response(status)
        for key, value in headers.items():
            if key.lower() not in {"transfer-encoding", "content-length", "connection", "content-encoding"}:
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    parser = argparse.ArgumentParser(description="Claude Code independent Feishu credential-pool proxy")
    parser.add_argument("--host", default=os.getenv("CLAUDE_POOL_PROXY_HOST", DEFAULT_HOST))
    parser.add_argument("--port", default=int(os.getenv("CLAUDE_POOL_PROXY_PORT", str(DEFAULT_PORT))), type=int)
    parser.add_argument("--check", action="store_true", help="verify access to the Claude-only Feishu table and exit")
    parser.add_argument("--refresh-interval", default=int(os.getenv("CLAUDE_POOL_REFRESH_INTERVAL", "60")), type=int, help="seconds between dashboard refresh cycles")
    args = parser.parse_args()
    try:
        pool = CredentialPool()
        credentials = pool.refresh()
    except (RuntimeError, HTTPError, URLError, OSError, json.JSONDecodeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    if args.check:
        print(f"OK: {len(credentials)} Claude Code credential(s) loaded from its independent Feishu table")
        return 0
    Handler.pool = pool
    server = ThreadingHTTPServer((args.host, args.port), Handler)

    def _refresh_loop(pool: CredentialPool, interval: int) -> None:
        while True:
            time.sleep(interval)
            try:
                pool.refresh()
            except Exception as error:
                print(f"WARNING: periodic refresh failed: {error}", file=sys.stderr)

    threading.Thread(target=_refresh_loop, args=(pool, args.refresh_interval), daemon=True).start()
    print(f"Claude Code credential proxy listening on http://{args.host}:{args.port} ({len(credentials)} credential(s))")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
