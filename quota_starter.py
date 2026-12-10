"""Local, opt-in Codex quota window monitor/starter (Python 3.10+)."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass

VERSION = "0.1.0"
WEEK = 10080
FIVE_HOUR = 300
MIN_INTERVAL = 60
MAX_INTERVAL = 900
FULL_TOLERANCE = 90
DRIFT_TOLERANCE = 30
COOLDOWN = 5 * 3600
PROMPT = "Reply only with OK. Do not use tools, read files, or run commands."
LOG = logging.getLogger("quota-starter")


class UnsafeState(RuntimeError):
    pass


@dataclass(frozen=True)
class Window:
    duration: int
    used: int
    reset: int


def windows(snapshot: dict) -> dict[int, Window]:
    result = {}
    for key in ("primary", "secondary"):
        item = snapshot.get(key)
        if not isinstance(item, dict):
            continue
        duration, used, reset = (item.get(k) for k in
                                 ("windowDurationMins", "usedPercent", "resetsAt"))
        if type(duration) is not int or duration not in (WEEK, FIVE_HOUR):
            continue
        if type(used) is not int or not 0 <= used <= 100 or type(reset) is not int or reset <= 0:
            raise UnsafeState("Invalid rate limit window")
        if duration in result:
            raise UnsafeState("Duplicate rate limit window")
        result[duration] = Window(duration, used, reset)
    return result


def unstarted(previous: Window, current: Window, before: int, now: int) -> bool:
    elapsed = now - before
    return (previous.duration == current.duration
            and MIN_INTERVAL <= elapsed <= MAX_INTERVAL
            and previous.used == current.used == 0
            and abs(previous.reset - before - previous.duration * 60) <= FULL_TOLERANCE
            and abs(current.reset - now - current.duration * 60) <= FULL_TOLERANCE
            and abs(current.reset - previous.reset - elapsed) <= DRIFT_TOLERANCE
            and current.reset > previous.reset)


def candidates(old: dict, identity: str, now: int, current: dict[int, Window], enabled: set[int]) -> list[int]:
    if old.get("identity") != identity or type(old.get("observed")) is not int:
        return []
    previous = old.get("windows", {})
    return [duration for duration in sorted(enabled & current.keys())
            if str(duration) in previous and unstarted(Window(**previous[str(duration)]),
                current[duration], old["observed"], now)]


def included_usage_allowed(result: dict, snapshot: dict, current: dict[int, Window], now: int) -> bool:
    # Missing backend permission is not permission to send. No fallback or reset redemption.
    if result.get("ordinaryUsageAllowed") is not True:
        return False
    if snapshot.get("spendControlReached") is not False or snapshot.get("rateLimitReachedType") is not None:
        return False
    if set(current) != {WEEK, FIVE_HOUR}:
        return False
    if any(w.used >= 90 or w.reset <= now for w in current.values()):
        return False
    return True


def digest_identity(account: dict, usage: dict) -> str:
    info = account.get("account") or {}
    if info.get("type") != "chatgpt":
        raise UnsafeState("ChatGPT login required; no API key fallback")
    user = account.get("userId") or info.get("email")
    workspace = usage.get("accountId")
    if not isinstance(user, str) or not user or not isinstance(workspace, str) or not workspace:
        raise UnsafeState("Account/workspace identity unavailable")
    return hashlib.sha256(json.dumps([user, workspace]).encode()).hexdigest()


class AppServer:
    def __init__(self, executable: str, cwd: str, timeout: int):
        self.executable, self.cwd, self.timeout = executable, cwd, timeout
        self.messages: queue.Queue = queue.Queue()
        self.next_id = 0
        self.proc = None
        self.notifications: list[dict] = []

    def __enter__(self):
        env = os.environ.copy()
        # Never supply credentials to Codex from this program.
        self.proc = subprocess.Popen([self.executable, "app-server"], cwd=self.cwd, env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, encoding="utf-8", bufsize=1)
        threading.Thread(target=self._reader, daemon=True).start()
        try:
            self.call("initialize", {"clientInfo": {"name": "codex-quota-starter",
                       "title": "Codex Quota Starter", "version": VERSION}})
            self.send({"method": "initialized", "params": {}})
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        if self.proc:
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
                self.proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
            finally:
                if self.proc.stdout:
                    self.proc.stdout.close()

    def _reader(self):
        try:
            for line in self.proc.stdout:
                self.messages.put(json.loads(line))
        except (ValueError, OSError):
            pass
        finally:
            self.messages.put(None)

    def send(self, message: dict):
        self.proc.stdin.write(json.dumps(message, ensure_ascii=True) + "\n")
        self.proc.stdin.flush()

    def receive(self, deadline: float) -> dict:
        try:
            message = self.messages.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            raise UnsafeState("App Server timeout") from None
        if not isinstance(message, dict):
            raise UnsafeState("App Server closed or sent invalid JSON")
        if "method" in message and "id" in message:
            # Never approve tool execution, logins, or other server requests.
            self.send({"id": message["id"], "error": {"code": -32601, "message": "Not supported"}})
            raise UnsafeState("Unexpected server request; stopped")
        return message

    def call(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        request_id = self.next_id
        request = {"id": request_id, "method": method}
        if params is not None:
            request["params"] = params
        self.send(request)
        deadline = time.monotonic() + self.timeout
        while True:
            msg = self.receive(deadline)
            if msg.get("id") == request_id:
                if "error" in msg or not isinstance(msg.get("result"), dict):
                    raise UnsafeState(f"RPC failed: {method}")
                return msg["result"]
            if "method" in msg:
                self.notifications.append(msg)

    def observe(self):
        account = self.call("account/read", {"refreshToken": False})
        if (account.get("account") or {}).get("type") != "chatgpt":
            raise UnsafeState("ChatGPT login required")
        result = self.call("account/rateLimits/read", {"excludeResetCreditDetails": True})
        snapshot = (result.get("rateLimitsByLimitId") or {}).get("codex") or result.get("rateLimits")
        if not isinstance(snapshot, dict) or snapshot.get("limitId") != "codex":
            raise UnsafeState("Canonical Codex quota unavailable")
        identity = digest_identity(account, result)
        return identity, result, snapshot, windows(snapshot)

    def start_turn(self, model: str, identity: str, old: dict, targets: list[int]):
        config = self.call("config/read", {"includeLayers": False}).get("config")
        if not isinstance(config, dict) or config.get("model_provider") not in (None, "openai"):
            raise UnsafeState("Non-OpenAI provider or unknown configuration")
        if config.get("service_tier") not in (None, "default", "standard"):
            raise UnsafeState("Non-standard service tier configured")
        # Use a temporary empty directory and retain the user's managed configuration.
        reply = self.call("thread/start", {"cwd": self.cwd, "model": model,
                          "ephemeral": True, "approvalPolicy": "never", "sandbox": "read-only",
                          "serviceTier": None})
        thread = reply.get("thread") or {}
        if thread.get("ephemeral") is not True or reply.get("modelProvider", thread.get("modelProvider")) != "openai":
            raise UnsafeState("Cannot confirm ephemeral first-party thread")
        if reply.get("approvalPolicy") != "never" or (reply.get("sandbox") or {}).get("type") != "readOnly":
            raise UnsafeState("Cannot confirm read-only sandbox and no approvals")
        if reply.get("model") != model:
            raise UnsafeState("Unexpected model selection")
        if reply.get("serviceTier") not in (None, "default", "standard"):
            raise UnsafeState("Unexpected service tier")
        # Recheck account and entitlement immediately before sending a normal turn.
        latest_identity, result, snap, current = self.observe()
        now = int(time.time())
        if latest_identity != identity or not included_usage_allowed(result, snap, current, now):
            raise UnsafeState("Account or included quota changed")
        if not candidates(old, identity, now, current, set(targets)):
            raise UnsafeState("Target window no longer appears unstarted")
        if not thread.get("id"):
            raise UnsafeState("Thread ID unavailable")
        self.notifications.clear()
        response = self.call("turn/start", {"threadId": thread["id"], "effort": "low",
                             "input": [{"type": "text", "text": PROMPT}]})
        turn_id = (response.get("turn") or {}).get("id")
        if not turn_id:
            raise UnsafeState("Turn ID unavailable")
        deadline = time.monotonic() + self.timeout
        while True:
            msg = self.notifications.pop(0) if self.notifications else self.receive(deadline)
            if msg.get("method") == "turn/completed":
                params = msg.get("params") or {}
                turn = params.get("turn") or {}
                if params.get("threadId") == thread["id"] and turn.get("id") == turn_id:
                    if turn.get("status") != "completed":
                        raise UnsafeState("Turn did not complete successfully")
                    return


@contextmanager
def exclusive_lock(path: Path):
    with path.open("a+b") as file:
        if os.name == "nt":
            import msvcrt
            file.seek(0, os.SEEK_END)
            if file.tell() == 0:
                file.write(b"0")
                file.flush()
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                yield
            finally:
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(file, fcntl.LOCK_UN)


def save_state(path: Path, state: dict):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(state, file, ensure_ascii=True)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def run(args):
    root = args.state_dir.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    handler = RotatingFileHandler(root / "quota-starter.log", maxBytes=256_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.addHandler(handler)
    try:
        with exclusive_lock(root / "run.lock"):
            state_path = root / "state.json"
            old = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
            if not isinstance(old, dict):
                raise UnsafeState("Invalid local state")
            exe = shutil.which(args.codex) or (str(Path(args.codex).resolve()) if Path(args.codex).is_file() else None)
            if not exe:
                raise UnsafeState("Codex executable not found")
            if os.name == "nt" and Path(exe).suffix.lower() not in (".exe", ".cmd", ".bat"):
                exe = shutil.which("codex.cmd") or exe
            with tempfile.TemporaryDirectory(prefix="codex-quota-starter-") as cwd, AppServer(exe, cwd, args.timeout) as server:
                identity, result, snapshot, current = server.observe()
                now = int(time.time())
                enabled = {WEEK} | ({FIVE_HOUR} if args.five_hour else set())
                targets = candidates(old, identity, now, current, enabled)
                last_attempt = old.get("last_attempt", 0)
                if type(last_attempt) is not int or last_attempt > now:
                    raise UnsafeState("Invalid local attempt timestamp or system clock")
                state = {"identity": identity, "observed": now, "windows": {str(k): asdict(v) for k, v in current.items()},
                         "last_attempt": last_attempt, "pending_attempt": old.get("pending_attempt", False)}
                save_state(state_path, state)
                LOG.info("Windows: %s; suspected unstarted: %s", [(k, v.used, v.reset) for k, v in current.items()], targets)
                if not targets:
                    return 0
                if not args.execute:
                    LOG.info("Monitor mode: no turn sent")
                    return 0
                if state["pending_attempt"] is not False:
                    LOG.warning("Previous attempt uncertain: inspect logs and clear pending_attempt manually")
                    return 0
                if now - last_attempt < COOLDOWN:
                    LOG.info("Cooldown active: no turn sent")
                    return 0
                if not included_usage_allowed(result, snapshot, current, now):
                    LOG.warning("Ordinary included usage not confirmed: no turn sent")
                    return 0
                model = args.model or snapshot.get("normalModelSlug")
                if not isinstance(model, str) or not model:
                    raise UnsafeState("Specify a normal included model with --model")
                if snapshot.get("normalModelSlug") and model != snapshot["normalModelSlug"]:
                    raise UnsafeState("Model does not match the quota's normal model")
                # Persist before any possible turn, even if it fails or times out.
                state["last_attempt"] = now
                state["pending_attempt"] = True
                save_state(state_path, state)
                server.start_turn(model, identity, old, targets)
                state["pending_attempt"] = False
                save_state(state_path, state)
                LOG.info("One ordinary turn completed; check subsequent observations for anchoring")
                return 0
    except (UnsafeState, OSError, ValueError, TypeError, KeyError) as exc:
        # Do not log raw server replies or account data.
        LOG.error("Stopped: %s", str(exc) if isinstance(exc, UnsafeState) else type(exc).__name__)
        return 1
    finally:
        LOG.removeHandler(handler)
        handler.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Opt in to a single ordinary turn when eligible")
    parser.add_argument("--five-hour", action="store_true", help="Also monitor the 5-hour window")
    parser.add_argument("--model", help="Normal included Codex model; no fallback")
    parser.add_argument("--codex", default="codex", help="Codex executable path")
    parser.add_argument("--state-dir", type=Path, default=Path.home() / ".codex-quota-starter")
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args()
    if not 10 <= args.timeout <= 180:
        parser.error("--timeout must be 10..180 seconds")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
