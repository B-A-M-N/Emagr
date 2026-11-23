"""Command line entry points: emagr serve | dev | doctor | test | migrate."""
from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .api.app import Handler, build_service
from .config import Config
from .jobs.worker import BackgroundWorker
from .storage.importer import import_legacy

ROOT = Path(__file__).resolve().parent.parent


def _cfg(args) -> Config:
    return Config.from_env(Path(args.data_dir).resolve() if args.data_dir else None)


def _serve(args, *, dev: bool) -> int:
    from http.server import ThreadingHTTPServer
    cfg = _cfg(args)
    deps = build_service(cfg)
    recovery = deps["service"].startup()
    for job in recovery:
        print(f"[emagr] recovered job {job['id'][:8]} -> {job['status']}", flush=True)
    worker = BackgroundWorker(deps["service"], cfg)
    worker.start()
    host = args.host or cfg.host
    port = args.port or cfg.port
    server = ThreadingHTTPServer((host, port), Handler)
    server.deps = deps
    mode = "dev" if dev else "serve"
    print(f"[emagr {mode}] http://{host}:{port}  provider={cfg.provider}  data={cfg.data_dir}", flush=True)
    watcher = None
    if dev:
        watcher = _start_frontend_watcher(deps, cfg)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if watcher:
            watcher.set()
        worker.stop()
        server.server_close()
    return 0


def _start_frontend_watcher(deps, cfg):
    stop = threading.Event()

    def watch():
        tracked = {}
        while not stop.wait(1.0):
            current = {}
            for path in [cfg.web_path, *sorted(Path(cfg.web_path).parent.rglob("*.js")),
                         *sorted(Path(cfg.web_path).parent.rglob("*.css"))]:
                try:
                    current[str(path)] = path.stat().st_mtime_ns
                except OSError:
                    pass
            if tracked and current != tracked:
                deps["service"]._emit("frontend.changed", payload={"mode": "dev"})
            tracked = current

    threading.Thread(target=watch, daemon=True, name="emagr-dev-watcher").start()
    return stop


def _doctor(args) -> int:
    cfg = _cfg(args)
    checks = []

    def check(name: str, ok: bool, detail: str = "", *, required: bool = True) -> None:
        checks.append({"name": name, "ok": bool(ok), "required": required, "detail": detail})

    check("python", sys.version_info >= (3, 11), sys.version.split()[0])
    try:
        import PIL
        check("pillow", True, PIL.__version__)
    except ImportError:
        check("pillow", False, "not installed")
    deps = build_service(cfg)
    tables = {r[0] for r in deps["db"].connect().execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    required = {"artifacts", "revisions", "annotations", "jobs", "job_events", "agent_sessions", "blobs"}
    check("database_schema", required <= tables, f"{len(required & tables)}/{len(required)} tables")
    if "job_checkpoints" in tables:
        check("checkpoint_schema", True)
    else:
        check("checkpoint_schema", False, "job_checkpoints table missing")
    check("data_dir_writable", cfg.data_dir.is_dir() and
          bool(__import__("os").access(cfg.data_dir, __import__("os").W_OK)))
    check("web_endpoint_asset", cfg.web_path.is_file(), str(cfg.web_path.name))
    check("provider_selected", bool(cfg.provider), cfg.provider)
    configured = bool(deps["service"].providers()[0]["configured"])
    check("provider_credentials_present", configured,
          "present" if configured else "not configured (live inference unavailable)",
          required=False)
    # Presence of a credential is not evidence that Cloudflare accepts it.
    check("provider_access_verified", False,
          "not probed by doctor; run a live generation to verify", required=False)
    sock = socket.socket()
    try:
        sock.bind((cfg.host, cfg.port))
        check("port_available", True, f"{cfg.host}:{cfg.port}")
    except OSError as exc:
        check("port_available", False, str(exc))
    finally:
        sock.close()
    check("legacy_json_present", (cfg.data_dir / "submissions.json").exists(),
          required=False)
    report = {"service": "emagr", "version": __version__, "checks": checks,
              "ok": all(c["ok"] for c in checks if c["required"])}
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


def _test(args) -> int:
    cmd = [sys.executable, "-m", "unittest", "discover", "-s", str(ROOT / "tests"),
           "-t", str(ROOT), "-v"]
    result = subprocess.run(cmd, cwd=str(ROOT))
    result2 = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", str(ROOT),
                              "-p", "test_*.py", "-v"], cwd=str(ROOT))
    return result.returncode or result2.returncode


def _migrate(args) -> int:
    cfg = _cfg(args)
    deps = build_service(cfg)
    report = import_legacy(cfg.data_dir, deps["repo"], cfg)
    print(json.dumps(report, indent=2))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="emagr", description="Emagr visual workspace service")
    parser.add_argument("--version", action="version", version=f"emagr {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "dev", "doctor", "migrate"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--host", default=None)
        cmd.add_argument("--port", type=int, default=None)
        cmd.add_argument("--data-dir", default=None)
    commands.add_parser("test")
    args = parser.parse_args(argv)
    if args.command == "serve":
        return _serve(args, dev=False)
    if args.command == "dev":
        return _serve(args, dev=True)
    if args.command == "doctor":
        return _doctor(args)
    if args.command == "migrate":
        return _migrate(args)
    return _test(args)


if __name__ == "__main__":
    raise SystemExit(main())
