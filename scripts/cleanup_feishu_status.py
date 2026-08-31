#!/usr/bin/env python3
"""Reconcile Feishu credential status with the active Hermes model.
注意：本脚本只操作 Hermes 主凭证池表（FEISHU_BITABLE_*）。
Claude Code 独立凭证池表（CLAUDE_POOL_FEISHU_*）由
claude_credential_proxy.py 与 disable_claude_credential_pool.py 负责，
本脚本不触碰。
"""

import os
import sys

_hermes_site_packages = os.path.join(
    os.environ.get("APPDATA", ""), "uv", "tools", "hermes-agent", "Lib", "site-packages"
)
if os.path.isdir(_hermes_site_packages) and _hermes_site_packages not in sys.path:
    sys.path.insert(0, _hermes_site_packages)

import yaml
from sync_credential_pool import (
    S_A, S_I, S_R, S_U,
    _normalise_record,
    detect_provider,
    get_agent_name,
    get_runtime_config_path,
    gr,
    gt,
    group_by_priority,
    identity as pool_identity,
    locked_path,
    normalise_base_url,
    reconcile_agent_status,
    tk,
    us,
)


def value(fields, name):
    raw = fields.get(name, "")
    if isinstance(raw, list):
        return "".join(
            str(item.get("text", "")) if isinstance(item, dict) else str(item)
            for item in raw
        ).strip()
    return str(raw or "").strip()


def identity(model, api_key, base_url):
    return (str(model or '').strip().lower(), str(api_key or '').strip(), normalise_base_url(base_url))


def active_identity():
    path = get_runtime_config_path()
    with locked_path(path):
        with open(path, encoding="utf-8") as handle:
            config = yaml.safe_load(handle) or {}
    model = config.get("model") or {}
    if not isinstance(model, dict):
        return ("", "", "")
    return pool_identity(model.get('api_key', ''), model.get('base_url', ''), model.get('default', ''))


def repair_feishu_providers():
    """修复飞书表格中的 Provider 字段：根据 Base URL 反推标准 Provider 名称。

    当飞书表格的 Provider 字段为空或为 "custom" 时，根据 Base URL 自动推断
    标准 Provider（如 ARK、OPENAI、ANTHROPIC、DEEPSEEK 等），并更新到飞书。
    """
    token = gt()
    records = gr(token)
    updated = 0

    for record in records:
        record_id = record.get("record_id")
        fields = record.get("fields") or {}
        if not record_id:
            continue

        base_url = value(fields, "Base URL")
        current = value(fields, "Provider")
        inferred = detect_provider(base_url)

        # 只有推断出标准 Provider，且当前字段为空或为 "custom" 时才更新
        if inferred and (not current or current.lower() == "custom"):
            us(token, record_id, provider=inferred)
            updated += 1
            print(f"  ✅ [{record_id[:8]}] Provider: {current or '(空)'} → {inferred}")

    print(f"\n飞书 Provider 修复完成，共更新 {updated} 条记录")
    return updated


def cleanup_feishu_status():
    token = gt()
    records = gr(token)
    agent_name = get_agent_name()
    current = active_identity()

    fields_by_id = {
        record.get("record_id", ""): record.get("fields", {}) or {}
        for record in records
    }

    normalised_records: list[dict] = []
    for record in records:
        normalised = _normalise_record(record)
        if normalised is None:
            continue
        record_id = normalised["record_id"]
        fields = fields_by_id.get(record_id, {})
        # _normalise_record() already applied detect_provider() with the "custom"
        # sentinel fallback, so normalised["provider"] is the value we want to
        # keep. However we still need to flag a provider write-back when the
        # user-saved field differs from the inferred one.
        inferred_provider = detect_provider(normalised["base_url"])
        current_provider = value(fields, "Provider")
        provider_update = None
        if inferred_provider and (
            not current_provider or current_provider.lower() == "custom"
        ):
            provider_update = inferred_provider
        normalised["provider_update"] = provider_update
        normalised_records.append(normalised)

    records_by_tier = group_by_priority(normalised_records)
    health_results: dict[tuple[str, str, str], tuple[bool, str, str | None, str]] = {}
    # 按 identity 严格分组，便于发现同一三元组下的多条记录（P-06：必须拒绝）
    identity_to_records: dict[tuple[str, str, str], list[dict]] = {}
    for normalised in normalised_records:
        result = tk(
            normalised.get("provider", ""),
            normalised["api_key"],
            normalised["base_url"],
            normalised["model"],
        )
        key = pool_identity(normalised["api_key"], normalised["base_url"], normalised["model"])
        health_results[key] = result
        identity_to_records.setdefault(key, []).append(normalised)

    # P-06：同 (api_key, base_url, model) 三元组的多条飞书记录全部拒绝回写，
    # 避免覆盖前一条、漏掉其上的历史 Hermes 标记。
    ambiguous = {
        key: members
        for key, members in identity_to_records.items()
        if len(members) > 1
    }
    if ambiguous:
        sample = next(iter(ambiguous))
        members = ambiguous[sample]
        raise RuntimeError(
            f"cleanup_feishu_status: identity {sample!r} matched "
            f"{len(members)} Feishu records; refusing to write status to "
            "ambiguous duplicates (P-06)"
        )

    checked: dict[str, tuple[dict, tuple[bool, str, str | None, str], str, str, str | None]] = {}
    for key, members in identity_to_records.items():
        normalised = members[0]
        record_id = normalised["record_id"]
        fields = fields_by_id.get(record_id, {})
        checked[record_id] = (
            normalised,
            health_results[key],
            value(fields, "状态"),
            value(fields, "备注"),
            normalised.get("provider_update"),
        )

    valid_tiers = {
        tier
        for tier, members in records_by_tier.items()
        if any(
            health_results[pool_identity(r["api_key"], r["base_url"], r["model"])][0]
            for r in members
        )
    }

    for record_id, (normalised, result, current_status, current_note, provider_update) in checked.items():
        is_valid, probe_status, error, _used_url = result
        tier = normalised["priority"]
        fields = fields_by_id.get(record_id, {})
        key = pool_identity(
            normalised["api_key"],
            normalised["base_url"],
            normalised["model"],
        )
        original_key = pool_identity(
            normalised["api_key"],
            normalise_base_url(value(fields, "Base URL")),
            normalised["model"],
        )
        is_current = tier in valid_tiers and (key == current or original_key == current)
        new_status = reconcile_agent_status(current_status, agent_name, is_current, is_valid, probe_status, error)
        if is_valid:
            new_note = "验证通过"
        elif probe_status == S_R:
            new_note = error or "额度已用完"
        elif probe_status == S_I:
            new_note = error or "Key 无效"
        else:
            new_note = error or "验证失败"
        if (
            new_status != current_status
            or new_note != current_note
            or provider_update is not None
        ):
            us(
                token,
                record_id,
                new_status,
                note=new_note,
                provider=provider_update,
            )

    print(f"飞书状态清理完成，共检查 {len(records)} 条记录")


def main():
    import argparse
    parser = argparse.ArgumentParser(description="飞书凭证状态管理工具")
    parser.add_argument("--repair-provider", action="store_true",
                        help="根据 Base URL 反推标准 Provider，修复飞书表格中的 Provider 字段")
    args = parser.parse_args()

    if args.repair_provider:
        return repair_feishu_providers()
    else:
        cleanup_feishu_status()
        return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, yaml.YAMLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
