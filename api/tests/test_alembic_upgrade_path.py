"""Guard the migration order for installations that already ran fork migrations.

A database stamped with a revision only receives migrations that come *after*
it. Migrations that are already applied somewhere must never be re-parented
behind newer ones, or those installations would skip the newer migrations.
"""

from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

API_DIR = Path(__file__).resolve().parents[1]

# Revisions that existing installations may already be stamped with, and the
# migrations they must still receive when upgrading to the current head.
INSTALLED_REVISIONS = {
    "c82d4f6a9b10": {"d9e621a7f304"},
    "d9e621a7f304": {
        "d6a83e2b19f0",
        "8b24d9a76c10",
        "93d7a618f2c4",
        "f3a9c21b7e40",
        "eac3f1de7658",
        "c41e7a905b3d",
        "a7c4e9d2b1f0",
        "23d1c472b8ef",
        "ce9841b307ad",
        "7382d3120bcd",
    },
}


@pytest.fixture(scope="module")
def script_directory() -> ScriptDirectory:
    config = Config(str(API_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(API_DIR / "alembic"))
    return ScriptDirectory.from_config(config)


def test_single_head(script_directory):
    assert len(script_directory.get_heads()) == 1


@pytest.mark.parametrize("installed", sorted(INSTALLED_REVISIONS))
def test_installed_revision_receives_later_migrations(script_directory, installed):
    head = script_directory.get_current_head()
    pending = {
        revision.revision
        for revision in script_directory.iterate_revisions(head, installed)
        if revision.revision != installed
    }
    assert INSTALLED_REVISIONS[installed] <= pending
