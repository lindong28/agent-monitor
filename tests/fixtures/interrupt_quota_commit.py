"""Stop an isolated recovery at a real persistence boundary for a cold reader."""
from contextlib import contextmanager
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_codex_accounts import AccountActionsTests
from agent_monitor.accounts import account_holds, codex_accounts as ca
from agent_monitor.accounts.upstream_controls import Controls, Lease


def main():
    root, profile, operation, pause, route, at = sys.argv[1:]
    fixture = AccountActionsTests()
    fixture.setUp()  # routes every provider process to the synthetic stdio peer
    fixture.manager.close()
    manager = fixture.manager = ca.Manager(Path(root))

    @contextmanager
    def publish(block):
        if at == "before-publication":
            os._exit(51)
        yield

    write = ca.write_record
    def checkpoint(path, value):
        if at == "after-settlement" and (value.get("operation") or {}).get("stage") == "succeeded":
            os._exit(52)
        write(path, value)
    ca.write_record = checkpoint
    save_controls = Controls._save
    def control_checkpoint(controls, provider, state):
        save_controls(controls, provider, state)
        active = state.get("active") or {}
        if at == "before-local-probe" and active.get("account_preflight"):
            os._exit(56)
        if at == "before-handoff" and active.get("upstream_lease"):
            os._exit(57)
        if (at == "after-handoff" and controls.root == manager.controls.root
                and active.get("recovery_profile") and not active.get("account_preflight")):
            os._exit(58)
    Controls._save = control_checkpoint
    close = ca.Rpc.close
    def close_peer(peer):
        close(peer)
        if at == "after-peer-close" and manager.read(manager.directory(profile))["operation"].get("candidate_quota"):
            os._exit(55)
    ca.Rpc.close = close_peer
    finish_request = Lease.finish_request
    def before_release(lease, *, local_commit=None):
        if at == "before-shared-release" and local_commit is None:
            os._exit(53)
        if at == "before-account-release" and local_commit is not None:
            os._exit(54)
        finish_request(lease, local_commit=local_commit)
    Lease.finish_request = before_release
    try:
        if route == "saved":
            def forbidden(*args, **kwargs):
                raise AssertionError("local commit attempted to construct a provider client")
            manager.open_rpc = forbidden
            manager.commit_saved_recovery(profile, operation, pause, publication=publish)
        else:
            record = manager.read(manager.directory(profile))
            if route == "shared-reauthorize":
                binding = manager.reauthorization_binding(record, manager.controls.read("codex"))
            else:
                controls = account_holds.controls(manager.root.parent, record["account_id"], record["email"])
                binding = manager.reauthorization_binding(record, controls.read("codex"), pause_scope="account")
                binding["pause_scope"] = "account"
            manager.start_reauthorization(profile, binding, publication=publish)
            fixture.wait(profile)
    finally:
        fixture.doCleanups()
    raise AssertionError("requested recovery checkpoint was not reached")


if __name__ == "__main__":
    main()
