from __future__ import annotations

from app.database.repositories import prompts as prompt_repo
from tests.support import create_group


def test_prompt_versions_increment_and_switch_current(db):
    create_group(db)
    with db.session() as session:
        first = prompt_repo.save_version(
            session, "10001", "第一版 Prompt", created_by="admin"
        )
        assert first.version_number == 1
        assert prompt_repo.current_version(session, "10001").id == first.id

        second = prompt_repo.save_version(
            session, "10001", "第二版 Prompt", created_by="admin"
        )
        assert second.version_number == 2
        assert prompt_repo.current_version(session, "10001").id == second.id

        versions = prompt_repo.list_versions(session, "10001")
        assert [version.version_number for version in versions] == [2, 1]
        assert versions[0].content == "第二版 Prompt"


def test_prompt_versions_are_isolated_per_group(db):
    create_group(db, "10001")
    create_group(db, "10002", "另一个群")
    with db.session() as session:
        prompt_repo.save_version(session, "10001", "A")
        prompt_repo.save_version(session, "10001", "A2")
        prompt_repo.save_version(session, "10002", "B")
        assert prompt_repo.current_version(session, "10001").content == "A2"
        assert prompt_repo.current_version(session, "10002").content == "B"
        assert [v.version_number for v in prompt_repo.list_versions(session, "10002")] == [1]


def test_missing_prompt_returns_none(db):
    create_group(db)
    with db.session() as session:
        assert prompt_repo.current_version(session, "10001") is None
        assert prompt_repo.list_versions(session, "10001") == []
