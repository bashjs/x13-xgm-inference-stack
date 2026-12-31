"""wake-inference - wakes and sleeps the inference server on demand.

First-class entry points, no Hermes core changes:

* Auto-wake: ``model.request.failed`` fires per failed provider attempt. On a
  transport-level failure (``status_code`` None = the machine is asleep) the
  plugin posts "Trying to wake inference." and runs the wake script
  asynchronously - the retry loop keeps running and its normal backoff lands a
  later attempt on the awake server. (Blocking the loop here breaks Hermes'
  retry machinery: after the join releases, the next scheduled attempt never
  fires and the turn stalls.)
* Manual ``/wake``: runs the same wake script and reports the outcome. Bypasses
  the once-per-episode gate (explicit operator intent) but stays single-flight.
* Manual ``/sleep``: SSHes into the inference machine and suspends it. The
  connection is secured by a dedicated command-restricted SSH key + narrow
  NOPASSWD sudoers rule; all connection details come from the environment
  (compose file), so nothing machine-specific is hardcoded.

The wake script runs ONCE per sleep episode - no WoL spam: the episode flag is
set when a wake starts and cleared only when the script confirms the server
awake (exit 0). A timed-out or failed wake suppresses further auto runs for
WAKE_REARM_S, so later retries never re-invoke the script during the same
outage.

Lock hygiene: the single-flight lock records acquisition time; a wake in flight
longer than WAKE_TIMEOUT_S + WAKE_LOCK_MARGIN_S is treated as dead and reset.
Every path releases the lock.

Config knobs (config.yaml) that make the retry loop outlast the wake:
  agent.api_max_retries: 6           - retry window must outlast the boot
  plugins.hook_callback_timeout: 240 - default 30 s would abandon the hook

Environment (set in the compose file; consumed by the sleep script):
  SLEEP_SSH_HOST / SLEEP_SSH_USER / SLEEP_SSH_KEY
"""

import asyncio
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path

from hermes_sdk import HookContext, Plugin
from hermes_sdk.hooks import ApiFailed, model

plugin = Plugin()

WAKE_SCRIPT = "/opt/data/tools/ampere-wake.py"
SLEEP_SCRIPT = "/opt/data/tools/ampere-sleep.py"
CONFIG_PATH = "/opt/data/config.yaml"  # read the inference base_url at runtime
WAKE_TIMEOUT_S = 210  # the script polls up to 180 s; keep a margin
# A lock held longer than WAKE_TIMEOUT_S + margin is considered dead (the worker
# crashed or never started) - reset it instead of blocking /wake forever.
WAKE_LOCK_MARGIN_S = 60
# Wake after the Nth failed attempt (1-based; the hook sees 0-based retry_count).
WAKE_AFTER_RETRIES = 1
# After a wake that did NOT confirm the server awake, wait this long before the
# script may run again - bounds WoL packets during a long outage without ever
# wedging a future sleep episode.
WAKE_REARM_S = 1800

log = logging.getLogger("plugins.wake-inference")


def _inference_base_url() -> str:
    """First uncommented base_url in config.yaml = the inference gateway."""
    try:
        for line in Path(CONFIG_PATH).read_text().splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            m = re.match(r"base_url:\s*['\"]?(https?://\S+?)['\"]?\s*$", stripped)
            if m:
                return m.group(1).rstrip("/\"'")
    except Exception:
        pass
    return ""


# Plain-ASCII result strings: emoji get mangled through some notification
# transports (observed: "?? Trying to wake inference."), so markers are words.
# Sleep-command labels: distinct from RESULT_TEXT (which describes the wake
# outcome). The sleep script returns 0 both when it suspended the machine and
# when the machine was already asleep - the script's own stdout says which.
SLEEP_RESULT_TEXT = {
    0: "[ok] Sleep requested.",
    4: "[x] Sleep not configured / key missing.",
    5: "[x] Could not reach the machine over SSH.",
    6: "[x] Suspend rejected (sudoers / key restriction).",
}

RESULT_TEXT = {
    0: "[ok] Inference server is awake and serving.",
    2: "[!] Wake timed out (3 min) - the machine may need physical attention.",
    3: "[x] Wake-on-LAN packet could not be sent.",
    4: "[x] Sleep not configured or machine unreachable.",
    5: "[x] SSH to the inference machine failed.",
    6: "[x] Suspend rejected (check the sudoers / key restriction).",
}

_lock = threading.Lock()
_waking = False
_waking_at = 0.0  # time.monotonic() when the lock was acquired
_episode_active = False  # the script already ran for the current sleep episode
_last_finish = 0.0  # monotonic time of the last script completion


def _acquire_wake_lock() -> bool:
    """Acquire the single-flight lock. A lock older than timeout+margin is reset."""
    global _waking, _waking_at
    now = time.monotonic()
    with _lock:
        if _waking:
            age = now - _waking_at
            limit = WAKE_TIMEOUT_S + WAKE_LOCK_MARGIN_S
            if age <= limit:
                return False
            log.warning(
                "wake lock stale: in flight %.0fs (> %ds) - treating as dead, resetting",
                age,
                limit,
            )
        _waking = True
        _waking_at = now
    return True


def _release_wake_lock() -> None:
    global _waking
    with _lock:
        _waking = False


def _episode_allows_auto_wake() -> bool:
    """True when the script may run for this episode (or the rearm window passed)."""
    global _episode_active
    with _lock:
        if not _episode_active:
            return True
        if time.monotonic() - _last_finish >= WAKE_REARM_S:
            _episode_active = False  # long outage - allow one more run
            return True
        return False


def _note_wake_end(code) -> None:
    global _last_finish, _episode_active
    with _lock:
        _last_finish = time.monotonic()
        if code == 0:
            _episode_active = False  # server confirmed awake - episode closed


def _run_wake() -> int:
    """Run the wake script; return its exit code (0 up, 2 timeout, 3 WoL failed)."""
    try:
        proc = subprocess.run(
            ["python3", WAKE_SCRIPT],
            capture_output=True, text=True, timeout=WAKE_TIMEOUT_S,
        )
        return proc.returncode
    except Exception:
        # Covers subprocess timeout (TimeoutExpired), missing interpreter, etc.
        return 3


def _start_wake() -> tuple[bool, threading.Thread | None, dict]:
    """Single-flight wake: only one WoL+poll at a time; marks the episode active.

    Returns (started, thread, result_holder). When started is False a wake is
    already in flight (and fresh); the holder then fills with its exit code.
    """
    global _episode_active
    if not _acquire_wake_lock():
        return False, None, {}
    with _lock:
        _episode_active = True

    holder: dict = {"code": None}

    def worker() -> None:
        try:
            holder["code"] = _run_wake()
        except Exception:
            holder["code"] = 3
        finally:
            _note_wake_end(holder["code"])
            _release_wake_lock()

    thread = threading.Thread(target=worker, daemon=True, name="wake-inference")
    try:
        thread.start()
    except Exception:
        # The worker never ran - release the lock so /wake is not poisoned.
        _release_wake_lock()
        raise
    return True, thread, holder


def _is_asleep(event: ApiFailed) -> bool:
    """True for transport-level failures that mean the inference machine is
    asleep.

    This Hermes instance has exactly one LLM provider configured - the Ampere
    gateway - so ANY model request failure with no HTTP status is a transport
    failure against that gateway. The host projection redacts ``base_url`` to
    None and reports the runtime's generic provider class ('custom') instead of
    the config name ('ampere'), so name/URL matching is unreliable here; the
    status code alone is the robust signal. (If a second LLM provider is ever
    added, restore provider/URL discrimination.)
    """
    # Any HTTP status => the server answered => it is awake. None => no
    # transport at all => the machine is asleep.
    if event.status_code is not None:
        return False
    return True


@plugin.on(model.request.failed)
def on_request_failed(ctx: HookContext, event: ApiFailed) -> None:
    log.info(
        "wake-inference FIRED: retry_count=%r status_code=%r provider=%r "
        "base_url=%r configured=%r reason=%r error=%r",
        getattr(event, "retry_count", "<no attr>"),
        getattr(event, "status_code", "<no attr>"),
        getattr(event, "provider", "<no attr>"),
        getattr(event, "base_url", "<no attr>"),
        _inference_base_url(),
        getattr(event, "reason", "<no attr>"),
        getattr(event, "error", "<no attr>"),
    )
    if not _is_asleep(event):
        log.info("wake-inference: not a transport failure on the inference gateway - skip")
        return None

    # Let plain retries (attempts 1..N-1) play out before invoking the script.
    rc = event.retry_count or 0
    if rc < WAKE_AFTER_RETRIES - 1:
        log.info("wake-inference: attempt %s of %s - plain retry, no wake yet",
                 rc + 1, WAKE_AFTER_RETRIES)
        return None

    # The script runs once per sleep episode - later retries must not spam WoL.
    if not _episode_allows_auto_wake():
        log.info("wake-inference: episode already woken - suppress (no WoL spam)")
        return None

    started, thread, holder = _start_wake()
    if not started:
        return None  # wake already in flight; stay silent on repeated retries

    try:
        ctx.session.post("[..] Trying to wake inference.")
    except Exception:
        pass

    # Do NOT block the retry loop: joining here for the full wake (~3 min)
    # breaks Hermes' retry machinery (observed: after the join releases, the
    # next scheduled attempt never fires and the turn stalls). Fire the wake
    # asynchronously and return; the retry loop's normal backoff lands a later
    # attempt on the awake server. The reporter thread posts the result when
    # the script finishes.
    def _report() -> None:
        if thread is not None:
            thread.join()
        code = holder.get("code")
        try:
            ctx.session.post(RESULT_TEXT.get(code, f"Wake script exited with {code}."))
        except Exception:
            pass

    threading.Thread(target=_report, daemon=True, name="wake-inference-report").start()
    return None


@plugin.command("provider-wake", "Wake the inference provider (send the wake signal and wait until it answers)")
async def wake_command(ctx, raw_args: str) -> str:
    # Manual path: bypasses the episode gate (operator intent), keeps single-flight.
    started, thread, holder = _start_wake()
    if not started:
        return (
            "[..] A wake is already in progress - the server should answer shortly; "
            "then just send your message again."
        )
    if thread is not None:
        await asyncio.to_thread(thread.join)
    code = holder.get("code")
    return RESULT_TEXT.get(code, f"Wake script exited with {code}.")


@plugin.command("provider-sleep", "Put the inference provider to sleep (suspend it remotely)")
async def sleep_command(ctx, raw_args: str) -> str:
    # The sleep script SSHes into the machine and suspends it. Run it in a
    # thread so the command stays responsive; report the script's own output.
    def _run() -> tuple[int, str]:
        try:
            proc = subprocess.run(
                ["python3", SLEEP_SCRIPT],
                capture_output=True, text=True, timeout=60,
            )
            return proc.returncode, (proc.stdout or proc.stderr or "").strip()
        except Exception as e:
            return 5, str(e)

    code, output = await asyncio.to_thread(_run)
    line = SLEEP_RESULT_TEXT.get(code, f"Sleep script exited with {code}.")
    return f"{line}\n{output}" if output else line