#!/usr/bin/env python3
"""ampere-sleep.py - deterministic sleep tool for the Ampere inference server.

SSHes into the inference machine and suspends it. The connection is secured by
a dedicated SSH key whose authorized_keys entry is command-restricted on the
target (it may only run 'sudo systemctl suspend'), backed by a narrow NOPASSWD
sudoers rule. All connection details come from the environment (set in the
compose file), so nothing machine-specific is hardcoded - the code is safe to
publish.

Usage:
    python3 ampere-sleep.py            # suspend the machine
    python3 ampere-sleep.py --check    # only report whether it is reachable

Exit codes:
    0  suspend command accepted (machine is going to sleep)
    4  machine not reachable / not configured
    5  ssh failed (key, host key, or connection problem)
    6  the suspend command was rejected (sudoers / command restriction)

Config (environment; set in the compose file):
    SLEEP_SSH_HOST   inference machine hostname or IP
    SLEEP_SSH_USER   ssh user on that machine
    SLEEP_SSH_KEY    path to the private key (inside the container)
"""
import os
import subprocess
import sys
import time

HOST = os.environ.get("SLEEP_SSH_HOST", "")
USER = os.environ.get("SLEEP_SSH_USER", "")
KEY = os.environ.get("SLEEP_SSH_KEY", "")
# The command the restricted key is allowed to run; must match the
# authorized_keys command="..." restriction and the sudoers rule exactly.
SUSPEND_CMD = "sudo systemctl suspend"
SSH_TIMEOUT_S = 20


def _base_ssh() -> list[str]:
    return [
        "ssh",
        "-i", KEY,
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        "-o", "StrictHostKeyChecking=accept-new",
        f"{USER}@{HOST}",
    ]


def reachable() -> bool:
    """True if the machine answers ssh (and the key is accepted)."""
    try:
        proc = subprocess.run(
            _base_ssh() + ["true"],
            capture_output=True, text=True, timeout=SSH_TIMEOUT_S,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _gateway_answers() -> bool:
    """True if the inference gateway answers - i.e. the machine is AWAKE.
    Returns False when WAKE_GATEWAY is unset (then SSH alone decides)."""
    url = os.environ.get("WAKE_GATEWAY", "")
    if not url:
        return False
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


def suspend() -> int:
    if not (HOST and USER and KEY):
        print("sleep: not configured (SLEEP_SSH_HOST/USER/KEY unset)")
        return 4
    if not os.path.exists(KEY):
        print(f"sleep: key file missing: {KEY}")
        return 4

    # Do NOT preemptively probe the gateway to decide "already asleep": the
    # probe runs from wherever this script executes (often a container) whose
    # route to the machine may differ from the SSH route, so a failed probe
    # does not reliably mean "asleep" and would wrongly skip a valid suspend.
    # Just try the SSH suspend; interpret a failure with the gateway probe.
    print(f"sleep: suspending {USER}@{HOST} ...")
    try:
        proc = subprocess.run(
            _base_ssh() + [SUSPEND_CMD],
            capture_output=True, text=True, timeout=SSH_TIMEOUT_S + 10,
        )
    except subprocess.TimeoutExpired:
        # The machine may already be suspending (ssh can hang as it goes down);
        # treat a timeout after the command was sent as "accepted".
        print("sleep: ssh timed out - the machine may be suspending anyway")
        return 0
    except Exception as e:
        print(f"sleep: ssh error: {e}")
        return 5

    if proc.returncode == 0:
        print("sleep: suspend accepted - the machine is going to sleep")
        return 0
    err = (proc.stderr or proc.stdout or "").strip()
    if "permission" in err.lower() or "sudo" in err.lower() or "not allowed" in err.lower():
        print(f"sleep: suspend rejected: {err}")
        return 6
    # SSH failed to connect. Use the gateway probe to classify: if the gateway
    # is silent too, the machine is asleep (nothing to do - success); if the
    # gateway answers, the machine is awake but SSH is unreachable (a real
    # network/path problem). When WAKE_GATEWAY is unset we cannot tell, so
    # report the SSH failure as-is.
    if "timed out" in err.lower() or "connection" in err.lower() or "unreachable" in err.lower():
        if os.environ.get("WAKE_GATEWAY") and not _gateway_answers():
            print("sleep: machine is already asleep - nothing to do")
            return 0
        print(f"sleep: ssh could not connect ({err}) - network/path problem")
        return 5
    print(f"sleep: ssh returned {proc.returncode}: {err}")
    return 5


def main() -> None:
    args = sys.argv[1:]
    if "--check" in args:
        if not (HOST and USER and KEY):
            print("sleep: not configured")
            sys.exit(4)
        ok = reachable()
        print("sleep: machine is reachable" if ok else "sleep: machine NOT reachable")
        sys.exit(0 if ok else 4)

    code = suspend()
    sys.exit(code)


if __name__ == "__main__":
    main()