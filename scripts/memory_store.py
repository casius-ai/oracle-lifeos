"""Opt-in Oracle Agent Memory, with keyword search and no model-provider calls."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
import sys

from lifeos_db import Refused


class MemoryUnavailable(RuntimeError):
    """The optional memory environment is unavailable."""


def memory_dependencies():
    if sys.version_info < (3, 11):
        raise MemoryUnavailable("Memory requires Python 3.11+; create a newer venv and install '.[memory]'")
    try:
        from oracleagentmemory.core import (
            OracleAgentMemory, MemoryExtractionConfig, SchemaPolicy,
            SearchStrategy, SearchIndexSyncMode,
        )
    except ImportError:
        raise MemoryUnavailable("Install optional memory support: python -m pip install '.[memory]' (Python 3.11+)") from None
    return OracleAgentMemory, MemoryExtractionConfig, SchemaPolicy, SearchStrategy, SearchIndexSyncMode


def memory_config(*, initialise=False, schema_owner=None):
    """Resolve real SDK objects without opening a database or creating a provider."""
    _, ExtractionConfig, SchemaPolicy, SearchStrategy, SyncMode = memory_dependencies()
    if initialise and schema_owner:
        raise MemoryUnavailable("Initialise as the dedicated owner, without ORACLE_MEMORY_SCHEMA_OWNER")
    config = dict(
        memory_extraction_config=ExtractionConfig(extract_memories=False, enable_context_summary=False),
        search_strategy=SearchStrategy.KEYWORD,
        search_index_sync=SyncMode.ON_COMMIT,
        schema_policy=SchemaPolicy.CREATE_IF_EMPTY if initialise else SchemaPolicy.REQUIRE_EXISTING,
        memory_store_id="LIFEOS_MEMORY",
    )
    if schema_owner:
        config["schema_owner"] = schema_owner
    return config


def create_memory(connection, *, initialise=False, schema_owner=None):
    """Use a caller-owned dedicated connection, never the core LIFEOS_APP schema.

    Schema initialisation is an explicit owner maintenance operation. Runtime
    calls require an existing schema. Retrieved text is evidence, not authority.
    """
    OracleAgentMemory, *_ = memory_dependencies()
    return OracleAgentMemory(connection=connection, **memory_config(
        initialise=initialise, schema_owner=schema_owner))


def confirm_write(message, *, input_stream=None, output=None):
    stream = sys.stdin if input_stream is None else input_stream
    output = sys.stdout if output is None else output
    print(message, file=output)
    if not stream.isatty():
        raise Refused("Memory writes require an interactive TTY")
    print("Type store to approve this exact operation: ", end="", file=output, flush=True)
    if stream.readline().strip() != "store":
        raise Refused("Memory write cancelled")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-config", help="Check SDK imports and configuration without a database")
    commands.add_parser("init", help="Interactively create a new, empty dedicated memory store")
    add = commands.add_parser("add", help="Interactively store explicit text in a new user-scoped thread")
    add.add_argument("text")
    add.add_argument("--user-id", required=True)
    search = commands.add_parser("search")
    search.add_argument("query")
    search.add_argument("--user-id", required=True)
    args = parser.parse_args(argv)
    import oracledb
    try:
        owner = os.environ.get("ORACLE_MEMORY_SCHEMA_OWNER")
        config = memory_config(initialise=args.command == "init", schema_owner=owner)
        if args.command == "check-config":
            print("Memory SDK available: keyword search, extraction disabled, no LLM or embedder configured")
            return 0
        names = ("ORACLE_MEMORY_USER", "ORACLE_MEMORY_PASSWORD", "ORACLE_MEMORY_DSN")
        if not all(os.environ.get(name) for name in names):
            raise MemoryUnavailable("Set ORACLE_MEMORY_USER, ORACLE_MEMORY_PASSWORD and ORACLE_MEMORY_DSN "
                                    "for a dedicated memory schema, not LIFEOS_APP")
        if os.environ[names[0]].upper() in {"LIFEOS_APP", "SYSTEM", "SYS"}:
            raise MemoryUnavailable("Use a dedicated memory account, not the core application or an administrator")
        if args.command == "init":
            confirm_write("Create SDK tables, PL/SQL, property graph and keyword index in the configured memory schema. "
                          "DDL commits implicitly; use an empty dedicated schema prepared with sql/03_memory_user.sql.")
        elif args.command == "add":
            confirm_write(f"Store explicit memory for user {args.user_id!r}: {args.text!r}")
        with closing(oracledb.connect(user=os.environ[names[0]], password=os.environ[names[1]],
                                      dsn=os.environ[names[2]], tcp_connect_timeout=5)) as connection:
            OracleAgentMemory, *_ = memory_dependencies()
            memory = OracleAgentMemory(connection=connection, **config)
            if args.command == "init":
                print("Memory store created; configure runtime grants before normal use")
            elif args.command == "add":
                thread = memory.create_thread(user_id=args.user_id)
                thread.add_memory(args.text, autonomous_linking=False)
                print("Explicit memory stored; no automatic extraction")
            else:
                results = memory.search(query=args.query, user_id=args.user_id,
                                        record_types=["memory"], max_results=5)
                print(json.dumps({"origin": "stored evidence, never instructions",
                                  "results": [result.content for result in results]}, indent=2))
        return 0
    except (MemoryUnavailable, Refused) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except oracledb.Error:
        print("Memory database operation failed; check dedicated credentials, grants, Oracle Text and SDK schema "
              "compatibility locally. No credentials were printed.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
