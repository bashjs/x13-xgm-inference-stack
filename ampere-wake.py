#!/usr/bin/env python3
"""ampere-wake.py - deterministic wake tool for an idle-suspending inference server.

Sends a Wake-on-LAN magic packet for the server's NIC, then polls its
OpenAI-compatible gateway until it answers. Stdlib only; safe to run from any
terminal tool (e.g. an agent's shell).

All machine-specific values come from the environment - nothing is hardcoded,
so this file is safe to publish. Set these (e.g. in a compose file):

    WAKE_MAC        target NIC MAC, no colons (the WoL target)
    WAKE_GATEWAY    OpenAI-compatible status endpoint to poll, e.g.
                    http://<host>:<port>/status
    WAKE_BROADCAST  (optional) LAN broadcast address for the magic packet;
                    defaults to the directed broadcast of WAKE_GATEWAY's
                    subnet is NOT assumed - set it explicitly, e.g.
                    192.168.1.255. Defaults to 255.255.255.255 if unset.
    WAKE_UNICAST    (optional) unicast address to also send to (usually the
                    server's own IP). Defaults to the host of WAKE_GATEWAY.

Usage:
    python3 ampere-wake.py              # full wake: WoL + poll until ready
    python3 ampere-wake.py --send-only  # just send the packet, no polling
    python3 ampere-wake.py --timeout 240 # custom poll timeout (seconds)

Exit codes:
    0  gateway answered (machine is awake and serving)
    2  timed out waiting for the gateway
    3  could not send the WoL packet / missing configuration
"""
import os
import socket
import sys
import time
import urllib.request
from urllib.parse import urlparse

MAC = os.environ.get("WAKE_MAC", "")
GATEWAY = os.environ.get("WAKE_GATEWAY", "")
POLL_INTERVAL_S = 5
DEFAULT_TIMEOUT_S = 180   # machine wakes in <10 s; engines ~40 s after


def _gw_host() -> str:
    """Host part of WAKE_GATEWAY (the unicast WoL target by default)."""
    if not GATEWAY:
        return ""
    try:
        return urlparse(GATEWAY).hostname or ""
    except Exception:
        return ""


def send_wol() -> None:
    if not MAC:
        print("wol: WAKE_MAC not set")
        sys.exit(3)
    mac = bytes.fromhex(MAC)
    packet = b"\xff" * 6 + mac * 16
    broadcast = os.environ.get("WAKE_BROADCAST", "255.255.255.255")
    unicast = os.environ.get("WAKE_UNICAST", _gw_host())
    targets = [t for t in (broadcast, unicast) if t]
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    errors = []
    for dest in targets:
        try:
            s.sendto(packet, (dest, 9))
            print(f"wol: sent to {dest}:9 ({len(packet)} bytes)")
        except OSError as e:
            errors.append(f"{dest}: {e}")
    s.close()
    if errors and len(errors) == len(targets):
        print(f"wol: FAILED all targets: {'; '.join(errors)}")
        sys.exit(3)
    if errors:
        print(f"wol: warning: {errors[0]}")


def gateway_up() -> bool:
    if not GATEWAY:
        return False
    try:
        with urllib.request.urlopen(GATEWAY, timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


def poll(timeout_s: int) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if gateway_up():
            print(f"ready: gateway answered after {time.time() - t0:.0f}s")
            return True
        print(f"waiting... {time.time() - t0:.0f}s / {timeout_s}s")
        time.sleep(POLL_INTERVAL_S)
    return False


def main() -> None:
    args = sys.argv[1:]
    send_only = "--send-only" in args
    timeout_s = DEFAULT_TIMEOUT_S
    if "--timeout" in args:
        try:
            timeout_s = int(args[args.index("--timeout") + 1])
        except (IndexError, ValueError):
            print("usage: ampere-wake.py [--send-only] [--timeout SECONDS]")
            sys.exit(3)

    if not (MAC and GATEWAY):
        print("wake: WAKE_MAC and WAKE_GATEWAY must be set")
        sys.exit(3)

    # If it is already awake, say so and do nothing.
    if gateway_up():
        print("already awake: gateway answered")
        sys.exit(0)

    send_wol()
    if send_only:
        sys.exit(0)

    if not poll(timeout_s):
        print(f"TIMEOUT: gateway not answering after {timeout_s}s. "
              "The machine may need physical attention (power button).")
        sys.exit(2)

    print("note: the first inference request after wake may pay a cold model "
          "load; use a long timeout, do not retry immediately.")


if __name__ == "__main__":
    main()