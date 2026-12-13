"""Read-only prerequisites for Oracle AI Database 26ai Free."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

GIB = 1024 ** 3
MIN_DISK_GIB = 15


def parse_runtime_info(text: str, engine: str) -> dict:
    info = json.loads(text)
    if engine == "docker":
        return {"memory_bytes": int(info["MemTotal"]), "architecture": info.get("Architecture", "unknown")}
    host = info["host"]
    return {"memory_bytes": int(host["memTotal"]), "architecture": host.get("arch", "unknown")}


def host_memory() -> int:
    if sys.platform == "darwin":
        return int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip())
    return int(os.sysconf("SC_PAGE_SIZE")) * int(os.sysconf("SC_PHYS_PAGES"))


def detect_runtime() -> tuple[str | None, dict | None, str]:
    installed = []
    for engine in ("docker", "podman"):
        if not shutil.which(engine):
            continue
        installed.append(engine)
        command = [engine, "info", "--format", "{{json .}}" if engine == "docker" else "json"]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=15)
            if result.returncode == 0:
                return engine, parse_runtime_info(result.stdout, engine), "Runtime daemon or VM is running"
        except (subprocess.TimeoutExpired, OSError, ValueError, KeyError, TypeError):
            continue
    return None, None, ("Start the Docker daemon or Podman machine" if installed
                        else "Install Docker or Podman first")


def check_port() -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 1521))
        return True
    except OSError:
        return False


def report() -> dict:
    engine, runtime, runtime_message = detect_runtime()
    checks = []

    def add(name, ok, detail):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    add("runtime", engine is not None, runtime_message + (f" ({engine})" if engine else ""))
    try:
        memory = host_memory()
        add("host_ram", memory >= 4 * GIB, f"{memory / GIB:.1f} GiB; at least 4 GiB required")
    except (OSError, ValueError):
        add("host_ram", False, "Unable to determine host RAM")
    vm_memory = runtime["memory_bytes"] if runtime else 0
    add("runtime_ram", vm_memory >= 4 * GIB, f"{vm_memory / GIB:.1f} GiB available to runtime; at least 4 GiB required")
    free = shutil.disk_usage(Path(__file__).resolve().parents[1]).free
    add("disk", free >= MIN_DISK_GIB * GIB, f"{free / GIB:.1f} GiB free; at least {MIN_DISK_GIB} GiB required on the project filesystem; also check runtime volume storage")
    add("port", check_port(), "127.0.0.1:1521 must be available before first bootstrap")
    add("python", sys.version_info >= (3, 10), f"Python {sys.version.split()[0]}; 3.10+ required")
    add("oracledb", importlib.util.find_spec("oracledb") is not None, "Install the oracledb Python dependency")
    return {"ok": all(check["ok"] for check in checks), "engine": engine, "checks": checks}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = report()
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for check in result["checks"]:
            print(f"{'PASS' if check['ok'] else 'FAIL'} {check['name']}: {check['detail']}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
