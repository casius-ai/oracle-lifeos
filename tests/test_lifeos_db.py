"""Deterministic behavioural tests without a database or container engine."""
from contextlib import contextmanager
from copy import deepcopy
import io
import json
from pathlib import Path
import stat
import sys
from threading import RLock
from types import SimpleNamespace

import pytest

from lifeos_db import LifeOSStore, Refused, sql_statements
import bootstrap_container as bootstrap
import preflight


class FakeBackend:
    def __init__(self):
        self.projects = {}
        self.proposals = {}
        self.recorded_decisions = []
        self.audits = []
        self.fail_action = None
        self.lock = RLock()

    @contextmanager
    def transaction(self):
        with self.lock:
            snapshot = deepcopy((self.projects, self.proposals, self.recorded_decisions, self.audits))
            try:
                yield self
            except BaseException:
                self.projects, self.proposals, self.recorded_decisions, self.audits = snapshot
                raise

    def project(self, project_id, lock=False):
        return deepcopy(self.projects[project_id])

    def insert_project(self, project):
        self.projects[project["project_id"]] = deepcopy(project)

    def decisions(self, project_id):
        return [deepcopy(d) for d in self.recorded_decisions if d["project_id"] == project_id]

    def decision(self, project_id, text):
        self.recorded_decisions.append({"project_id": project_id, "decision_text": text})

    def proposal(self, proposal_id, lock=False):
        return deepcopy(self.proposals[proposal_id])

    def insert_proposal(self, proposal):
        self.proposals[proposal["proposal_id"]] = deepcopy(proposal)

    def proposal_status(self, proposal_id, status):
        self.proposals[proposal_id]["status"] = status

    def update_project(self, project_id, expected_version, changes):
        project = self.projects[project_id]
        if project["version"] != expected_version:
            return False
        project.update(changes)
        project["version"] += 1
        return True

    def move_decisions(self, source, target):
        for decision in self.recorded_decisions:
            if decision["project_id"] == source:
                decision["project_id"] = target

    def audit(self, project_id, action, details):
        if action == self.fail_action:
            raise RuntimeError("Injected audit failure")
        self.audits.append({"project_id": project_id, "action": action, "details": deepcopy(details)})


class TTY(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def setup():
    backend = FakeBackend()
    store = LifeOSStore(backend)
    project = store.create_project("Garden", "Local gardeners", "Choose seeds", "Soil quality")
    return store, backend, project


def approve(store, proposal):
    store.approve_proposal(proposal, yes=True, output=io.StringIO())


def test_exact_five_line_brief_and_separate_decisions(setup):
    store, _, project = setup
    assert store.get_brief(project).splitlines() == [
        "Title: Garden", "Goal / audience: Local gardeners", "Next decision: Choose seeds",
        "Still unknown: Soil quality", "Status: active"]
    store.add_decision(project, "Use raised beds\nfor drainage")
    brief, decisions = store.get_brief(project).split("\n\nDecisions:\n")
    assert len(brief.splitlines()) == 5
    assert decisions == "- Use raised beds for drainage"


def test_multiline_project_text_cannot_break_five_line_brief(setup):
    store, _, _ = setup
    project = store.create_project("Two\nlines", "A\r\nB")
    assert len(store.get_brief(project).splitlines()) == 5
    assert "Title: Two lines\n" in store.get_brief(project)


def test_approval_previews_diff_and_does_not_mutate_project(setup):
    store, backend, project = setup
    before = deepcopy(backend.projects)
    proposal = store.propose_change(project, {"title": "Orchard"})
    output = io.StringIO()
    store.approve_proposal(proposal, input_stream=TTY("approve\n"), output=output)
    assert "title: 'Garden' -> 'Orchard'" in output.getvalue()
    assert backend.projects == before
    assert backend.proposals[proposal]["status"] == "approved"
    assert backend.audits[-1]["action"] == "proposal_approved"


def test_atomic_apply_bumps_version_records_decision_and_audit(setup):
    store, backend, project = setup
    proposal = store.propose_change(project, {"title": "Orchard", "decision_text": "Plant apples"})
    approve(store, proposal)
    assert store.apply_proposal(proposal) == "applied"
    assert backend.projects[project]["title"] == "Orchard"
    assert backend.projects[project]["version"] == 1
    assert backend.recorded_decisions == [{"project_id": project, "decision_text": "Plant apples"}]
    assert backend.proposals[proposal]["status"] == "applied"
    assert backend.audits[-1]["action"] == "proposal_applied"
    assert backend.audits[-1]["details"]["proposal_id"] == proposal


def test_failure_rolls_back_project_decision_proposal_and_audit(setup):
    store, backend, project = setup
    proposal = store.propose_change(project, {"title": "Orchard", "decision_text": "Plant apples"})
    approve(store, proposal)
    before = deepcopy((backend.projects, backend.proposals, backend.recorded_decisions, backend.audits))
    backend.fail_action = "proposal_applied"
    with pytest.raises(RuntimeError, match="audit failure"):
        store.apply_proposal(proposal)
    assert (backend.projects, backend.proposals, backend.recorded_decisions, backend.audits) == before


def test_stale_version_refuses_without_mutating_project_or_decisions(setup):
    store, backend, project = setup
    first = store.propose_change(project, {"title": "Orchard"})
    stale = store.propose_change(project, {"title": "Wrong", "decision_text": "Must not appear"})
    approve(store, first)
    approve(store, stale)
    store.apply_proposal(first)
    before = deepcopy(backend.projects)
    assert store.apply_proposal(stale) == "conflict"
    assert backend.projects == before
    assert backend.recorded_decisions == []
    assert backend.proposals[stale]["status"] == "stale"
    assert backend.audits[-1]["action"] == "proposal_stale"


def test_repeat_application_is_idempotent(setup):
    store, backend, project = setup
    proposal = store.propose_change(project, {"decision_text": "Keep compost"})
    approve(store, proposal)
    store.apply_proposal(proposal)
    before = deepcopy((backend.projects, backend.proposals, backend.recorded_decisions, backend.audits))
    assert store.apply_proposal(proposal) == "already_applied"
    assert (backend.projects, backend.proposals, backend.recorded_decisions, backend.audits) == before
    assert backend.projects[project]["version"] == 1


@pytest.mark.parametrize("changes", [
    {"version": 99}, {"project_id": "other"}, {"title = NULL": "injection"},
    {"title": "Fine", "extra": "no"}, {}, {"title": " "}, {"title": 3}, ["title"],
])
def test_allowlist_rejection(setup, changes):
    store, backend, project = setup
    with pytest.raises(Refused):
        store.propose_change(project, changes)
    assert backend.proposals == {}


def test_apply_revalidates_stored_changes(setup):
    store, backend, project = setup
    proposal = store.propose_change(project, {"title": "Safe"})
    approve(store, proposal)
    backend.proposals[proposal]["changes"]["version"] = 90
    with pytest.raises(Refused):
        store.apply_proposal(proposal)
    assert backend.projects[project]["version"] == 0


def test_pending_and_rejected_proposals_cannot_apply(setup):
    store, backend, project = setup
    proposal = store.propose_change(project, {"title": "New"})
    for status in ("pending", "rejected", "stale"):
        backend.proposals[proposal]["status"] = status
        with pytest.raises(Refused, match="approved"):
            store.apply_proposal(proposal)
    assert backend.projects[project]["title"] == "Garden"


def test_tty_guard_and_cancel_leave_pending(setup):
    store, backend, project = setup
    proposal = store.propose_change(project, {"title": "New"})
    with pytest.raises(Refused, match="TTY"):
        store.approve_proposal(proposal, input_stream=io.StringIO("approve\n"), output=io.StringIO())
    with pytest.raises(Refused, match="cancelled"):
        store.approve_proposal(proposal, input_stream=TTY("no\n"), output=io.StringIO())
    assert backend.proposals[proposal]["status"] == "pending"
    approve(store, proposal)
    assert backend.proposals[proposal]["status"] == "approved"


def test_decision_addition_is_audited_and_rolls_back_on_failure(setup):
    store, backend, project = setup
    store.add_decision(project, "Use rainwater")
    assert backend.audits[-1]["action"] == "decision_added"
    backend.fail_action = "decision_added"
    with pytest.raises(RuntimeError):
        store.add_decision(project, "Should roll back")
    assert [d["decision_text"] for d in backend.recorded_decisions] == ["Use rainwater"]


def test_merge_refusal_requires_matching_approval_and_tty(setup):
    store, backend, target = setup
    source = store.create_project("Source")
    with pytest.raises(Refused, match="Automatic merges"):
        store.merge_projects(source, target)
    proposal = store.propose_merge(source, target)
    with pytest.raises(Refused, match="approved merge"):
        store.merge_projects(source, target, proposal, input_stream=TTY("merge\n"))
    approve(store, proposal)
    with pytest.raises(Refused, match="Automatic merges"):
        store.merge_projects(source, target, proposal, input_stream=io.StringIO("merge\n"))
    with pytest.raises(Refused, match="interactive"):
        store.apply_proposal(proposal)
    assert backend.projects[source]["status"] == "active"


def test_confirmed_merge_preserves_source_and_moves_decisions(setup):
    store, backend, target = setup
    source = store.create_project("Source")
    store.add_decision(source, "Keep original decision")
    proposal = store.propose_merge(source, target)
    approve(store, proposal)
    assert store.merge_projects(source, target, proposal, input_stream=TTY("merge\n"), output=io.StringIO()) == "applied"
    assert backend.projects[source]["status"] == "merged"
    assert backend.projects[source]["version"] == backend.projects[target]["version"] == 1
    assert all(d["project_id"] == target for d in backend.recorded_decisions)
    assert backend.recorded_decisions[0]["decision_text"] == "Keep original decision"
    assert backend.audits[-1]["action"] == "projects_merged"


def test_changed_source_makes_merge_stale(setup):
    store, backend, target = setup
    source = store.create_project("Source")
    merge = store.propose_merge(source, target)
    approve(store, merge)
    change = store.propose_change(source, {"title": "New source"})
    approve(store, change)
    store.apply_proposal(change)
    assert store.merge_projects(source, target, merge, input_stream=TTY("merge\n")) == "conflict"
    assert backend.proposals[merge]["status"] == "stale"
    assert backend.projects[target]["version"] == 0


def test_handover_includes_brief_and_readiness(setup):
    store, _, project = setup
    result = store.verify_handover(project)
    assert result["ready"] is True
    assert result["missing"] == []
    assert result["brief"] == store.get_brief(project)


def test_schema_statements_have_no_driver_terminators():
    path = Path(__file__).resolve().parents[1] / "sql" / "02_schema.sql"
    statements = sql_statements(path.read_text())
    assert sum(statement.startswith("CREATE TABLE") for statement in statements) == 4
    assert all(not statement.endswith(";") for statement in statements)


@pytest.mark.parametrize("engine,raw,memory,architecture", [
    ("docker", {"MemTotal": 8 * preflight.GIB, "Architecture": "aarch64"}, 8 * preflight.GIB, "aarch64"),
    ("podman", {"host": {"memTotal": 4 * preflight.GIB, "arch": "arm64"}}, 4 * preflight.GIB, "arm64"),
])
def test_preflight_runtime_parsing(engine, raw, memory, architecture):
    assert preflight.parse_runtime_info(json.dumps(raw), engine) == {"memory_bytes": memory, "architecture": architecture}


def test_preflight_falls_back_from_stopped_docker_to_podman(monkeypatch):
    monkeypatch.setattr(preflight.shutil, "which", lambda name: name)
    monkeypatch.setattr(preflight.subprocess, "run", lambda command, **kwargs: SimpleNamespace(
        returncode=1 if command[0] == "docker" else 0,
        stdout=json.dumps({"host": {"memTotal": 8 * preflight.GIB}})))
    engine, info, _ = preflight.detect_runtime()
    assert engine == "podman"
    assert info["memory_bytes"] == 8 * preflight.GIB


def test_preflight_reports_resource_failures(monkeypatch):
    monkeypatch.setattr(preflight, "detect_runtime", lambda: ("docker", {"memory_bytes": preflight.GIB}, "running"))
    monkeypatch.setattr(preflight, "host_memory", lambda: 8 * preflight.GIB)
    monkeypatch.setattr(preflight.shutil, "disk_usage", lambda path: SimpleNamespace(free=preflight.GIB))
    monkeypatch.setattr(preflight, "check_port", lambda: False)
    monkeypatch.setattr(preflight.importlib.util, "find_spec", lambda name: None)
    report = preflight.report()
    assert report["ok"] is False
    assert {check["name"] for check in report["checks"] if not check["ok"]} == {
        "runtime_ram", "disk", "port", "oracledb"}


def test_credentials_are_private_strong_and_not_printed(tmp_path, capsys):
    path = tmp_path / ".env"
    values = bootstrap.credentials(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(values["ORACLE_PASSWORD"]) >= 48
    assert values["ORACLE_ADMIN_PASSWORD"] != values["ORACLE_PASSWORD"]
    assert bootstrap.credentials(path) == values
    captured = capsys.readouterr()
    assert values["ORACLE_PASSWORD"] not in captured.out + captured.err
    path.chmod(0o644)
    with pytest.raises(ValueError, match="0600"):
        bootstrap.credentials(path)


def test_bootstrap_dry_run_has_no_side_effects(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bootstrap, "ROOT", tmp_path)
    monkeypatch.setattr(bootstrap, "detect_runtime", lambda: pytest.fail("dry run must not invoke a runtime"))
    assert bootstrap.main(["--dry-run"]) == 0
    assert list(tmp_path.iterdir()) == []
    assert "127.0.0.1:1521:1521" in capsys.readouterr().out


def test_readiness_retries_ora_12514_without_printing_secret(monkeypatch, capsys):
    class ConnectionError(Exception):
        pass
    monkeypatch.setitem(sys.modules, "oracledb", SimpleNamespace(Error=ConnectionError))
    calls = []
    ready = object()

    def connect(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise ConnectionError("ORA-12514: service registering")
        return ready

    result = bootstrap.wait_ready({"ORACLE_ADMIN_PASSWORD": "synthetic-secret", "ORACLE_DSN": "local"},
                                  connect_fn=connect, sleep=lambda seconds: None, clock=lambda: 0)
    assert result is ready
    assert len(calls) == 2
    assert "synthetic-secret" not in "".join(capsys.readouterr())
