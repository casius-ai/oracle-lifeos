"""Opt-in tests against an initialised, dedicated local application schema."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import os
from threading import Barrier

import pytest

from lifeos_db import LifeOSStore, OracleBackend, OracleSession, connect

pytestmark = [pytest.mark.live, pytest.mark.skipif(
    os.environ.get("ORACLE_LIFEOS_LIVE") != "1", reason="set ORACLE_LIFEOS_LIVE=1 for a dedicated live schema")]


@pytest.fixture
def live_project():
    with closing(connect()) as connection:
        store = LifeOSStore(OracleBackend(connection))
        project = store.create_project("Synthetic concurrency project", "Test readers", "Choose one writer", "Winning writer")
        yield connection, store, project
        # Delete only this test's records, never the schema or other projects.
        with connection.cursor() as cursor:
            for table in ("audit_log", "change_proposals", "decisions", "projects"):
                cursor.execute(f"DELETE FROM {table} WHERE project_id = :id", {"id": project})
        connection.commit()


def test_live_atomic_application_and_repeat(live_project):
    connection, store, project = live_project
    proposal = store.propose_change(project, {"title": "Applied title", "decision_text": "Synthetic decision"})
    store.approve_proposal(proposal, yes=True, output=io.StringIO())
    assert store.apply_proposal(proposal) == "applied"
    assert store.apply_proposal(proposal) == "already_applied"
    with connection.cursor() as cursor:
        cursor.execute("SELECT title, version FROM projects WHERE project_id=:id", {"id": project})
        assert cursor.fetchone() == ("Applied title", 1)
        cursor.execute("SELECT COUNT(*) FROM decisions WHERE project_id=:id", {"id": project})
        assert cursor.fetchone()[0] == 1
        cursor.execute("SELECT COUNT(*) FROM audit_log WHERE project_id=:id AND action='proposal_applied'", {"id": project})
        assert cursor.fetchone()[0] == 1


def test_two_connections_concurrent_writer_race(live_project, monkeypatch):
    connection, store, project = live_project
    proposals = [store.propose_change(project, {"title": title, "decision_text": title})
                 for title in ("Writer A", "Writer B")]
    for proposal in proposals:
        store.approve_proposal(proposal, yes=True, output=io.StringIO())
    # Both transactions hold different proposal locks, then reach the same project
    # UPDATE together. Oracle, not the fake or a Python mutex, arbitrates the race.
    barrier = Barrier(2, timeout=15)
    original_update = OracleSession.update_project

    def concurrent_update(self, project_id, expected_version, changes):
        barrier.wait()
        return original_update(self, project_id, expected_version, changes)

    monkeypatch.setattr(OracleSession, "update_project", concurrent_update)

    def writer(proposal):
        with closing(connect()) as writer_connection:
            return LifeOSStore(OracleBackend(writer_connection)).apply_proposal(proposal)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(writer, proposals))
    assert sorted(results) == ["applied", "conflict"]
    with connection.cursor() as cursor:
        cursor.execute("SELECT title, version FROM projects WHERE project_id=:id", {"id": project})
        title, version = cursor.fetchone()
        assert title in ("Writer A", "Writer B")
        assert version == 1
        cursor.execute("SELECT status FROM change_proposals WHERE project_id=:id", {"id": project})
        assert sorted(row[0] for row in cursor) == ["applied", "stale"]
        cursor.execute("SELECT decision_text FROM decisions WHERE project_id=:id", {"id": project})
        rows = cursor.fetchall()
        assert len(rows) == 1
        text = rows[0][0].read() if hasattr(rows[0][0], "read") else rows[0][0]
        assert text == title
        cursor.execute("SELECT action, COUNT(*) FROM audit_log WHERE project_id=:id "
                       "AND action IN ('proposal_applied','proposal_stale') GROUP BY action", {"id": project})
        assert dict(cursor.fetchall()) == {"proposal_applied": 1, "proposal_stale": 1}
