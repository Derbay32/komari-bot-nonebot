"""``tests.pg_support`` 共享 PostgreSQL 辅助的单元测试（不需要真实库）。

这些辅助是整个测试套件的唯一门控来源，所以它们自己的边界（空连接串、
``+asyncpg`` 方言后缀、主机/端口/库名判定、显式 skip）必须被单独钉住，
避免 30 多个真实库用例共享一个悄悄放宽或收紧的守卫。
"""

from __future__ import annotations

import pytest

from tests import pg_support


def test_to_asyncpg_url_strips_driver_suffix_once() -> None:
    assert (
        pg_support.to_asyncpg_url(
            "postgresql+asyncpg://user:pass@localhost:5432/komari_bot_test"
        )
        == "postgresql://user:pass@localhost:5432/komari_bot_test"
    )
    # 已经是 asyncpg 可解析的 scheme 时保持原样。
    plain = "postgresql://user@localhost/komari_bot_test"
    assert pg_support.to_asyncpg_url(plain) == plain


def test_to_asyncpg_url_defaults_to_gate_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        pg_support,
        "POSTGRES_URL",
        "postgresql+asyncpg://gate@localhost:5432/gate_db",
    )
    assert pg_support.to_asyncpg_url() == "postgresql://gate@localhost:5432/gate_db"


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (
            "postgresql+asyncpg://u:p@db.local:5432/app",
            "postgresql+asyncpg://u:p@db.local:5432/app",
        ),
        (
            "postgresql+asyncpg://u:p@db.local:5432/app",
            "postgresql://u:p@db.local:5432/app",
        ),
        (
            "postgresql://u@db.local/app",
            "postgresql+asyncpg://u@db.local:5432/app",
        ),
    ],
)
def test_same_database_accepts_equivalent_targets(left: str, right: str) -> None:
    assert pg_support.same_database(left, right) is True


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("", ""),
        ("", "postgresql+asyncpg://u@db.local:5432/app"),
        ("postgresql+asyncpg://u@db.local:5432/app", ""),
        (
            "postgresql+asyncpg://u@db.local:5432/app",
            "postgresql+asyncpg://u@db.local:5432/other",
        ),
        (
            "postgresql+asyncpg://u@db.local:5432/app",
            "postgresql+asyncpg://u@db.local:5543/app",
        ),
        (
            "postgresql+asyncpg://u@db.local:5432/app",
            "postgresql+asyncpg://u@other.local:5432/app",
        ),
    ],
)
def test_same_database_rejects_different_or_empty_targets(left: str, right: str) -> None:
    assert pg_support.same_database(left, right) is False


def test_require_postgres_skips_before_resolving_nonebot_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """门控缺失时必须先跳过：绝不调用 ``configured_database_url()``。"""

    monkeypatch.setattr(pg_support, "POSTGRES_URL", "")

    def _unexpected() -> str:
        pytest.fail("门控缺失时不得调用 configured_database_url()")

    monkeypatch.setattr(pg_support, "configured_database_url", _unexpected)
    with pytest.raises(pytest.skip.Exception):
        pg_support.require_postgres()


def test_require_postgres_skips_without_gate_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg_support, "POSTGRES_URL", "")
    with pytest.raises(pytest.skip.Exception):
        pg_support.require_postgres(
            configured_url="postgresql+asyncpg://u@db.local:5432/app"
        )


def test_require_postgres_skips_on_different_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pg_support,
        "POSTGRES_URL",
        "postgresql+asyncpg://u@db.local:5432/gate",
    )
    with pytest.raises(pytest.skip.Exception):
        pg_support.require_postgres(
            configured_url="postgresql+asyncpg://u@db.local:5432/other"
        )


def test_require_postgres_passes_on_same_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pg_support,
        "POSTGRES_URL",
        "postgresql+asyncpg://u@db.local:5432/app",
    )
    pg_support.require_postgres(
        configured_url="postgresql://u@db.local:5432/app",
    )


def test_require_postgres_defaults_to_configured_database_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = "postgresql+asyncpg://u@db.local:5432/app"
    monkeypatch.setattr(pg_support, "POSTGRES_URL", target)
    monkeypatch.setattr(pg_support, "configured_database_url", lambda: target)
    pg_support.require_postgres()


def test_configured_database_url_reads_nonebot_orm_config() -> None:
    """共享门控读取的是 ORM 实际配置，而不是另一个环境变量副本。"""

    from nonebot import get_driver

    expected = str(
        getattr(get_driver().config, "sqlalchemy_database_url", "") or ""
    )
    assert pg_support.configured_database_url() == expected
