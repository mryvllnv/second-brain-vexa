"""
Install/manage this repo's long-running processes as macOS launchd user services -- replaces
"two manual terminal windows you have to remember to restart after every code change", which was
the actual root cause of several "why isn't this working" debugging sessions earlier in this
project (stale code silently still running). launchd also means these processes survive a
terminal close/reboot and restart automatically if one of them crashes.

Usage:
    vexa-services install [service]   # copy plist(s) into ~/Library/LaunchAgents, start
    vexa-services start   [service]
    vexa-services stop    [service]
    vexa-services restart [service]   # use this after every code change (Python doesn't
                                       # hot-reload -- this was the missing step behind several
                                       # earlier "I fixed it but it's still broken" reports)
    vexa-services status  [service]
    vexa-services logs    [service]   # tails stdout+stderr; Ctrl+C to stop tailing

service is one of: meeting-workflow, slack-app, planner-ui, webhook-server, graph-webhook -- omit
to target all.

The plists hardcode this repo's absolute path and .venv location (see deploy/launchd/*.plist). If
your checkout lives somewhere else, edit the ProgramArguments/WorkingDirectory/*Path entries in
those files before installing, or just keep running things manually -- launchd is optional, not
required.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from ..core.settings import REPO_ROOT

SERVICES = ("meeting-workflow", "slack-app", "planner-ui", "webhook-server", "graph-webhook")


class LaunchdService:
    """One repo process managed as a macOS launchd user agent (com.vexa-poc.<name>)."""

    def __init__(self, name: str, *, plist_dir: Path, installed_dir: Path, log_dir: Path):
        self.name = name
        self.label = f"com.vexa-poc.{name}"
        self.src_plist = plist_dir / f"{self.label}.plist"
        self.dst_plist = installed_dir / f"{self.label}.plist"
        self.log_path = log_dir / f"{name}.log"
        self.error_log_path = log_dir / f"{name}.error.log"

    def _launchctl(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=check)

    def install(self) -> str:
        self.dst_plist.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.src_plist, self.dst_plist)
        self._launchctl("unload", str(self.dst_plist), check=False)
        self._launchctl("load", "-w", str(self.dst_plist))
        return f"installed + started {self.label} (logs: {self.log_path}, {self.error_log_path})"

    def start(self) -> str:
        self._launchctl("load", "-w", str(self.dst_plist))
        return f"started {self.label}"

    def stop(self) -> str:
        self._launchctl("unload", "-w", str(self.dst_plist), check=False)
        return f"stopped {self.label}"

    def restart(self) -> str:
        self._launchctl("unload", str(self.dst_plist), check=False)
        self._launchctl("load", "-w", str(self.dst_plist))
        return f"restarted {self.label}"

    def status(self) -> str:
        result = self._launchctl("list", check=False)
        for line in result.stdout.splitlines():
            if self.label in line:
                return line
        return f"{self.label}: not running"

    def tail_logs(self) -> None:
        print(f"--- tailing {self.log_path} + {self.error_log_path} (Ctrl+C to stop) ---")
        try:
            subprocess.run(["tail", "-n", "50", "-f", str(self.log_path), str(self.error_log_path)])
        except KeyboardInterrupt:
            pass


class ServiceManager:
    """Owns the fixed set of LaunchdServices this repo defines, and dispatches CLI commands to
    one or all of them."""

    def __init__(self, repo_root: Path = REPO_ROOT):
        self.repo_root = repo_root
        plist_dir = repo_root / "deploy" / "launchd"
        installed_dir = Path.home() / "Library" / "LaunchAgents"
        log_dir = repo_root / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        self.services = {name: LaunchdService(name, plist_dir=plist_dir, installed_dir=installed_dir, log_dir=log_dir) for name in SERVICES}

    def resolve(self, name: str | None) -> list[LaunchdService]:
        if not name:
            return list(self.services.values())
        if name not in self.services:
            raise ValueError(f"unknown service: {name} (expected one of {', '.join(SERVICES)})")
        return [self.services[name]]

    def run(self, command: str, name: str | None) -> None:
        targets = self.resolve(name)
        for service in targets:
            if command == "install":
                print(service.install())
            elif command == "start":
                print(service.start())
            elif command == "stop":
                print(service.stop())
            elif command == "restart":
                print(service.restart())
            elif command == "status":
                print(service.status())
            elif command == "logs":
                service.tail_logs()
            else:
                raise ValueError(f"unknown command: {command}")


def _usage() -> None:
    print(f"Usage: vexa-services {{install|start|stop|restart|status|logs}} [service]", file=sys.stderr)
    print(f"  service: one of {', '.join(SERVICES)} -- omit to target all", file=sys.stderr)
    sys.exit(1)


def main() -> None:
    if len(sys.argv) < 2:
        _usage()
    command = sys.argv[1]
    name = sys.argv[2] if len(sys.argv) > 2 else None

    manager = ServiceManager()
    try:
        manager.run(command, name)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        _usage()


if __name__ == "__main__":
    main()
