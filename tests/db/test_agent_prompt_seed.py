"""ADR-0023 DSH 预设 Prompt 可选初始数据 —— 校验契约与真实 DSH 端到端测试。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from komari_bot.agent import AgentHost
from komari_bot.agent.management import DshManagementClient
from komari_bot.db import seed_bootstrap
from komari_bot.db.seed_bootstrap import (
    DEFAULT_AGENT_SEED_FILE,
    SeedValidationError,
    load_agent_prompt_seed,
)
from komari_bot.llm.content_budget import validate_utf8_text

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CLI_MODULE = "komari_bot.db.seed_bootstrap"
UNREACHABLE_DB_URL = (
    "postgresql+asyncpg://seed_test:seed_test@seed-unreachable.invalid:1/seed_test"
)
AGENT_UNAVAILABLE_MESSAGE = "DSH 预设 Prompt 初始化未能确认完成。"
DECISION_UNAVAILABLE_MESSAGE = "判定 Prompt 初始化未能确认完成。"
CONTRACT_KINDS = ("chat", "summary")
SENTINEL = "ADR0023-AGENT-SENTINEL-9b2e"


def _load_asset_document() -> dict[str, Any]:
    assert DEFAULT_AGENT_SEED_FILE.is_file(), (
        f"缺少 DSH 预设 Prompt 初始数据文件: {DEFAULT_AGENT_SEED_FILE}"
    )
    raw = yaml.safe_load(
        DEFAULT_AGENT_SEED_FILE.read_text(encoding="utf-8")
    ) or {}
    assert isinstance(raw, dict), "DSH 预设初始数据根节点必须是对象"
    return raw


def _asset_values() -> dict[str, str]:
    section = _load_asset_document().get("agent_prompts")
    assert isinstance(section, dict), "DSH 预设初始数据必须包含 agent_prompts 对象块"
    return {str(key): str(value) for key, value in section.items()}


def _agent_text(
    values: dict[str, str],
    *,
    version: str | None = "1",
    version_raw: str | None = None,
    raw_overrides: dict[str, str] | None = None,
    extra_root: dict[str, str] | None = None,
) -> str:
    lines: list[str] = []
    if version_raw is not None:
        lines.append(f"version: {version_raw}")
    elif version is not None:
        lines.append(f'version: "{version}"')
    lines.append("agent_prompts:")
    overrides = raw_overrides or {}
    for field, text in values.items():
        raw = overrides.get(field, json.dumps(text, ensure_ascii=False))
        lines.append(f"  {field}: {raw}")
    for field, raw in overrides.items():
        if field not in values:
            lines.append(f"  {field}: {raw}")
    for key, raw in (extra_root or {}).items():
        lines.append(f"{key}: {raw}")
    return "\n".join(lines) + "\n"


def _sentinel_values() -> dict[str, str]:
    return {kind: f"marker-{kind}-{SENTINEL}" for kind in CONTRACT_KINDS}


def _invalid_asset_bodies(values: dict[str, str]) -> dict[str, str]:
    return {
        "root-list": "- a\n- b\n",
        "malformed-yaml": f'version: "1"\nagent_prompts: ["{SENTINEL}", unclosed\n',
        "duplicate-key": _agent_text(values)
        + f'  chat: "[{SENTINEL}-duplicate]"\n',
        "missing-version": _agent_text(values, version=None),
        "blank-version": _agent_text(values, version="   "),
        "integer-version": _agent_text(values, version_raw="1"),
        "boolean-version": _agent_text(values, version_raw="true"),
        "sequence-version": _agent_text(values, version_raw="[1]"),
        "mapping-version": _agent_text(
            values,
            version_raw=f'{{major: "[{SENTINEL}]"}}',
        ),
        "extra-root-key": _agent_text(
            values,
            extra_root={f"unexpected_root_{SENTINEL}": '"x"'},
        ),
        "missing-block": 'version: "1"\ndecision_prompt: {}\n',
        "block-not-mapping": f'version: "1"\nagent_prompts: "[{SENTINEL}]"\n',
        "missing-field": _agent_text({"chat": values["chat"]}),
        "blank-field": _agent_text(values, raw_overrides={"chat": '"   "'}),
        "non-string-field": _agent_text(values, raw_overrides={"summary": "123"}),
        "extra-field": _agent_text(
            values,
            raw_overrides={f"unexpected_{SENTINEL}": '"x"'},
        ),
        "invalid-utf8-surrogate": _agent_text(
            values,
            raw_overrides={"chat": f'"bad\\uD800-{SENTINEL}"'},
        ),
    }


INVALID_ASSET_CASES = (
    "root-list",
    "malformed-yaml",
    "duplicate-key",
    "missing-version",
    "blank-version",
    "integer-version",
    "boolean-version",
    "sequence-version",
    "mapping-version",
    "extra-root-key",
    "missing-block",
    "block-not-mapping",
    "missing-field",
    "blank-field",
    "non-string-field",
    "extra-field",
    "invalid-utf8-surrogate",
)


def _write(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def _run_seed_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["SQLALCHEMY_DATABASE_URL"] = UNREACHABLE_DB_URL
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    return subprocess.run(
        [sys.executable, "-m", CLI_MODULE, *args],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )


def _combined(result: subprocess.CompletedProcess[str]) -> str:
    return f"{result.stdout}\n{result.stderr}"


def test_bundled_agent_asset_is_complete_and_budget_valid() -> None:
    raw = _load_asset_document()
    assert str(raw.get("version") or "").strip()
    values = _asset_values()
    assert set(values) == set(CONTRACT_KINDS)
    for kind, text in values.items():
        assert isinstance(text, str) and text.strip()
        validate_utf8_text(
            text,
            label=f"DSH 预设 Prompt 初始数据字段 {kind}",
        )


def test_load_agent_prompt_seed_accepts_bundled_asset() -> None:
    values = load_agent_prompt_seed(DEFAULT_AGENT_SEED_FILE)
    assert set(values) == set(CONTRACT_KINDS)
    assert values == _asset_values()


def test_load_agent_prompt_seed_rejects_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "absent-agent.yaml"
    with pytest.raises(SeedValidationError) as exc_info:
        load_agent_prompt_seed(path)
    assert str(path) in str(exc_info.value)


@pytest.mark.parametrize("case", INVALID_ASSET_CASES)
def test_load_agent_prompt_seed_rejects_invalid_assets(
    tmp_path: Path,
    case: str,
) -> None:
    body = _invalid_asset_bodies(_sentinel_values())[case]
    path = _write(tmp_path, f"agent-{case}.yaml", body)
    with pytest.raises(SeedValidationError) as exc_info:
        load_agent_prompt_seed(path)
    assert str(path) in str(exc_info.value)


@pytest.mark.parametrize("case", INVALID_ASSET_CASES)
def test_seed_cli_isolates_invalid_agent_seed_file(
    tmp_path: Path,
    case: str,
) -> None:
    body = _invalid_asset_bodies(_sentinel_values())[case]
    agent_path = _write(tmp_path, f"agent-{case}.yaml", body)
    absent_decision = tmp_path / "absent-decision.yaml"
    result = _run_seed_cli(
        "--decision-seed-file",
        str(absent_decision),
        "--agent-seed-file",
        str(agent_path),
        "--agent-data-dir",
        str(tmp_path / "data"),
    )
    output = _combined(result)
    assert result.returncode == 0, output
    assert output.count(AGENT_UNAVAILABLE_MESSAGE) == 1, output
    assert SENTINEL not in output
    assert "Traceback" not in output


def test_agent_seed_cancellation_propagates_without_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(seed_bootstrap, "_run_decision_seed", lambda _path: None)

    async def cancelled(
        _values: dict[str, str],
        *,
        data_dir: Path | None = None,
    ) -> tuple[int, int] | None:
        _ = data_dir
        raise asyncio.CancelledError

    monkeypatch.setattr(seed_bootstrap, "_seed_agent_prompts", cancelled)
    with pytest.raises(asyncio.CancelledError):
        seed_bootstrap.main(
            [
                "--agent-seed-file",
                str(DEFAULT_AGENT_SEED_FILE),
                "--agent-data-dir",
                str(tmp_path / "data"),
            ]
        )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


@pytest.mark.asyncio
async def test_seed_cli_populates_fresh_dsh_profile_and_is_idempotent(
    tmp_path: Path,
) -> None:
    """即使判定数据库不可达，DSH 预设仍可独立补齐、读回一致且重复运行幂等。"""
    data_dir = tmp_path / "data"
    expected = _asset_values()

    first = _run_seed_cli(
        "--decision-seed-file",
        str(tmp_path / "absent-decision.yaml"),
        "--agent-seed-file",
        str(DEFAULT_AGENT_SEED_FILE),
        "--agent-data-dir",
        str(data_dir),
    )
    first_out = _combined(first)
    assert first.returncode == 0, first_out
    assert DECISION_UNAVAILABLE_MESSAGE in first_out
    assert "补齐 2 项，保留 0 项" in first_out
    assert AGENT_UNAVAILABLE_MESSAGE not in first_out

    # 通过真实 AgentHost 读回核验写入结果
    host = AgentHost(data_dir=data_dir)
    client = DshManagementClient(lambda: host)
    await host.start()
    try:
        chat_prompt = await client.get_prompt("chat")
        summary_prompt = await client.get_prompt("summary")
        assert chat_prompt.value == expected["chat"]
        assert summary_prompt.value == expected["summary"]
    finally:
        await host.close()

    # 第二次运行：幂等保留两项，不覆盖
    second = _run_seed_cli(
        "--decision-seed-file",
        str(tmp_path / "absent-decision.yaml"),
        "--agent-seed-file",
        str(DEFAULT_AGENT_SEED_FILE),
        "--agent-data-dir",
        str(data_dir),
    )
    second_out = _combined(second)
    assert second.returncode == 0, second_out
    assert "补齐 0 项，保留 2 项" in second_out


@pytest.mark.asyncio
async def test_seed_cli_preserves_admin_prompt_and_existing_model_bindings(
    tmp_path: Path,
) -> None:
    """仅补齐空缺预设，保留管理员已填写文案与已配置模型绑定。"""
    data_dir = tmp_path / "data"
    custom_chat = "管理员自定义聊天提示词，禁止覆盖。"
    expected = _asset_values()

    # 预置 provider、模型绑定与自定义 chat 提示词，保留 summary 为空
    host = AgentHost(data_dir=data_dir)
    client = DshManagementClient(lambda: host)
    await host.start()
    try:
        providers = await client.list_providers()
        await client.put_provider(
            "seed-router",
            {
                "api": "openai-completions",
                "baseURL": "https://example.invalid/v1",
                "displayName": "Seed Router",
                "models": [
                    {
                        "id": "demo-model",
                        "name": "Demo Model",
                        "contextWindow": 8192,
                        "maxTokens": 1024,
                        "input": ["text"],
                    }
                ],
            },
            providers.etag,
        )
        chat_binding = await client.get_binding("chat")
        await client.put_binding(
            "chat",
            provider="seed-router",
            model="demo-model",
            reasoning_effort=None,
            expected_etag=chat_binding.etag,
        )
        chat_prompt = await client.get_prompt("chat")
        await client.put_prompt("chat", custom_chat, chat_prompt.etag)
    finally:
        await host.close()

    result = _run_seed_cli(
        "--decision-seed-file",
        str(tmp_path / "absent-decision.yaml"),
        "--agent-seed-file",
        str(DEFAULT_AGENT_SEED_FILE),
        "--agent-data-dir",
        str(data_dir),
    )
    output = _combined(result)
    assert result.returncode == 0, output
    assert "补齐 1 项，保留 1 项" in output

    verify_host = AgentHost(data_dir=data_dir)
    verify_client = DshManagementClient(lambda: verify_host)
    await verify_host.start()
    try:
        assert (await verify_client.get_prompt("chat")).value == custom_chat
        assert (await verify_client.get_prompt("summary")).value == expected["summary"]
        saved_binding = await verify_client.get_binding("chat")
        assert saved_binding.provider == "seed-router"
        assert saved_binding.model == "demo-model"
    finally:
        await verify_host.close()


@pytest.mark.asyncio
async def test_seed_cli_populates_long_dsh_prompts_past_64k_pipe_and_128k_char_caps(
    tmp_path: Path,
) -> None:
    """ADR-0024：离线播种可将超 64 KiB 管道旧限与超 128 KiB 字符旧限的预设写入 DSH 并完整读回。"""
    data_dir = tmp_path / "data"
    long_values = {
        "chat": "鞠" * 25_000,
        "summary": "s" * 140_000,
    }
    agent_path = _write(tmp_path, "agent-long.yaml", _agent_text(long_values))

    assert load_agent_prompt_seed(agent_path) == long_values

    result = _run_seed_cli(
        "--decision-seed-file",
        str(tmp_path / "absent-decision.yaml"),
        "--agent-seed-file",
        str(agent_path),
        "--agent-data-dir",
        str(data_dir),
    )
    output = _combined(result)
    assert result.returncode == 0, output
    assert "补齐 2 项，保留 0 项" in output
    assert AGENT_UNAVAILABLE_MESSAGE not in output

    host = AgentHost(data_dir=data_dir)
    client = DshManagementClient(lambda: host)
    await host.start()
    try:
        assert (await client.get_prompt("chat")).value == long_values["chat"]
        assert (await client.get_prompt("summary")).value == long_values["summary"]
    finally:
        await host.close()
