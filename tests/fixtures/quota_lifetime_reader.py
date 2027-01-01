"""Real isolated child/helper; synthetic reading, no provider or credential IO."""
import json
import os
import select
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from agent_monitor.quota import quota_refresh as qr

root = Path(os.environ["LIFETIME_TEST_ROOT"])
deadline = float(sys.argv[3])
if os.environ["LIFETIME_TEST_MODE"] == "delayed_start":
    def record_wait(readers, writers, errors, timeout):
        remaining_at_select = deadline - time.monotonic()
        (root / "reader-wait.json").write_text(json.dumps([remaining_at_select, timeout, remaining_at_entry]))
        return select.select(readers, writers, errors, timeout)

    qr.select = SimpleNamespace(select=record_wait)
    time.sleep(.25)
    remaining_at_entry = deadline - time.monotonic()
with qr._reader_lifetime(int(sys.argv[2]), deadline):
    json.load(sys.stdin)  # Normal EOF must not end the lifetime.
    helper_code = "import time; print('ready', flush=True); time.sleep(20)"
    if os.environ["LIFETIME_TEST_MODE"] == "stuck_cleanup":
        helper_code = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); " + helper_code
    helper = subprocess.Popen([sys.executable, "-c", helper_code], stdout=subprocess.PIPE)
    try:
        # Publication lets the test kill the parent immediately. Arm cleanup
        # first and never expose a partly written PID pair.
        if helper.stdout.readline() != b"ready\n":
            raise RuntimeError("helper exited before readiness")
        pending = root / "pids.pending"
        pending.write_text(json.dumps([os.getpid(), helper.pid]))
        pending.replace(root / "pids.json")
        if os.environ["LIFETIME_TEST_MODE"] == "normal":
            time.sleep(.3)
            print(json.dumps({"reading": {"five_hour_pct": 12, "five_hour_resets_at": None, "seven_day_pct": None, "seven_day_resets_at": None}}), flush=True)
        else:
            time.sleep(20)
    finally:
        helper.terminate()
        helper.wait(timeout=2)
        (root / "helper-reaped").write_text(str(helper.returncode))
