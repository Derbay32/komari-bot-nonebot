"""仍受支持的手工 SQL 默认值一致性测试。"""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_knowledge_manual_sql_matches_baseline_migration_default_dimension() -> None:
    migration_0002 = (
        PROJECT_ROOT / "migrations/versions/0002_typed_schema.py"
    ).read_text(encoding="utf-8")
    knowledge_sql = (
        PROJECT_ROOT / "komari_bot/plugins/komari_knowledge/init_db.sql"
    ).read_text(encoding="utf-8")

    assert 'os.environ.get("EMBEDDING_DIMENSION", "512")' in migration_0002
    assert "\\set embedding_dimension 512" in knowledge_sql
