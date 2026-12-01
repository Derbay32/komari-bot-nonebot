"""Komari Management 配置 Schema 测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from komari_bot.config.typed_config import (
    Field as ConfigField,
)
from komari_bot.config.typed_config import (
    TypedConfigModel,
    ensure_typed_config_model,
    typed_model_config,
)
from komari_bot.plugins.komari_management.config_schema import ManagementConfig


def _management_config(**values: object) -> ManagementConfig:
    return ManagementConfig.model_validate(
        {f"komari_management_{key}": value for key, value in values.items()}
    )


def _load_schema_class(plugin_name: str, class_name: str) -> type[Any]:
    """通过生产安全加载器取得配置表模型。

    与 Alembic env / 配置存储使用同一入口：按源文件加载 config_schema，
    不执行业务插件 ``__init__``，且同一模块不会重复注册。
    """
    model = ensure_typed_config_model(plugin_name)
    assert model is not None
    assert model.__name__ == class_name
    return cast("type[Any]", model)


@pytest.mark.parametrize(
    ("plugin_name", "class_name", "expected_mode"),
    [
        ("embedding_provider", "DynamicConfigSchema", "restart"),
        ("komari_context", "KomariContextConfigSchema", "immediate"),
        ("komari_memory", "KomariMemoryConfigSchema", "immediate"),
        ("komari_chat", "KomariChatConfigSchema", "immediate"),
        ("komari_sentry", "KomariSentryConfigSchema", "restart"),
        ("user_data", "DynamicConfigSchema", "restart"),
        ("group_history_summary", "DynamicConfigSchema", "immediate"),
        ("komari_decision", "KomariDecisionConfigSchema", "immediate"),
        ("komari_help", "DynamicConfigSchema", "immediate"),
        ("komari_knowledge", "DynamicConfigSchema", "immediate"),
        ("sr", "DynamicConfigSchema", "immediate"),
        ("komari_search", "DynamicConfigSchema", "immediate"),
        ("komari_custom", "DynamicConfigSchema", "immediate"),
    ],
)
def test_managed_config_schemas_declare_default_apply_mode(
    plugin_name: str,
    class_name: str,
    expected_mode: str,
) -> None:
    schema = _load_schema_class(plugin_name, class_name)
    schema_extra = schema.model_config["json_schema_extra"]

    assert isinstance(schema_extra, dict)
    assert schema_extra["default_apply_mode"] == expected_mode


@pytest.mark.parametrize(
    ("plugin_name", "class_name", "field_name"),
    [
        ("komari_memory", "KomariMemoryConfigSchema", "hindsight_api_key"),
        ("komari_search", "DynamicConfigSchema", "search_api_key"),
        ("komari_sentry", "KomariSentryConfigSchema", "dsn"),
    ],
)
def test_managed_secret_fields_use_explicit_schema_metadata(
    plugin_name: str,
    class_name: str,
    field_name: str,
) -> None:
    schema = _load_schema_class(plugin_name, class_name)
    field_extra = schema.model_fields[field_name].json_schema_extra

    assert isinstance(field_extra, dict)
    assert field_extra["secret"] is True


def test_embedding_provider_dynamic_schema_only_exposes_network_tuning_fields() -> None:
    schema = _load_schema_class("embedding_provider", "DynamicConfigSchema")
    assert set(schema().model_dump()) == {
        "request_connect_timeout_seconds",
        "request_read_timeout_seconds",
        "request_total_timeout_seconds",
        "request_retry_attempts",
        "request_retry_backoff_seconds",
        "response_max_bytes",
    }


def test_komari_custom_only_redis_db_overrides_restart_apply_mode() -> None:
    """Redis 客户端在会话管理器内缓存，只有 redis_db 需要重启生效。"""
    schema = _load_schema_class("komari_custom", "DynamicConfigSchema")

    overrides: dict[str, object] = {}
    for field_name, field_info in schema.model_fields.items():
        field_extra = field_info.json_schema_extra
        if isinstance(field_extra, dict) and "apply_mode" in field_extra:
            overrides[field_name] = field_extra["apply_mode"]
    assert overrides == {
        "knowledge_proposals_enabled": "immediate",
        "redis_db": "restart",
    }

    redis_db_description = schema.model_fields["redis_db"].description
    assert redis_db_description is not None
    assert "重启" in redis_db_description
    assert "不迁移" in redis_db_description


@pytest.mark.parametrize(
    ("field_name", "expected_tokens"),
    [
        ("required_votes", ("发布提案时", "已在投票中的提案")),
        ("proposal_expire_hours", ("发布提案时", "已在投票中的提案")),
        ("vote_emoji_id", ("进行中的提案", "新表情", "旧表情")),
    ],
)
def test_komari_custom_field_descriptions_expose_runtime_caveats(
    field_name: str,
    expected_tokens: tuple[str, ...],
) -> None:
    """用户可见字段说明必须披露发布时取值与表情切换语义。"""
    schema = _load_schema_class("komari_custom", "DynamicConfigSchema")
    description = schema.model_fields[field_name].description

    assert description is not None
    for token in expected_tokens:
        assert token in description, (field_name, token)


def test_management_registers_komari_context_config_resource() -> None:
    """TSK-192：context Redis 资源进入统一配置管理面。"""
    init_path = (
        Path(__file__).resolve().parents[2]
        / "komari_bot"
        / "plugins"
        / "komari_management"
        / "__init__.py"
    )
    source = init_path.read_text(encoding="utf-8")

    config_block = source.split("config_resources=(", 1)[1].split(
        "prompt_resources", 1
    )[0]
    assert '"komari_context"' in config_block


def test_management_registers_komari_chat_config_resource() -> None:
    """komari_chat 配置资源注册进管理面 config_resources（KOMARIBOT-7）。

    与既有 prompt 资源（ManagedPromptResource，独立注册表）区分：
    本断言只检查 config_resources 元组段。
    """
    init_path = (
        Path(__file__).resolve().parents[2]
        / "komari_bot"
        / "plugins"
        / "komari_management"
        / "__init__.py"
    )
    source = init_path.read_text(encoding="utf-8")

    config_block = source.split("config_resources=(", 1)[1].split(
        "prompt_resources", 1
    )[0]
    assert '"komari_chat"' in config_block


def test_management_config_schema_parses_origin_list_string() -> None:
    config = _management_config(
        api_allowed_origins=cast(
            "Any",
            '["https://ui.example.com", "http://localhost:3000"]',
        ),
        announce_status_page_url="https://status.example.com/komari",
    )

    assert config.komari_management_api_allowed_origins == [
        "https://ui.example.com",
        "http://localhost:3000",
    ]


def test_management_config_schema_defaults_are_safe() -> None:
    config = _management_config(
        announce_status_page_url="https://status.example.com/komari"
    )

    assert config.komari_management_api_enabled is False
    assert config.komari_management_api_credentials == []
    assert config.komari_management_api_allowed_origins == []
    assert isinstance(config.komari_management_announce_status_page_url, str)
    assert config.komari_management_announce_status_page_url
    assert config.komari_management_announce_max_group_count == 20
    assert config.komari_management_announce_send_interval_seconds == 1.0
    assert config.komari_management_announce_request_cooldown_seconds == 30.0


def test_management_config_schema_rejects_blank_status_page_url() -> None:
    with pytest.raises(
        ValueError, match="komari_management_announce_status_page_url 不能为空"
    ):
        _management_config(announce_status_page_url="   ")


def test_typed_config_schema_rejects_duplicate_section_ids() -> None:
    with pytest.raises(ValueError, match=r"分区 ID.*重复"):

        class _DuplicateSectionSchema(TypedConfigModel):
            model_config = typed_model_config(
                json_schema_extra={
                    "sections": [
                        {
                            "section_id": "runtime",
                            "display_name": "运行控制",
                            "order": 10,
                        },
                        {
                            "section_id": "runtime",
                            "display_name": "重复分区",
                            "order": 20,
                        },
                    ]
                }
            )

            enabled: bool = ConfigField(default=True)


def test_typed_config_schema_rejects_unknown_field_section_reference() -> None:
    with pytest.raises(ValueError, match="字段 enabled 引用了未声明分区 missing"):

        class _UnknownSectionSchema(TypedConfigModel):
            model_config = typed_model_config(
                json_schema_extra={
                    "sections": [
                        {
                            "section_id": "runtime",
                            "display_name": "运行控制",
                            "order": 10,
                        }
                    ]
                }
            )

            enabled: bool = ConfigField(
                default=True,
                json_schema_extra={"section_id": "missing"},
            )


def test_typed_config_schema_rejects_invalid_sections_shape() -> None:
    with pytest.raises(TypeError, match="sections 必须是列表"):

        class _InvalidSectionsShapeSchema(TypedConfigModel):
            model_config = typed_model_config(
                json_schema_extra={"sections": {"runtime": "运行控制"}}
            )

            enabled: bool = ConfigField(default=True)


def test_management_config_schema_normalizes_named_credentials() -> None:
    config = _management_config(
        api_credentials=cast(
            "Any",
            [
                {
                    "credential_id": " release-operator ",
                    "token": "  token-value-00000000  ",
                    "permissions": [
                        "CONFIG:WRITE",
                        "config:write",
                        "announce:send",
                    ],
                    "revoked_at": "2999-01-01T00:00:00Z",
                }
            ],
        ),
    )

    credential = config.komari_management_api_credentials[0]
    assert credential.credential_id == "release-operator"
    assert credential.token == "token-value-00000000"
    assert credential.permissions == ["config:write", "announce:send"]
    assert credential.revoked_at is not None


@pytest.mark.parametrize(
    "credentials",
    [
        [
            {
                "credential_id": "duplicate",
                "token": "first-token-00000000",
                "permissions": ["config:read"],
            },
            {
                "credential_id": "duplicate",
                "token": "second-token-0000000",
                "permissions": ["config:read"],
            },
        ],
        [
            {
                "credential_id": "first",
                "token": "duplicate-token-0000",
                "permissions": ["config:read"],
            },
            {
                "credential_id": "second",
                "token": "duplicate-token-0000",
                "permissions": ["config:write"],
            },
        ],
    ],
)
def test_management_config_schema_rejects_duplicate_credentials(
    credentials: list[dict[str, object]],
) -> None:
    with pytest.raises(ValueError, match=r"不允许重复|不允许复用"):
        _management_config(api_credentials=cast("Any", credentials))


def test_management_config_schema_rejects_invalid_permission() -> None:
    with pytest.raises(ValueError, match="无效的管理权限范围"):
        _management_config(
            api_credentials=cast(
                "Any",
                [
                    {
                        "credential_id": "operator",
                        "token": "operator-token-000000",
                        "permissions": ["CONFIG ADMIN"],
                    }
                ],
            )
        )


def test_management_config_schema_rejects_ambiguous_revocation_time() -> None:
    with pytest.raises(ValueError, match="revoked_at 必须包含明确时区"):
        _management_config(
            api_credentials=cast(
                "Any",
                [
                    {
                        "credential_id": "operator",
                        "token": "operator-token-000000",
                        "permissions": ["config:write"],
                        "revoked_at": "2026-07-17T03:00:00",
                    }
                ],
            )
        )
