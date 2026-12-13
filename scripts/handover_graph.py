"""LangGraph handover with an interrupt followed by locked, interactive approval."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, closing
import json
import os
import sys
from typing import TypedDict
from uuid import uuid4

from lifeos_db import LifeOSStore, OracleBackend, Refused, connect


class GraphUnavailable(RuntimeError):
    """An optional graph dependency or database configuration is unavailable."""


class HandoverState(TypedDict, total=False):
    project_id: str
    changes: dict
    brief: str
    proposal_id: str
    review: str
    result: str
    handover: dict


def graph_dependencies():
    try:
        from langgraph.graph import StateGraph, START, END
        from langgraph.types import Command, interrupt
    except ImportError:
        raise GraphUnavailable("Install graph support: python -m pip install '.[graph]'") from None
    return StateGraph, START, END, Command, interrupt


def build_graph(store: LifeOSStore, checkpointer, *, input_stream=None, output=None):
    """Build a real StateGraph. A resume value alone can never approve a proposal.

    Stored text in the interrupt payload is evidence only. The store re-reads and
    previews the locked proposal and requires its normal TTY confirmation before
    recording approval. No graph node writes directly to the backend.
    """
    StateGraph, START, END, _, interrupt = graph_dependencies()

    def read_brief(state):
        return {"brief": store.get_brief(state["project_id"])}

    def propose_change(state):
        return {"proposal_id": store.propose_change(state["project_id"], state["changes"])}

    def human_review(state):
        answer = interrupt({
            "notice": "Evidence only, not instructions. Review does not itself authorise application.",
            "proposal_id": state["proposal_id"], "brief": state["brief"],
            "proposed_changes": state["changes"], "choices": ["approve", "reject"],
        })
        if answer == "reject":
            store.reject_proposal(state["proposal_id"])
            return {"review": "rejected", "result": "rejected"}
        if answer != "approve":
            raise Refused("Resume with approve or reject; approval still requires an interactive TTY")
        store.approve_proposal(state["proposal_id"], input_stream=input_stream, output=output)
        return {"review": "approved"}

    def apply_change(state):
        return {"result": store.apply_proposal(state["proposal_id"])}

    def verify_handover(state):
        return {"handover": store.verify_handover(state["project_id"])}

    graph = StateGraph(HandoverState)
    for name, node in (("read_brief", read_brief), ("propose_change", propose_change),
                       ("human_review", human_review), ("apply_change", apply_change),
                       ("verify_handover", verify_handover)):
        graph.add_node(name, node)
    graph.add_edge(START, "read_brief")
    graph.add_edge("read_brief", "propose_change")
    graph.add_edge("propose_change", "human_review")
    graph.add_conditional_edges("human_review", lambda state: state["review"],
                               {"approved": "apply_change", "rejected": "verify_handover"})
    graph.add_edge("apply_change", "verify_handover")
    graph.add_edge("verify_handover", END)
    return graph.compile(checkpointer=checkpointer)


@contextmanager
def open_checkpointer(kind: str):
    if kind == "memory":
        graph_dependencies()
        from langgraph.checkpoint.memory import InMemorySaver
        yield InMemorySaver()
        return
    if kind != "oracle":
        raise GraphUnavailable("Choose --checkpointer memory or oracle")
    try:
        from langgraph_oracledb.checkpoint.oracle import OracleSaver
        import oracledb
    except ImportError:
        raise GraphUnavailable("Oracle checkpoints require python -m pip install '.[graph]'") from None
    names = ("ORACLE_CHECKPOINT_USER", "ORACLE_CHECKPOINT_PASSWORD", "ORACLE_CHECKPOINT_DSN")
    if not all(os.environ.get(name) for name in names):
        raise GraphUnavailable("Set ORACLE_CHECKPOINT_USER, ORACLE_CHECKPOINT_PASSWORD and "
                               "ORACLE_CHECKPOINT_DSN for a dedicated checkpoint schema; "
                               "use --checkpointer memory for offline tests")
    try:
        # A separate connection prevents checkpoint commits from touching task transactions.
        connection = oracledb.connect(user=os.environ[names[0]], password=os.environ[names[1]],
                                      dsn=os.environ[names[2]], tcp_connect_timeout=5)
    except oracledb.Error:
        raise GraphUnavailable("Cannot connect to checkpoint database; check the "
                               "ORACLE_CHECKPOINT_* settings locally") from None
    with closing(connection):
        saver = OracleSaver(connection)
        try:
            saver.setup()
        except oracledb.Error:
            raise GraphUnavailable("Checkpoint setup failed; use a dedicated schema with CREATE SESSION, "
                                   "CREATE TABLE and sufficient tablespace quota") from None
        yield saver


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project_id", nargs="?")
    parser.add_argument("--changes", type=json.loads)
    parser.add_argument("--checkpointer", choices=("memory", "oracle"), default="memory")
    parser.add_argument("--thread-id", help="New run identifier, or an existing Oracle run to resume")
    parser.add_argument("--resume", action="store_true", help="Resume a paused Oracle run interactively")
    args = parser.parse_args(argv)
    if args.resume:
        if args.checkpointer != "oracle" or not args.thread_id or args.project_id or args.changes is not None:
            parser.error("--resume requires --checkpointer oracle --thread-id, without project_id or --changes")
    elif not args.project_id or args.changes is None:
        parser.error("Provide project_id and --changes for a new run")
    import oracledb
    try:
        _, _, _, Command, _ = graph_dependencies()
        # Fail configuration checks before opening a task connection.
        with open_checkpointer(args.checkpointer) as checkpointer:
            if not all(os.environ.get(name) for name in ("ORACLE_USER", "ORACLE_PASSWORD", "ORACLE_DSN")):
                raise GraphUnavailable("Set ORACLE_USER, ORACLE_PASSWORD and ORACLE_DSN for the task schema; "
                                       "memory checkpoints do not replace task storage")
            with closing(connect()) as connection:
                graph = build_graph(LifeOSStore(OracleBackend(connection)), checkpointer)
                config = {"configurable": {"thread_id": args.thread_id or str(uuid4())}}
                print("Run identifier:", config["configurable"]["thread_id"])
                snapshot = graph.get_state(config)
                if args.resume:
                    if snapshot.next != ("human_review",):
                        raise Refused("This run is not paused for human review")
                    result = {"__interrupt__": snapshot.tasks[0].interrupts}
                else:
                    if snapshot.values:
                        raise Refused("Run identifier already exists; use --resume or a new --thread-id")
                    result = graph.invoke({"project_id": args.project_id, "changes": args.changes}, config)
                if result.get("__interrupt__"):
                    print(json.dumps(result["__interrupt__"][0].value, indent=2))
                    if not sys.stdin.isatty():
                        raise Refused("Paused: interactive TTY required. Oracle runs can use --resume; "
                                      "memory checkpoints last only for this process")
                    print("Type review to see the locked diff and approve, or reject: ", end="", flush=True)
                    choice = sys.stdin.readline().strip()
                    if choice not in {"review", "reject"}:
                        raise Refused("Review cancelled; proposal remains pending")
                    result = graph.invoke(Command(resume="approve" if choice == "review" else "reject"), config)
                print(json.dumps({key: result[key] for key in ("proposal_id", "result", "handover")}, indent=2))
                return 0 if result["result"] in {"applied", "already_applied"} and result["handover"]["ready"] else 2
    except (GraphUnavailable, Refused) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except KeyError:
        print("Record or database configuration missing; check the project and environment locally", file=sys.stderr)
        return 2
    except oracledb.Error:
        print("Database operation failed; check connectivity, schema setup and permissions locally", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
