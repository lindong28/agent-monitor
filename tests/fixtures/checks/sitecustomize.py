"""Only on PYTHONPATH inside scripts/run_checks.py test processes."""
import atexit
import json
import os
from pathlib import Path
import sys
from urllib.parse import unquote, urlsplit


def install():
    roots = tuple(Path(p) for p in json.loads(os.environ["AGENT_MONITOR_TEST_PROTECTED"]))

    def guard(event, args):
        if event not in ("open", "os.listdir", "os.scandir", "sqlite3.connect"):
            return
        if not args or not isinstance(args[0], (str, bytes, os.PathLike)):
            return
        name = os.fsdecode(args[0])
        if name.startswith("file:"):
            name = unquote(urlsplit(name).path)
        # Protect both a link inside a provider directory and an alias into it.
        path = Path(name)
        if any(target.is_relative_to(root) for target in (path.absolute(), path.resolve()) for root in roots):
            raise RuntimeError("SOURCE_GUARD: real provider root rejected")

    sys.addaudithook(guard)
    report = os.environ.pop("AGENT_MONITOR_TEST_PROBE", None)
    if report:
        for root in roots:
            try:
                # Exercise the hook without performing any I/O at the real location.
                sys.audit("open", str(root / "session-links/control"), "r", 0)
            except RuntimeError as error:
                if not str(error).startswith("SOURCE_GUARD:"):
                    raise
            else:
                raise RuntimeError("Provider root guard was bypassed")

        @atexit.register
        def record():
            modules = ("agent_monitor", "agent_monitor.cli", "tests")
            Path(report).write_text(json.dumps({
                "python": sys.executable,
                "prefix": sys.prefix,
                "home": str(Path.home()),
                "codex": os.environ.get("CODEX_HOME"),
                "claude": os.environ.get("CLAUDE_CONFIG_DIR"),
                "modules": {name: sys.modules[name].__file__ for name in modules if name in sys.modules},
            }))


if "AGENT_MONITOR_TEST_PROTECTED" in os.environ:
    try:
        install()
    except Exception as exc:
        # The site module otherwise logs an error and continues without the guard.
        raise SystemExit("Cannot install the test provider guard") from exc
