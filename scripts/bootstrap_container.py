"""Preview or explicitly create a loopback-only Oracle AI Database 26ai Free container."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import time

from preflight import detect_runtime

ROOT = Path(__file__).resolve().parents[1]
# After the first approved pull, pin ORACLE_IMAGE to the verified image digest.
DEFAULT_IMAGE = "gvenzl/oracle-free:23.26.4"
CONTAINER = "oracle-lifeos"
VOLUME = "oracle-lifeos-data"
LABEL = "org.oracle-lifeos.starter"


def image_password_variable(image: str) -> str:
    """Select the administrator-password contract, including digest-pinned images."""
    repository = image.partition("@")[0].partition(":")[0]
    if repository in {"gvenzl/oracle-free", "docker.io/gvenzl/oracle-free",
                      "index.docker.io/gvenzl/oracle-free"}:
        return "ORACLE_PASSWORD"
    if repository == "container-registry.oracle.com/database/free":
        return "ORACLE_PWD"
    raise ValueError("Use gvenzl/oracle-free or container-registry.oracle.com/database/free")


def credentials(path: Path) -> dict:
    if path.exists():
        if path.is_symlink() or not path.is_file():
            raise ValueError("Refusing a linked or non-regular credential file")
        if stat.S_IMODE(path.stat().st_mode) != 0o600:
            raise ValueError("Existing .env must have permissions 0600")
        values = dict(line.split("=", 1) for line in path.read_text().splitlines()
                      if line and not line.startswith("#"))
        if not values.get("ORACLE_ADMIN_PASSWORD") or not values.get("ORACLE_PASSWORD"):
            raise ValueError("Existing .env is missing required credentials")
        if (values.get("ORACLE_USER") != "lifeos_app"
                or values.get("ORACLE_DSN") != "127.0.0.1:1521/FREEPDB1"):
            raise ValueError("Existing .env must use the local starter application user and DSN")
        return values
    values = {"ORACLE_ADMIN_PASSWORD": "Aa1_" + secrets.token_urlsafe(36),
              "ORACLE_PASSWORD": "Aa1_" + secrets.token_urlsafe(36),
              "ORACLE_USER": "lifeos_app", "ORACLE_DSN": "127.0.0.1:1521/FREEPDB1"}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write("".join(f"{key}={value}\n" for key, value in values.items()))
    return values


def wait_ready(values: dict, timeout: float = 900, *, connect_fn=None, sleep=time.sleep,
               clock=time.monotonic):
    import oracledb
    connect_fn = oracledb.connect if connect_fn is None else connect_fn
    deadline = clock() + timeout
    # ORA-12514 is normal while FREEPDB1 registers with the listener.
    retryable = {"ORA-12514", "ORA-12541", "ORA-01033", "ORA-01034", "ORA-12528",
                 "DPY-6000", "DPY-6001", "DPY-6005", "DPY-4011"}
    while True:
        try:
            return connect_fn(user="system", password=values["ORACLE_ADMIN_PASSWORD"],
                              dsn=values["ORACLE_DSN"], tcp_connect_timeout=5)
        except oracledb.Error as exc:
            message = str(exc)
            if not any(code in message for code in retryable):
                raise RuntimeError("Database connection failed; check credentials and image compatibility") from None
            if clock() >= deadline:
                raise RuntimeError("Database readiness timed out; inspect container health locally") from None
            sleep(min(5, max(0, deadline - clock())))


def run_command(command, *, environment=None):
    # Never forward engine output: it may contain credentials or container environment values.
    result = subprocess.run(command, env=environment, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError("Container operation failed; check runtime status and registry access locally")
    return result.stdout


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--yes", action="store_true", help="Explicit approval after reviewing the preview")
    parser.add_argument("--timeout", type=float, default=900)
    args = parser.parse_args(argv)
    image = os.environ.get("ORACLE_IMAGE", DEFAULT_IMAGE)
    try:
        password_variable = image_password_variable(image)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"Preview: image {image}; container {CONTAINER}; volume {VOLUME}")
    print(f"Administrator password variable: {password_variable}; PDB: FREEPDB1")
    print("Binding: 127.0.0.1:1521:1521; credentials: .env (0600); no vault is created")
    if args.dry_run:
        print("Dry run: no files, volumes, containers or images changed")
        return 0
    if not args.yes:
        if not sys.stdin.isatty() or input("Type create to approve these changes: ") != "create":
            print("No changes approved", file=sys.stderr)
            return 2
    try:
        import oracledb  # Fail before writing credentials or pulling if dependency is absent.
        engine, _, message = detect_runtime()
        if engine is None:
            raise RuntimeError(message)
        values = credentials(ROOT / ".env")
        existing = subprocess.run([engine, "container", "inspect", CONTAINER],
                                  capture_output=True, text=True)
        if existing.returncode == 0:
            info = json.loads(existing.stdout)[0]
            labels = info.get("Config", {}).get("Labels") or {}
            ports = info.get("HostConfig", {}).get("PortBindings", {}).get("1521/tcp", [])
            mounts = info.get("Mounts", [])
            if (labels.get(LABEL) != "true" or len(ports) != 1
                    or ports[0].get("HostIp") != "127.0.0.1" or ports[0].get("HostPort") != "1521"
                    or not any(m.get("Name") == VOLUME and m.get("Destination") == "/opt/oracle/oradata" for m in mounts)):
                raise RuntimeError("Existing container does not match this starter; refusing to adopt it")
            run_command([engine, "start", CONTAINER])
        else:
            run_command([engine, "pull", image])
            run_command([engine, "volume", "create", VOLUME])
            # The secret value is inherited through the environment, never placed in argv.
            environment = dict(os.environ)
            environment[password_variable] = values["ORACLE_ADMIN_PASSWORD"]
            run_command([engine, "run", "-d", "--name", CONTAINER, "--label", LABEL + "=true",
                         "-p", "127.0.0.1:1521:1521", "-v", VOLUME + ":/opt/oracle/oradata",
                         "-e", password_variable, image], environment=environment)
        with wait_ready(values, args.timeout) as connection:
            from lifeos_db import sql_statements
            with connection.cursor() as cursor:
                cursor.execute("SELECT COUNT(*) FROM dba_users WHERE username = 'LIFEOS_APP'")
                if cursor.fetchone()[0] == 0:
                    password = values["ORACLE_PASSWORD"].replace('"', '""')
                    text = (ROOT / "sql" / "01_user.sql").read_text().replace("__LIFEOS_APP_PASSWORD__", password)
                    for statement in sql_statements(text):
                        cursor.execute(statement)
        print("Database ready; application user provisioned. Source .env locally, then run lifeos_db.py init.")
        return 0
    except (RuntimeError, ValueError, OSError, ImportError, oracledb.Error if 'oracledb' in locals() else ImportError):
        # Do not render exception text or chained exceptions that could contain a password.
        print("Bootstrap failed. Check runtime, image access, readiness and local credential file; secrets were not printed.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
