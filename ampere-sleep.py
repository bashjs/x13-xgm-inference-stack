#!/usr/bin/env python3
"""ampere-sleep.py - deterministic sleep tool for an idle-suspending inference server.

SSHes into the inference machine and suspends it. The connection is secured by
a dedicated SSH key whose authorized_keys entry is command-restricted on the
target (it may only run 'sudo systemctl suspend'), backed by a narrow NOPASSWD
sudoers rule. All connection details come from the environment - nothing
machine-specific is hardcoded, so this file is safe to publish.

Usage:
    python3 ampere-sleep.py            # suspend the machine
    python3 ampere-sleep.py --check    # only report whether it is reachable

Exit codes:
    0  suspend accepted (or the machine was already asleep - nothing to do)
    4  not configured / key file missing
    5  ssh failed (key, host key, or connection problem)
    6  the suspend command was rejected (sudoers / command restriction)

Config (environment; set these, e.g. in a compose file):
    SLEEP_SSH_HOST   inference machine hostname or IP
    SLEEP_SSH_USER   ssh user on that machine
    SLEEP_SSH_KEY    path to the private key (inside the container)
    WAKE_GATEWAY     (optional) OpenAI-compatible status endpoint used to tell
                     "already asleep" from "network broken"; e.g.
                     http://<host>:<port>/status
"""
import os
import subprocess
import sys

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
    Returns False when WAKE_GATEWAY is unset (then ssh alone decides)."""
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

    # If the gateway is configured and silent, the machine is already asleep -
    # report it cleanly instead of a confusing ssh failure. (When WAKE_GATEWAY
    # is unset we cannot tell, so we just try the ssh suspend.)
    if os.environ.get("WAKE_GATEWAY") and not _gateway_answers():
        print("sleep: machine is already asleep - nothing to do")
        return 0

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
    # ssh failed while the gateway was answering: the machine is awake but we
    # cannot reach it over ssh - a real network/path problem, not "asleep".
    if "timed out" in err.lower() or "connection" in err.lower():
        print(f"sleep: machine is awake but ssh failed ({err}) - network/path problem")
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