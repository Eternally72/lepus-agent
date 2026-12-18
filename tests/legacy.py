"""Open real SQLite profiles using a historical prefix of the migration plan."""

from unittest.mock import patch

from lepus_agent.application import migrations


def schema_at(version: int):
    return patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:version])
