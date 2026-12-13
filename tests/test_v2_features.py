"""Offline v0.2 integration tests using real graph and memory configuration APIs."""
import builtins
from contextlib import contextmanager
from copy import deepcopy
import io
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

import bootstrap_container as bootstrap
import handover_graph as handover
from lifeos_db import LifeOSStore, Refused
import memory_store
from test_lifeos_db import FakeBackend, TTY


@pytest.mark.parametrize("image,variable", [
    ("gvenzl/oracle-free:23.26.4", "ORACLE_PASSWORD"),
    ("docker.io/gvenzl/oracle-free@sha256:synthetic", "ORACLE_PASSWORD"),
    ("container-registry.oracle.com/database/free:latest", "ORACLE_PWD"),
    ("container-registry.oracle.com/database/free@sha256:synthetic", "ORACLE_PWD"),
])
def test_image_contract_selects_only_admin_secret(image, variable, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ORACLE_IMAGE", image)
    monkeypatch.setenv("ORACLE_PASSWORD", "synthetic-host-application-secret")
    monkeypatch.setattr(bootstrap, "ROOT", tmp_path)
    monkeypatch.setattr(bootstrap, "detect_runtime", lambda: ("docker", {}, "running"))
    monkeypatch.setattr(bootstrap, "credentials", lambda path: {
        "ORACLE_ADMIN_PASSWORD": "synthetic-admin-secret", "ORACLE_PASSWORD": "synthetic-app-secret"})
    monkeypatch.setattr(bootstrap.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=1))
    calls = []
    monkeypatch.setattr(bootstrap, "run_command", lambda command, **kw: calls.append((command, kw)))

    @contextmanager
    def ready(*args):
        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, *args):
                pass

            def fetchone(self):
                return (1,)
        yield SimpleNamespace(cursor=Cursor)

    monkeypatch.setattr(bootstrap, "wait_ready", ready)
    assert bootstrap.main(["--yes"]) == 0
    command, kwargs = calls[-1]
    assert command[-3:] == ["-e", variable, image]
    assert kwargs["environment"][variable] == "synthetic-admin-secret"
    assert "synthetic-admin-secret" not in " ".join(command)
    output = "".join(capsys.readouterr())
    assert "synthetic-admin-secret" not in output
    assert "synthetic-app-secret" not in output
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("image,variable", [
    (None, "ORACLE_PASSWORD"),
    ("container-registry.oracle.com/database/free:latest", "ORACLE_PWD"),
])
def test_dry_run_previews_contract_without_runtime_or_credentials(image, variable, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ORACLE_IMAGE", raising=False)
    if image:
        monkeypatch.setenv("ORACLE_IMAGE", image)
    monkeypatch.setattr(bootstrap, "ROOT", tmp_path)
    monkeypatch.setattr(bootstrap, "detect_runtime", lambda: pytest.fail("dry run accessed runtime"))
    monkeypatch.setattr(bootstrap, "credentials", lambda path: pytest.fail("dry run accessed credentials"))
    assert bootstrap.main(["--dry-run"]) == 0
    output = capsys.readouterr().out
    assert (image or "gvenzl/oracle-free:23.26.4") in output
    assert f"password variable: {variable}" in output
    assert "FREEPDB1" in output
    assert ".env (0600)" in output
    assert "127.0.0.1:1521:1521" in output
    assert list(tmp_path.iterdir()) == []


def test_unknown_image_refused_before_side_effects(monkeypatch, capsys):
    monkeypatch.setenv("ORACLE_IMAGE", "unrelated/image:latest")
    monkeypatch.setattr(bootstrap, "credentials", lambda path: pytest.fail("credentials accessed"))
    assert bootstrap.main(["--dry-run"]) == 2
    assert "Use gvenzl/oracle-free" in capsys.readouterr().err


@pytest.fixture
def graph_setup():
    pytest.importorskip("langgraph")
    backend = FakeBackend()
    store = LifeOSStore(backend)
    project = store.create_project("Garden", "Neighbours", "Choose seeds", "Soil quality")
    return store, backend, project


def paused_graph(graph_setup, stream=None):
    store, backend, project = graph_setup
    with handover.open_checkpointer("memory") as checkpointer:
        output = io.StringIO()
        graph = handover.build_graph(store, checkpointer, input_stream=stream or TTY("approve\n"), output=output)
    config = {"configurable": {"thread_id": "isolated-test-run"}}
    result = graph.invoke({"project_id": project, "changes": {
        "title": "Orchard", "decision_text": "Plant apples"}}, config)
    return graph, config, result, output


def test_real_graph_interrupt_approve_and_handover(graph_setup):
    from langgraph.types import Command
    store, backend, project = graph_setup
    graph, config, paused, output = paused_graph(graph_setup)
    proposal = paused["proposal_id"]
    assert paused["__interrupt__"][0].value["proposal_id"] == proposal
    assert graph.get_state(config).next == ("human_review",)
    assert backend.projects[project]["version"] == 0
    assert backend.proposals[proposal]["status"] == "pending"
    result = graph.invoke(Command(resume="approve"), config)
    assert result["result"] == "applied"
    assert result["handover"]["version"] == 1
    assert result["handover"]["ready"] is True
    assert backend.projects[project]["title"] == "Orchard"
    assert backend.recorded_decisions == [{"project_id": project, "decision_text": "Plant apples"}]
    assert "title: 'Garden' -> 'Orchard'" in output.getvalue()
    assert "Type approve" in output.getvalue()
    assert [audit["action"] for audit in backend.audits][-2:] == ["proposal_approved", "proposal_applied"]


def test_graph_reject_does_not_apply(graph_setup):
    from langgraph.types import Command
    store, backend, project = graph_setup
    before = deepcopy(backend.projects)
    graph, config, paused, _ = paused_graph(graph_setup)
    result = graph.invoke(Command(resume="reject"), config)
    assert result["result"] == "rejected"
    assert backend.proposals[paused["proposal_id"]]["status"] == "rejected"
    assert backend.projects == before
    assert backend.recorded_decisions == []
    assert result["handover"]["version"] == 0
    assert backend.audits[-1]["action"] == "proposal_rejected"
    with pytest.raises(Refused, match="approved"):
        store.apply_proposal(paused["proposal_id"])


def test_graph_conflict_never_overwrites_or_records_stale_decision(graph_setup):
    from langgraph.types import Command
    store, backend, project = graph_setup
    graph, config, paused, _ = paused_graph(graph_setup)
    winner = store.propose_change(project, {"title": "Newer title"})
    store.approve_proposal(winner, input_stream=TTY("approve\n"), output=io.StringIO())
    store.apply_proposal(winner)
    result = graph.invoke(Command(resume="approve"), config)
    assert result["result"] == "conflict"
    assert backend.proposals[paused["proposal_id"]]["status"] == "stale"
    assert backend.projects[project]["title"] == "Newer title"
    assert backend.projects[project]["version"] == 1
    assert backend.recorded_decisions == []
    assert result["handover"]["version"] == 1
    assert backend.audits[-1]["action"] == "proposal_stale"


@pytest.mark.parametrize("stream,message", [(io.StringIO("approve\n"), "TTY"), (TTY("no\n"), "cancelled")])
def test_graph_resume_cannot_bypass_interactive_approval(graph_setup, stream, message):
    from langgraph.types import Command
    _, backend, project = graph_setup
    graph, config, paused, _ = paused_graph(graph_setup, stream)
    with pytest.raises(Refused, match=message):
        graph.invoke(Command(resume="approve"), config)
    assert backend.proposals[paused["proposal_id"]]["status"] == "pending"
    assert backend.projects[project]["version"] == 0
    assert backend.recorded_decisions == []


def test_rejection_audit_failure_rolls_back():
    backend = FakeBackend()
    store = LifeOSStore(backend)
    project = store.create_project("Garden")
    proposal = store.propose_change(project, {"title": "Orchard"})
    backend.fail_action = "proposal_rejected"
    with pytest.raises(RuntimeError, match="audit failure"):
        store.reject_proposal(proposal)
    assert backend.proposals[proposal]["status"] == "pending"
    assert backend.projects[project]["version"] == 0


def test_oracle_checkpointer_requires_explicit_configuration(monkeypatch):
    pytest.importorskip("langgraph_oracledb")
    for name in ("ORACLE_CHECKPOINT_USER", "ORACLE_CHECKPOINT_PASSWORD", "ORACLE_CHECKPOINT_DSN"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(handover.GraphUnavailable, match="ORACLE_CHECKPOINT_USER"):
        with handover.open_checkpointer("oracle"):
            pytest.fail("unconfigured Oracle checkpointer opened")


def test_optional_import_errors_are_actionable(monkeypatch):
    real_import = builtins.__import__

    def without_extras(name, *args, **kwargs):
        if name.startswith(("langgraph", "oracleagentmemory")):
            raise ImportError("not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_extras)
    with pytest.raises(handover.GraphUnavailable, match=r"\.\[graph\]"):
        handover.graph_dependencies()
    with pytest.raises(handover.GraphUnavailable, match=r"\.\[graph\]"):
        with handover.open_checkpointer("oracle"):
            pytest.fail("missing extra accepted")
    with pytest.raises(memory_store.MemoryUnavailable, match=r"\.\[memory\]"):
        memory_store.memory_dependencies()


def test_memory_rejects_python_310_before_import(monkeypatch):
    monkeypatch.setattr(memory_store.sys, "version_info", (3, 10, 99))
    with pytest.raises(memory_store.MemoryUnavailable, match="Python 3.11"):
        memory_store.memory_dependencies()


def test_real_memory_configuration_needs_no_models_or_database(monkeypatch, capsys):
    pytest.importorskip("oracleagentmemory")
    from oracleagentmemory.core import MemoryExtractionConfig, SchemaPolicy, SearchStrategy, SearchIndexSyncMode
    import oracledb
    monkeypatch.delenv("ORACLE_MEMORY_SCHEMA_OWNER", raising=False)
    monkeypatch.setattr(oracledb, "connect", lambda **kw: pytest.fail("offline config opened database"))
    config = memory_store.memory_config()
    assert isinstance(config["memory_extraction_config"], MemoryExtractionConfig)
    assert config["memory_extraction_config"].extract_memories is False
    assert config["memory_extraction_config"].enable_context_summary is False
    assert config["search_strategy"] == SearchStrategy.KEYWORD
    assert config["search_index_sync"] == SearchIndexSyncMode.ON_COMMIT
    assert config["schema_policy"] == SchemaPolicy.REQUIRE_EXISTING
    assert "llm" not in config and "embedder" not in config
    assert memory_store.memory_config(initialise=True)["schema_policy"] == SchemaPolicy.CREATE_IF_EMPTY
    with pytest.raises(memory_store.MemoryUnavailable, match="dedicated owner"):
        memory_store.memory_config(initialise=True, schema_owner="lifeos_memory")
    assert memory_store.main(["check-config"]) == 0
    assert "extraction disabled" in capsys.readouterr().out


def test_memory_factory_passes_sdk_configuration(monkeypatch):
    pytest.importorskip("oracleagentmemory")
    import oracleagentmemory.core as core
    captured = {}

    def client(**kwargs):
        captured.update(kwargs)
        return captured

    monkeypatch.setattr(core, "OracleAgentMemory", client)
    connection = object()
    memory_store.create_memory(connection, schema_owner="lifeos_memory")
    assert captured["connection"] is connection
    assert captured["schema_owner"] == "lifeos_memory"
    assert captured["memory_extraction_config"].extract_memories is False
    assert captured["search_strategy"] == core.SearchStrategy.KEYWORD


@pytest.mark.parametrize("stream,error", [(io.StringIO("store\n"), "TTY"), (TTY("no\n"), "cancelled")])
def test_memory_writes_require_exact_interactive_confirmation(stream, error):
    with pytest.raises(Refused, match=error):
        memory_store.confirm_write("Preview exact memory text", input_stream=stream, output=io.StringIO())


def test_installer_dry_run_previews_optional_bundle_without_writes(tmp_path):
    import os
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(["bash", str(root / "install.sh"), "--dry-run"],
                            env={**os.environ, "HOME": str(tmp_path)}, capture_output=True, text=True)
    assert result.returncode == 0
    assert "handover_graph.py" in result.stdout
    assert "memory_store.py" in result.stdout
    assert "sql/03_memory_user.sql" in result.stdout
    assert ".[graph]" in result.stdout
    assert "Dry run: no files changed" in result.stdout
    assert list(tmp_path.iterdir()) == []
