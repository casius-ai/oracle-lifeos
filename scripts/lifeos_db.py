# /// script
# requires-python = ">=3.10"
# dependencies = ["oracledb>=2.0"]
# ///
"""Human-approved project changes, using Oracle thin mode or an injected backend."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
from typing import ContextManager, Protocol
from uuid import uuid4

FIELDS = frozenset({"title", "goal_audience", "next_decision", "still_unknown", "status"})


class Refused(ValueError):
    """A requested operation violates the approval protocol."""


class Session(Protocol):
    def project(self, project_id: str, lock: bool = False) -> dict: ...
    def insert_project(self, project: dict) -> None: ...
    def decisions(self, project_id: str) -> list[dict]: ...
    def decision(self, project_id: str, text: str) -> None: ...
    def proposal(self, proposal_id: str, lock: bool = False) -> dict: ...
    def insert_proposal(self, proposal: dict) -> None: ...
    def proposal_status(self, proposal_id: str, status: str) -> None: ...
    def update_project(self, project_id: str, expected_version: int, changes: dict) -> bool: ...
    def move_decisions(self, source: str, target: str) -> None: ...
    def audit(self, project_id: str, action: str, details: dict) -> None: ...


class Backend(Protocol):
    def transaction(self) -> ContextManager[Session]: ...


def validate_changes(changes: dict) -> None:
    if not isinstance(changes, dict) or not changes or set(changes) - (FIELDS | {"decision_text"}):
        raise Refused("Provide only allowlisted project fields and optional decision_text")
    if any(not isinstance(value, str) or not value.strip() for value in changes.values()):
        raise Refused("Change values must be non-empty strings")


def one_line(value: str) -> str:
    return " ".join(value.split())


class LifeOSStore:
    def __init__(self, backend: Backend):
        self.backend = backend

    def create_project(self, title: str, goal_audience: str = "Not yet defined",
                       next_decision: str = "Define the next decision",
                       still_unknown: str = "Not yet explored", status: str = "active") -> str:
        changes = dict(title=title, goal_audience=goal_audience, next_decision=next_decision,
                       still_unknown=still_unknown, status=status)
        validate_changes(changes)
        project_id = str(uuid4())
        with self.backend.transaction() as tx:
            tx.insert_project(dict(project_id=project_id, version=0, **changes))
            tx.audit(project_id, "project_created", changes)
        return project_id

    def get_brief(self, project_id: str) -> str:
        with self.backend.transaction() as tx:
            project = tx.project(project_id)
            decisions = tx.decisions(project_id)
        labels = [("Title", "title"), ("Goal / audience", "goal_audience"),
                  ("Next decision", "next_decision"), ("Still unknown", "still_unknown"),
                  ("Status", "status")]
        brief = "\n".join(f"{label}: {one_line(project[key])}" for label, key in labels)
        if decisions:
            brief += "\n\nDecisions:\n" + "\n".join("- " + one_line(d["decision_text"]) for d in decisions)
        return brief

    def add_decision(self, project_id: str, text: str) -> None:
        validate_changes({"decision_text": text})
        with self.backend.transaction() as tx:
            tx.project(project_id)
            tx.decision(project_id, text)
            tx.audit(project_id, "decision_added", {"decision_text": text})

    def propose_change(self, project_id: str, changes: dict) -> str:
        validate_changes(changes)
        with self.backend.transaction() as tx:
            project = tx.project(project_id)
            return self._propose(tx, project, "change", changes)

    def propose_merge(self, source: str, target: str) -> str:
        if source == target:
            raise Refused("A project cannot merge into itself")
        with self.backend.transaction() as tx:
            source_project = tx.project(source)
            target_project = tx.project(target)
            return self._propose(tx, target_project, "merge", {
                "source_project_id": source, "source_version": source_project["version"]})

    @staticmethod
    def _propose(tx: Session, project: dict, kind: str, changes: dict) -> str:
        proposal_id = str(uuid4())
        tx.insert_proposal(dict(proposal_id=proposal_id, project_id=project["project_id"],
                                expected_version=project["version"], kind=kind,
                                changes=changes, status="pending"))
        tx.audit(project["project_id"], "proposal_created", {"proposal_id": proposal_id, "kind": kind})
        return proposal_id

    def approve_proposal(self, proposal_id: str, *, yes: bool = False, input_stream=None,
                         output=None, confirm=None) -> None:
        input_stream = sys.stdin if input_stream is None else input_stream
        output = sys.stdout if output is None else output
        # Keep the proposal locked from preview through approval, so the preview cannot change.
        with self.backend.transaction() as tx:
            proposal = tx.proposal(proposal_id, lock=True)
            if proposal["status"] != "pending":
                raise Refused("Only pending proposals can be approved")
            project = tx.project(proposal["project_id"])
            if proposal["kind"] == "merge":
                print(f"Merge {proposal['changes']['source_project_id']} into {project['project_id']}", file=output)
            else:
                validate_changes(proposal["changes"])
                for field, value in sorted(proposal["changes"].items()):
                    print(f"{field}: {project.get(field)!r} -> {value!r}", file=output)
            if not yes:
                if not input_stream.isatty():
                    raise Refused("Approval requires an interactive TTY; --yes explicitly bypasses this for tests")
                print("Type approve to approve this exact proposal: ", end="", file=output, flush=True)
                answer = confirm() if confirm else input_stream.readline().strip()
                if answer != "approve":
                    raise Refused("Approval cancelled")
            tx.proposal_status(proposal_id, "approved")
            tx.audit(project["project_id"], "proposal_approved", {"proposal_id": proposal_id})

    def reject_proposal(self, proposal_id: str) -> None:
        """Reject a pending proposal without changing the project."""
        with self.backend.transaction() as tx:
            proposal = tx.proposal(proposal_id, lock=True)
            if proposal["status"] != "pending":
                raise Refused("Only pending proposals can be rejected")
            tx.proposal_status(proposal_id, "rejected")
            tx.audit(proposal["project_id"], "proposal_rejected", {"proposal_id": proposal_id})

    def apply_proposal(self, proposal_id: str) -> str:
        with self.backend.transaction() as tx:
            proposal = tx.proposal(proposal_id, lock=True)
            if proposal["kind"] != "change":
                raise Refused("Merge proposals require merge-projects and interactive confirmation")
            if proposal["status"] == "applied":
                return "already_applied"
            if proposal["status"] != "approved":
                raise Refused("Proposal must be approved before application")
            changes = proposal["changes"]
            validate_changes(changes)
            fields = {key: value for key, value in changes.items() if key in FIELDS}
            if not tx.update_project(proposal["project_id"], proposal["expected_version"], fields):
                tx.proposal_status(proposal_id, "stale")
                tx.audit(proposal["project_id"], "proposal_stale", {"proposal_id": proposal_id})
                return "conflict"
            if "decision_text" in changes:
                tx.decision(proposal["project_id"], changes["decision_text"])
            tx.proposal_status(proposal_id, "applied")
            tx.audit(proposal["project_id"], "proposal_applied", {"proposal_id": proposal_id, "changes": changes})
        return "applied"

    def merge_projects(self, source: str, target: str, proposal_id: str | None = None,
                       *, input_stream=None, output=None) -> str:
        stream = sys.stdin if input_stream is None else input_stream
        output = sys.stdout if output is None else output
        if not proposal_id or not stream.isatty():
            raise Refused("Automatic merges are refused: an approved merge proposal and interactive confirmation are required")
        with self.backend.transaction() as tx:
            proposal = tx.proposal(proposal_id, lock=True)
            if (proposal["kind"] != "merge" or proposal["status"] != "approved"
                    or proposal["project_id"] != target
                    or proposal["changes"]["source_project_id"] != source):
                raise Refused("An approved merge proposal matching both projects is required")
            projects = {key: tx.project(key, lock=True) for key in sorted((source, target))}
            if (projects[source]["version"] != proposal["changes"]["source_version"]
                    or projects[target]["version"] != proposal["expected_version"]):
                tx.proposal_status(proposal_id, "stale")
                tx.audit(target, "proposal_stale", {"proposal_id": proposal_id})
                return "conflict"
            print(f"Move decisions from {source} to {target}; mark source merged. Type merge: ",
                  end="", file=output, flush=True)
            if stream.readline().strip() != "merge":
                raise Refused("Merge cancelled")
            if not tx.update_project(target, proposal["expected_version"], {}):
                raise Refused("Target changed during merge")
            if not tx.update_project(source, proposal["changes"]["source_version"], {"status": "merged"}):
                raise Refused("Source changed during merge")
            tx.move_decisions(source, target)
            tx.decision(target, f"Merged project: {projects[source]['title']} ({source})")
            tx.proposal_status(proposal_id, "applied")
            tx.audit(target, "projects_merged", {"source_project_id": source, "proposal_id": proposal_id})
        return "applied"

    def verify_handover(self, project_id: str) -> dict:
        with self.backend.transaction() as tx:
            project = tx.project(project_id)
            missing = sorted(key for key in FIELDS if not project[key].strip())
        return {"project_id": project_id, "ready": not missing, "missing": missing,
                "version": project["version"], "brief": self.get_brief(project_id)}


class OracleSession:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql: str, binds: dict | None = None):
        cursor = self.connection.cursor()
        try:
            cursor.execute(sql, binds or {})
        except BaseException:
            cursor.close()
            raise
        return cursor

    def _one(self, sql: str, binds: dict) -> dict:
        with self.execute(sql, binds) as cursor:
            row = cursor.fetchone()
            if row is None:
                raise Refused("Record not found")
            return {column[0].lower(): value.read() if hasattr(value, "read") else value
                    for column, value in zip(cursor.description, row)}

    def project(self, project_id, lock=False):
        return self._one("SELECT project_id, title, goal_audience, next_decision, still_unknown, status, version "
                         "FROM projects WHERE project_id = :id" + (" FOR UPDATE" if lock else ""), {"id": project_id})

    def insert_project(self, project):
        with self.execute("INSERT INTO projects (project_id,title,goal_audience,next_decision,still_unknown,status,version) "
                          "VALUES (:project_id,:title,:goal_audience,:next_decision,:still_unknown,:status,:version)", project):
            pass

    def decisions(self, project_id):
        with self.execute("SELECT decision_id, decision_text FROM decisions WHERE project_id = :id "
                          "ORDER BY created_at, decision_id", {"id": project_id}) as cursor:
            return [{"decision_id": row[0], "decision_text": row[1].read() if hasattr(row[1], "read") else row[1]}
                    for row in cursor]

    def decision(self, project_id, text):
        with self.execute("INSERT INTO decisions (decision_id, project_id, decision_text) VALUES (:id,:project_id,:text)",
                          {"id": str(uuid4()), "project_id": project_id, "text": text}):
            pass

    def proposal(self, proposal_id, lock=False):
        result = self._one("SELECT proposal_id, project_id, expected_version, kind, changes, status "
                           "FROM change_proposals WHERE proposal_id = :id" + (" FOR UPDATE" if lock else ""),
                           {"id": proposal_id})
        result["changes"] = json.loads(result["changes"])
        return result

    def insert_proposal(self, proposal):
        binds = {**proposal, "changes": json.dumps(proposal["changes"])}
        with self.execute("INSERT INTO change_proposals (proposal_id,project_id,expected_version,kind,changes,status) "
                          "VALUES (:proposal_id,:project_id,:expected_version,:kind,:changes,:status)", binds):
            pass

    def proposal_status(self, proposal_id, status):
        with self.execute("UPDATE change_proposals SET status=:status WHERE proposal_id=:id",
                          {"id": proposal_id, "status": status}):
            pass

    def update_project(self, project_id, expected_version, changes):
        if set(changes) - FIELDS:
            raise Refused("Unknown project field")
        assignments = [f"{key} = :{key}" for key in sorted(changes)] + ["version = version + 1"]
        with self.execute("UPDATE projects SET " + ", ".join(assignments)
                          + " WHERE project_id = :id AND version = :expected_version",
                          {**changes, "id": project_id, "expected_version": expected_version}) as cursor:
            return cursor.rowcount == 1

    def move_decisions(self, source, target):
        with self.execute("UPDATE decisions SET project_id=:target WHERE project_id=:source",
                          {"source": source, "target": target}):
            pass

    def audit(self, project_id, action, details):
        with self.execute("INSERT INTO audit_log (audit_id,project_id,action,details) VALUES (:id,:project_id,:action,:details)",
                          {"id": str(uuid4()), "project_id": project_id, "action": action, "details": json.dumps(details)}):
            pass


class OracleBackend:
    def __init__(self, connection):
        self.connection = connection

    @contextmanager
    def transaction(self):
        try:
            yield OracleSession(self.connection)
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise


def sql_statements(text: str) -> list[str]:
    """Split our plain DDL scripts; send no SQL*Plus terminators to the driver."""
    text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
    return [statement.strip() for statement in text.split(";") if statement.strip()]


def connect():
    import oracledb  # Thin mode is the default; no Oracle client libraries are needed.
    return oracledb.connect(user=os.environ.get("ORACLE_USER", "lifeos_app"),
                            password=os.environ["ORACLE_PASSWORD"],
                            dsn=os.environ.get("ORACLE_DSN", "127.0.0.1:1521/FREEPDB1"))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    create = commands.add_parser("create-project")
    create.add_argument("title")
    for field in ("goal_audience", "next_decision", "still_unknown"):
        create.add_argument("--" + field.replace("_", "-"))
    for name in ("get-brief", "verify-handover"):
        commands.add_parser(name).add_argument("project_id")
    decision = commands.add_parser("add-decision")
    decision.add_argument("project_id")
    decision.add_argument("text")
    propose = commands.add_parser("propose-change")
    propose.add_argument("project_id", help="Target project for changes or a merge")
    group = propose.add_mutually_exclusive_group(required=True)
    group.add_argument("--changes", type=json.loads, help="JSON object of allowlisted changes")
    group.add_argument("--merge-with", help="Source project to merge into the target")
    approve = commands.add_parser("approve-proposal")
    approve.add_argument("proposal_id")
    approve.add_argument("--yes", action="store_true", help="Explicit TTY bypass for tests; removes human approval friction")
    commands.add_parser("apply-proposal").add_argument("proposal_id")
    commands.add_parser("reject-proposal").add_argument("proposal_id")
    merge = commands.add_parser("merge-projects")
    merge.add_argument("source")
    merge.add_argument("target")
    merge.add_argument("--proposal-id")
    args = parser.parse_args(argv)
    try:
        with connect() as connection:
            store = LifeOSStore(OracleBackend(connection))
            if args.command == "init":
                script = Path(__file__).resolve().parents[1] / "sql" / "02_schema.sql"
                with connection.cursor() as cursor:
                    for statement in sql_statements(script.read_text()):
                        cursor.execute(statement)
                print("Schema created. DDL commits implicitly; run once on a new application schema.")
            elif args.command == "create-project":
                values = {key: getattr(args, key) for key in ("goal_audience", "next_decision", "still_unknown")
                          if getattr(args, key) is not None}
                print(store.create_project(args.title, **values))
            elif args.command == "get-brief":
                print(store.get_brief(args.project_id))
            elif args.command == "add-decision":
                store.add_decision(args.project_id, args.text)
                print("Decision recorded and audited")
            elif args.command == "propose-change":
                print(store.propose_merge(args.merge_with, args.project_id) if args.merge_with
                      else store.propose_change(args.project_id, args.changes))
            elif args.command == "approve-proposal":
                store.approve_proposal(args.proposal_id, yes=args.yes)
                print("Approved; project unchanged")
            elif args.command == "reject-proposal":
                store.reject_proposal(args.proposal_id)
                print("Rejected; project unchanged")
            elif args.command == "apply-proposal":
                result = store.apply_proposal(args.proposal_id)
                print(result)
                return 2 if result == "conflict" else 0
            elif args.command == "merge-projects":
                result = store.merge_projects(args.source, args.target, args.proposal_id)
                print(result)
                return 2 if result == "conflict" else 0
            else:
                result = store.verify_handover(args.project_id)
                print(json.dumps(result, indent=2))
                return 0 if result["ready"] else 2
    except (Refused, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
