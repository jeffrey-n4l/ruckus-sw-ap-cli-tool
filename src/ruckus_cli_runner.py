#!/usr/bin/env python3
"""
Ruckus CLI Runner
=================
A small GUI that runs CLI commands on Ruckus ICX switches or SmartZone-managed
APs, many devices at once, by hopping through an SSH jumphost.

How each device session works:

    your Mac --(SSH, paramiko)--> jumphost shell --(types `ssh user@device`)--> device CLI

Switch runs:  exec/show commands -> optional config commands (configure terminal
              ... end) -> write memory -> optional reload.
AP runs:      rkscli commands (get/set/...); `reboot` is allowed as the last line.

Results go to a timestamped folder: results.xlsx (Summary / Output / Run info),
summary.csv, output.csv and run.log.

Requirements: Python 3.10+ with Tk, and `pip install paramiko openpyxl`.
"""

from __future__ import annotations

import codecs
import csv
import json
import queue
import re
import shlex
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk
except ImportError:  # pragma: no cover
    sys.exit("Tkinter is missing. Install Python from python.org, "
             "or with Homebrew: brew install python-tk")

try:
    import paramiko
except ImportError:  # checked again when a run starts
    paramiko = None

try:
    import openpyxl
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
except ImportError:  # falls back to CSV only
    openpyxl = None


# --------------------------------------------------------------------------
# Settings and constants
# --------------------------------------------------------------------------

APP_NAME = "Ruckus CLI Runner"
SWITCH, AP = "switch", "ap"
KIND_LABEL = {SWITCH: "ICX switches", AP: "SmartZone APs"}
MONO_FONT = ("Menlo" if sys.platform == "darwin"
             else "Consolas" if sys.platform.startswith("win") else "DejaVu Sans Mono")

SETTINGS_FILE = Path.home() / ".ruckus_cli_runner.json"   # never holds passwords
DEFAULT_OUTPUT_DIR = Path.home() / "Documents" / "Ruckus CLI Runner Output"
DEFAULT_SSH_OPTS = ("-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
                    "-o ConnectTimeout=15")

# Older ICX firmware only offers these legacy algorithms; modern OpenSSH disables them.
DEFAULT_SWITCH_SSH_OPTS = "-oHostKeyAlgorithms=+ssh-rsa -oKexAlgorithms=+diffie-hellman-group1-sha1"

MAX_ATTEMPTS = 2            # first try + one retry
RETRY_DELAY = 3             # seconds between attempts
JUMP_HANDSHAKE_LIMIT = 5    # simultaneous logins to the jumphost (sshd MaxStartups)
AUTH_FAIL_BREAKER = 3       # stop the run after this many credential rejections with no success
LOGIN_TIMEOUT = 45          # seconds to get from `ssh ...` to the device prompt
SAVE_TIMEOUT = 180          # seconds allowed for `write memory`
EXCEL_CELL_LIMIT = 32000    # Excel's hard limit is 32,767 characters per cell

# --- terminal text clean-up ---
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][0-9A-Za-z]|\x1b[=>78DEHMc]")
CTRL_RE = re.compile(r"[\x00-\x07\x0b-\x1f\x7f]")   # drops \r and ESC, keeps \t \n \x08

# --- prompts and messages seen while logging in ---
HOSTKEY_RE = re.compile(r"continue connecting[^\n]*\?\s*\Z", re.I)
PASSWORD_RE = re.compile(r"pass(word|code)[^\n]*:\s*\Z", re.I)
LOGIN_RE = re.compile(r"(please login|user ?name|login)\s*:\s*\Z", re.I)
SSH_FAIL_RE = re.compile(
    r"permission denied|login incorrect|authentication failed|access denied|"
    r"too many authentication failures|connection refused|connection timed out|"
    r"operation timed out|no route to host|network is unreachable|"
    r"could not resolve hostname|name or service not known|"
    r"host key verification failed|unable to negotiate|connection reset", re.I)
AUTH_FAIL_RE = re.compile(
    r"permission denied|login incorrect|authentication failed|access denied|"
    r"too many authentication failures", re.I)
CLOSED_RE = re.compile(r"connection to \S+ closed|connection closed by", re.I)

# --- device prompts ---
SWITCH_PROMPT_RE = re.compile(r"[^\n]*[>#] ?\Z")
AP_PROMPT_RE = re.compile(r"rkscli: ?\Z")
MORE_RE = re.compile(r"-+ ?\(?more\b[^\n]*\Z", re.I)
YES_NO_RE = re.compile(r"(\(enter 'y' or 'n'\)|\(y/n\)|\[y/n\]|\(yes/no\)|\[yes/no\])[^\n]*\Z", re.I)

# --- CLI error lines in command output ---
CLI_ERROR_RE = re.compile(
    r"^\s*(invalid input|error\b|incomplete command|unrecognized command|"
    r"ambiguous input|unknown command|command not found)", re.I | re.M)

# --- command list hygiene ---
CONF_T_RE = re.compile(r"^conf(ig(ure)?)?(\s+t(erm(inal)?)?)?$", re.I)
WRITE_MEM_RE = re.compile(r"^wr(ite)?(\s+mem(ory)?)?$", re.I)
HOST_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:%\-]+$")
AP_CHANGE_WORDS = {"set", "reboot", "factory", "fw", "del", "delete", "remove", "reset", "upgrade"}


# --------------------------------------------------------------------------
# Data classes
# --------------------------------------------------------------------------

@dataclass
class Job:
    kind: str
    devices: list[str]
    jump_host: str
    jump_port: int
    jump_user: str
    jump_pw: str
    dev_user: str
    dev_pw: str
    exec_cmds: list[str] = field(default_factory=list)     # switch
    config_cmds: list[str] = field(default_factory=list)   # switch
    reload: bool = False                                    # switch
    ap_cmds: list[str] = field(default_factory=list)       # AP
    workers: int = 10
    cmd_timeout: int = 60
    ssh_opts: str = DEFAULT_SSH_OPTS
    switch_ssh_opts: str = DEFAULT_SWITCH_SSH_OPTS
    out_dir: Path = DEFAULT_OUTPUT_DIR


@dataclass
class DeviceResult:
    device: str
    kind: str
    status: str = "Queued"
    attempts: int = 0
    message: str = ""
    prompt: str = ""
    cli_errors: int = 0
    outputs: list[tuple[str, str]] = field(default_factory=list)
    started: str = ""
    duration: float = 0.0

    def summary_row(self) -> list:
        return [self.device, KIND_LABEL[self.kind], self.status, self.attempts,
                self.prompt, self.cli_errors, self.message, self.started,
                round(self.duration, 1)]


SUMMARY_HEADERS = ["Device", "Type", "Status", "Attempts", "Prompt", "CLI errors",
                   "Message", "Started", "Duration (s)"]


class SessionError(Exception):
    """A device session failed. `retryable` and `auth` drive the retry logic."""

    def __init__(self, msg: str, *, retryable: bool = True, auth: bool = False):
        super().__init__(msg)
        self.retryable = retryable
        self.auth = auth


class ChannelClosed(SessionError):
    pass


class ExpectTimeout(SessionError):
    pass


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _apply_backspaces(s: str) -> str:
    out: list[str] = []
    for ch in s:
        if ch == "\x08":
            if out and out[-1] != "\n":
                out.pop()
        else:
            out.append(ch)
    return "".join(out)


def clean_chunk(s: str) -> str:
    s = ANSI_RE.sub("", s)
    s = s.replace("\r\n", "\n")
    return CTRL_RE.sub("", s)


def last_lines(s: str, n: int = 2) -> str:
    lines = [ln.strip() for ln in s.strip().splitlines() if ln.strip()]
    return " | ".join(lines[-n:]) if lines else "(no output)"


def first_error_line(output: str) -> str:
    m = CLI_ERROR_RE.search(output)
    if not m:
        return last_lines(output, 1)
    end = output.find("\n", m.start())
    return output[m.start():end if end != -1 else None].strip()


def strip_echo(text: str, command: str) -> str:
    """Drop the echoed command (first line) and the trailing prompt (last line)."""
    lines = text.split("\n")[:-1]
    if lines and command.strip() and command.strip() in lines[0]:
        lines = lines[1:]
    return "\n".join(lines).strip("\n")


def parse_command_lines(text: str) -> list[str]:
    cmds = []
    for raw in text.splitlines():
        line = raw.strip()
        if line and not line.startswith(("!", "#")):
            cmds.append(line)
    return cmds


def parse_device_file(path: Path) -> tuple[list[str], list[str]]:
    """Return (devices, bad_lines). One device per line; '#' starts a comment."""
    devices, bad, seen = [], [], set()
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        token = line.split()[0]
        if not HOST_TOKEN_RE.match(token):
            bad.append(raw.strip())
            continue
        if token not in seen:
            seen.add(token)
            devices.append(token)
    return devices, bad


def ssh_error_message(matched: str) -> tuple[str, bool, bool]:
    """Turn ssh client error text into (friendly message, is_auth_failure, retryable)."""
    low = matched.lower()
    if AUTH_FAIL_RE.search(matched):
        return "Device rejected the username/password", True, False
    if "unable to negotiate" in low:
        return ("SSH algorithm mismatch - check 'Switch-only SSH options' "
                "(the device's offer is in run.log)"), False, False
    if "host key verification failed" in low:
        return "Host key check failed - check 'Extra SSH options'", False, False
    return f"SSH from jumphost failed: {matched.strip()}", False, True


# --------------------------------------------------------------------------
# Interactive shell over a paramiko channel (a tiny "expect")
# --------------------------------------------------------------------------

class Shell:
    POLL = 0.05

    def __init__(self, chan):
        self.chan = chan
        self.buf = ""
        self._hold = ""
        self._dec = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def send(self, s: str) -> None:
        self.chan.send(s)

    def sendline(self, s: str = "") -> None:
        self.chan.send(s + "\r")

    def _feed(self, text: str) -> None:
        text = self._hold + text
        self._hold = ""
        esc = text.rfind("\x1b")   # keep a half-received escape sequence for next time
        if esc != -1 and len(text) - esc < 32 and not ANSI_RE.match(text, esc):
            self._hold, text = text[esc:], text[:esc]
        text = clean_chunk(text)
        if "\x08" in text:
            self.buf = _apply_backspaces(self.buf + text)
        else:
            self.buf += text

    def _pump(self) -> bool:
        got = False
        while self.chan.recv_ready():
            data = self.chan.recv(65536)
            if not data:
                break
            self._feed(self._dec.decode(data))
            got = True
        return got

    def is_closed(self) -> bool:
        return self.chan.closed or (self.chan.exit_status_ready() and not self.chan.recv_ready())

    def _first_match(self, patterns, offset=0):
        for i, pat in enumerate(patterns):
            m = pat.search(self.buf)
            if m:
                return offset + i, m
        return None

    def expect(self, patterns, timeout, *, idle_patterns=(), idle_secs=2.5,
               settle=0.3, pager=True):
        """Wait until one of `patterns` matches the received text.

        Returns (index, consumed_text, match). `idle_patterns` are only tried once
        the device has been quiet for `idle_secs`. A match that ends exactly at the
        end of the buffer must stay quiet for `settle` seconds, so a line that just
        happens to look like a prompt mid-output is not mistaken for the prompt.
        """
        deadline = time.monotonic() + timeout
        last_rx = time.monotonic()
        while True:
            if self._pump():
                last_rx = time.monotonic()
            if pager and MORE_RE.search(self.buf):
                self.buf = MORE_RE.sub("", self.buf)
                self.send(" ")
                continue
            hit = self._first_match(patterns)
            if hit is None and idle_patterns and time.monotonic() - last_rx >= idle_secs:
                hit = self._first_match(idle_patterns, offset=len(patterns))
            if hit:
                idx, m = hit
                if settle and m.end() == len(self.buf):
                    time.sleep(settle)
                    if self._pump():
                        last_rx = time.monotonic()
                        continue
                text = self.buf[:m.end()]
                self.buf = self.buf[m.end():]
                return idx, text, m
            if self.is_closed():
                self._pump()
                raise ChannelClosed(f"Session closed unexpectedly ({last_lines(self.buf)})")
            if time.monotonic() >= deadline:
                raise ExpectTimeout(f"Timed out after {timeout:.0f}s ({last_lines(self.buf)})")
            time.sleep(self.POLL)


# --------------------------------------------------------------------------
# One device session: jumphost -> device -> commands
# --------------------------------------------------------------------------

class DeviceSession:
    def __init__(self, job: Job, device: str, handshake_sem: threading.Semaphore,
                 on_stage=None):
        self.job = job
        self.device = device
        self.sem = handshake_sem
        self.on_stage = on_stage or (lambda stage: None)
        self.client = None
        self.sh: Shell | None = None
        self.jump_prompt = ""
        self.jump_re: re.Pattern | None = None
        self.prompt = ""
        self.prompt_re: re.Pattern | None = None
        self.changes_started = False

    # ---- jumphost ----
    def _open_jump_channel(self):
        if paramiko is None:
            raise SessionError("paramiko is not installed (pip install paramiko)", retryable=False)
        j = self.job
        client = paramiko.SSHClient()
        try:
            client.load_system_host_keys()
        except Exception:
            pass
        client.set_missing_host_key_policy(paramiko.WarningPolicy())
        self.client = client
        try:
            with self.sem:
                client.connect(hostname=j.jump_host, port=j.jump_port, username=j.jump_user,
                               password=j.jump_pw, look_for_keys=False, allow_agent=False,
                               timeout=20, banner_timeout=30, auth_timeout=30)
        except paramiko.AuthenticationException:
            raise SessionError("Jumphost rejected the username/password",
                               retryable=False, auth=True) from None
        except (paramiko.SSHException, OSError) as e:
            raise SessionError(f"Cannot connect to jumphost: {e}") from None
        try:
            client.get_transport().set_keepalive(30)
            return client.invoke_shell(term="vt100", width=511, height=200)
        except Exception as e:
            raise SessionError(f"Jumphost did not give a shell: {e}") from None

    def connect_jump(self) -> None:
        self.sh = Shell(self._open_jump_channel())
        # Prove the shell is ready, then learn its prompt so we can spot ssh failing back to it.
        self.sh.sendline("echo __RKS_$((20+22))__")
        try:
            self.sh.expect([re.compile(r"__RKS_42__")], 30)
            _, _, m = self.sh.expect([], 15, idle_patterns=[re.compile(r"[^\n]*\S[^\n]*\Z")],
                                     idle_secs=1.0)
        except SessionError as e:
            raise SessionError(f"Jumphost shell did not respond: {e}") from None
        self.jump_prompt = m.group(0).strip()
        self.jump_re = re.compile(re.escape(self.jump_prompt) + r"\s*\Z")

    # ---- device login ----
    def login_device(self) -> None:
        j = self.job
        # Switches: `ssh user@ip`, then the SSH password prompt.
        # APs:      `ssh ip`, then the AP's own username prompt, then its password prompt.
        target = (f"{j.dev_user}@{self.device}" if j.kind == SWITCH else self.device)
        opts = [j.ssh_opts.strip()] + ([j.switch_ssh_opts.strip()] if j.kind == SWITCH else [])
        cmd = " ".join(["ssh", *[o for o in opts if o], shlex.quote(target)])
        self.sh.sendline(cmd)
        device_prompt = SWITCH_PROMPT_RE if j.kind == SWITCH else AP_PROMPT_RE
        patterns = [SSH_FAIL_RE, CLOSED_RE, HOSTKEY_RE, PASSWORD_RE, LOGIN_RE,
                    self.jump_re, device_prompt]
        pw_sent = login_sent = 0
        seen = ""
        deadline = time.monotonic() + LOGIN_TIMEOUT
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SessionError(f"No device prompt after {LOGIN_TIMEOUT}s ({last_lines(seen)})")
            try:
                idx, text, m = self.sh.expect(patterns, remaining)
            except ExpectTimeout:
                raise SessionError(f"No device prompt after {LOGIN_TIMEOUT}s "
                                   f"({last_lines(seen + self.sh.buf)})") from None
            seen += text
            if idx == 0:
                msg, is_auth, retryable = ssh_error_message(m.group(0))
                if "negotiate" in m.group(0).lower():   # include what the device offered
                    rest = self.sh.buf.split("\n", 1)[0].strip()
                    msg += f" [ssh said: {m.group(0)}{rest}]"
                raise SessionError(msg, retryable=retryable, auth=is_auth)
            if idx == 1:
                raise SessionError("Device closed the connection during login")
            if idx == 2:
                self.sh.sendline("yes")
            elif idx == 3:
                pw_sent += 1
                if pw_sent > 2:
                    raise SessionError("Device kept asking for the password",
                                       retryable=False, auth=True)
                self.sh.sendline(j.dev_pw)
            elif idx == 4:
                login_sent += 1
                if login_sent > 2:
                    raise SessionError("Device kept asking for the username",
                                       retryable=False, auth=True)
                self.sh.sendline(j.dev_user)
            elif idx == 5:
                raise SessionError(f"ssh exited without reaching the device ({last_lines(seen, 3)})")
            else:
                self._after_login(m.group(0).strip())
                return

    def _after_login(self, prompt: str) -> None:
        if self.job.kind == AP:
            self.prompt, self.prompt_re = prompt, AP_PROMPT_RE
            return
        if prompt.endswith(">"):
            self.sh.sendline("enable")
            idx, _, m = self.sh.expect([PASSWORD_RE, SWITCH_PROMPT_RE], 20)
            if idx == 0:  # not expected, but some AAA setups ask: try the login password once
                self.sh.sendline(self.job.dev_pw)
                _, _, m = self.sh.expect([SWITCH_PROMPT_RE], 20)
            prompt = m.group(0).strip()
        if not prompt.endswith("#"):
            raise SessionError(f"Could not enter enable mode (prompt: {prompt})", retryable=False)
        self._set_switch_prompt(prompt)
        self.cmd("skip-page-display")

    def _set_switch_prompt(self, prompt: str) -> None:
        base = re.sub(r"(\([^)]*\))?[>#]$", "", prompt.strip())
        self.prompt = prompt.strip()
        self.prompt_re = re.compile(re.escape(base) + r"(\([^)\n]*\))?[>#] ?\Z")

    # ---- running commands ----
    def cmd(self, command: str, timeout: float | None = None) -> str:
        timeout = timeout or self.job.cmd_timeout
        self.sh.sendline(command)
        idle = [SWITCH_PROMPT_RE] if self.job.kind == SWITCH else []
        try:
            idx, text, m = self.sh.expect([self.prompt_re], timeout,
                                          idle_patterns=idle, idle_secs=5)
        except ExpectTimeout:
            raise SessionError(f"Timed out after {timeout:.0f}s waiting for '{command}'") from None
        except ChannelClosed as e:
            raise SessionError(f"Connection dropped during '{command}': {e}") from None
        if idx == 1:  # prompt changed (e.g. a `hostname` command) - follow it
            self._set_switch_prompt(m.group(0))
        return strip_echo(text, command)

    @staticmethod
    def _record(res: DeviceResult, label: str, output: str) -> int:
        res.outputs.append((label, output))
        errors = len(CLI_ERROR_RE.findall(output))
        res.cli_errors += errors
        return errors

    def _expect_disconnect(self, command: str, answer_yes: bool) -> str:
        """Send a reload/reboot and treat the connection dropping as success."""
        self.sh.sendline(command)
        transcript = ""
        patterns = [YES_NO_RE, self.jump_re, CLOSED_RE, self.prompt_re]
        while True:
            try:
                idx, text, _ = self.sh.expect(patterns, 60)
            except ChannelClosed:
                return transcript.strip() + "\n[session closed - device is restarting]"
            except ExpectTimeout:
                return transcript.strip() + "\n[no further response - assumed restarting]"
            if not transcript and text.lstrip().startswith(command):
                text = text.lstrip()[len(command):]
            if idx in (1, 3):   # don't keep the jumphost/device prompt in the transcript
                text = text[:text.rfind("\n") + 1]
            transcript += text
            if idx == 0:
                if not answer_yes:
                    raise SessionError(f"Unexpected confirmation prompt for '{command}'")
                self.sh.sendline("y")
            elif idx in (1, 2):
                return transcript.strip() + "\n[connection closed - device is restarting]"
            else:
                # rkscli prints OK + its prompt just before rebooting; an ICX that
                # returns to its prompt did not reload.
                if self.job.kind == AP:
                    return transcript.strip() + "\n[reboot accepted]"
                raise SessionError(f"Reload did not start: {last_lines(transcript, 3)}",
                                   retryable=False)

    # ---- per-type flows ----
    def execute(self, res: DeviceResult) -> None:
        self.on_stage("Connecting to jumphost")
        self.connect_jump()
        self.on_stage("Logging in")
        self.login_device()
        res.prompt = self.prompt
        if self.job.kind == SWITCH:
            self._run_switch(res)
        else:
            self._run_ap(res)

    def _run_switch(self, res: DeviceResult) -> None:
        j = self.job
        notes = []
        if j.exec_cmds:
            self.on_stage("Running commands")
            for c in j.exec_cmds:
                self._record(res, c, self.cmd(c))

        if j.config_cmds:
            self.on_stage("Applying config")
            self.changes_started = True
            self._record(res, "configure terminal", self.cmd("configure terminal"))
            failed = None
            for c in j.config_cmds:
                out = self.cmd(c)
                if self._record(res, f"(config) {c}", out):
                    failed = (c, out)
                    break
            self._record(res, "end", self.cmd("end"))
            if failed:
                res.status = "Config error - NOT saved"
                res.message = (f"'{failed[0]}' returned: {first_error_line(failed[1])}. "
                               "Remaining config skipped, no write memory, no reload.")
                return
            self.on_stage("Saving (write memory)")
            out = self.cmd("write memory", timeout=max(SAVE_TIMEOUT, j.cmd_timeout))
            if self._record(res, "write memory", out):
                res.status = "Save failed"
                res.message = f"write memory returned: {first_error_line(out)}. No reload."
                return
            notes.append("config applied and saved")

        if j.reload:
            self.on_stage("Reloading")
            self.changes_started = True
            res.outputs.append(("reload", self._expect_disconnect("reload", answer_yes=True)))
            notes.append("reload sent")

        self._finish(res, notes)

    def _run_ap(self, res: DeviceResult) -> None:
        notes = []
        self.on_stage("Running commands")
        for c in self.job.ap_cmds:
            first = c.split()[0].lower()
            if first in AP_CHANGE_WORDS:
                self.changes_started = True
            if first == "reboot":
                self.on_stage("Rebooting")
                res.outputs.append((c, self._expect_disconnect(c, answer_yes=True)))
                notes.append("reboot sent")
                break
            self._record(res, c, self.cmd(c))
        self._finish(res, notes)

    @staticmethod
    def _finish(res: DeviceResult, notes: list[str]) -> None:
        if res.cli_errors:
            res.status = "Done - CLI errors"
            notes.insert(0, f"{res.cli_errors} CLI error line(s), see Output sheet")
        else:
            res.status = "Success"
        res.message = "; ".join(notes)

    def close(self) -> None:
        for obj in (self.sh.chan if self.sh else None, self.client):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass


# --------------------------------------------------------------------------
# Runner: drives all devices in a thread pool, reports to the GUI via a queue
# --------------------------------------------------------------------------

class Runner(threading.Thread):
    def __init__(self, job: Job, events: queue.Queue, stop_event: threading.Event):
        super().__init__(daemon=True)
        self.job = job
        self.events = events
        self.stop_event = stop_event
        self.sem = threading.Semaphore(JUMP_HANDSHAKE_LIMIT)
        self.lock = threading.Lock()
        self.auth_failures = 0
        self.successes = 0
        self.logf = None

    def log(self, msg: str) -> None:
        line = f"{datetime.now():%H:%M:%S}  {msg}"
        with self.lock:
            if self.logf:
                self.logf.write(line + "\n")
                self.logf.flush()
        self.events.put(("log", line))

    def _status(self, res: DeviceResult, status: str | None = None) -> None:
        self.events.put(("status", res.device, status or res.status, res.attempts, res.message))

    def run(self) -> None:
        job = self.job
        stamp = f"{datetime.now():%Y-%m-%d_%H-%M}"
        run_dir = job.out_dir / stamp
        n = 2
        while run_dir.exists():   # a second run in the same minute gets "_2", "_3", ...
            run_dir = job.out_dir / f"{stamp}_{n}"
            n += 1
        try:
            run_dir.mkdir(parents=True)
            self.logf = open(run_dir / "run.log", "w", encoding="utf-8")
        except OSError as e:
            self.events.put(("finished", None, {}, f"Cannot create output folder: {e}"))
            return
        try:
            self._run(run_dir)
        except Exception as e:  # last-resort guard so the GUI never hangs
            self.log(f"Unexpected error: {e!r}")
            self.events.put(("finished", run_dir, {}, f"Unexpected error: {e}"))
        finally:
            with self.lock:
                self.logf.close()
                self.logf = None

    def _run(self, run_dir: Path) -> None:
        job = self.job
        self.log(f"Run started: {len(job.devices)} {KIND_LABEL[job.kind]} via "
                 f"{job.jump_user}@{job.jump_host}:{job.jump_port}, {job.workers} in parallel")

        # One jumphost login first, so a wrong password fails once instead of N times.
        self.log("Checking jumphost login...")
        pre = DeviceSession(job, "(preflight)", self.sem)
        try:
            pre.connect_jump()
            self.log(f"Jumphost OK (prompt: {pre.jump_prompt})")
        except SessionError as e:
            self.log(f"Jumphost check failed: {e}")
            self.events.put(("finished", run_dir, {},
                             f"Jumphost check failed: {e}\n\nNo devices were contacted."))
            return
        finally:
            pre.close()

        results: dict[str, DeviceResult] = {}
        with ThreadPoolExecutor(max_workers=job.workers) as pool:
            futures = {pool.submit(self.process_device, d): d for d in job.devices}
            for done, fut in enumerate(as_completed(futures), start=1):
                dev = futures[fut]
                try:
                    results[dev] = fut.result()
                except Exception as e:
                    results[dev] = DeviceResult(dev, job.kind, status="Failed",
                                                message=f"Internal error: {e!r}")
                self.events.put(("progress", done, len(job.devices)))

        ordered = [results[d] for d in job.devices]
        try:
            files = write_reports(run_dir, ordered, job)
            self.log("Saved: " + ", ".join(f.name for f in files))
        except Exception as e:
            self.log(f"Could not write reports: {e!r}")
        counts = Counter(r.status for r in ordered)
        self.log("Finished: " + ", ".join(f"{n} {s}" for s, n in counts.items()))
        self.events.put(("finished", run_dir, dict(counts), None))

    def _note_auth_failure(self) -> None:
        with self.lock:
            self.auth_failures += 1
            trip = (self.successes == 0 and self.auth_failures >= AUTH_FAIL_BREAKER
                    and not self.stop_event.is_set())
            if trip:
                self.stop_event.set()
        if trip:
            msg = (f"{self.auth_failures} devices rejected the login and none succeeded. "
                   "Stopping the run to avoid locking the account. Check the device "
                   "username/password.")
            self.log(msg)
            self.events.put(("alert", msg))

    def process_device(self, device: str) -> DeviceResult:
        job = self.job
        res = DeviceResult(device, job.kind)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if self.stop_event.is_set():
                if attempt == 1:
                    res.status, res.message = "Skipped", "Run was stopped before this device started"
                else:
                    res.message += "; retry skipped because the run was stopped"
                break
            res.attempts = attempt
            res.outputs, res.cli_errors, res.message = [], 0, ""
            res.started = f"{datetime.now():%Y-%m-%d %H:%M:%S}"
            t0 = time.monotonic()
            sess = DeviceSession(job, device, self.sem,
                                 on_stage=lambda stage: self._status(res, stage))
            try:
                sess.execute(res)
                res.duration = time.monotonic() - t0
                with self.lock:
                    self.successes += 1
                self.log(f"{device}: {res.status}" + (f" - {res.message}" if res.message else ""))
                break
            except Exception as e:
                res.duration = time.monotonic() - t0
                err = e if isinstance(e, SessionError) else SessionError(f"Unexpected error: {e!r}")
                res.status, res.message = "Failed", str(err)
                self.log(f"{device}: attempt {attempt} failed - {err}")
                if err.auth:
                    self._note_auth_failure()
                if sess.changes_started:
                    res.message += " - changes may be partly applied, so not retried"
                if attempt >= MAX_ATTEMPTS or not err.retryable or sess.changes_started:
                    break
                self._status(res, "Retrying")
                time.sleep(RETRY_DELAY)
            finally:
                sess.close()
        self._status(res)
        return res


# --------------------------------------------------------------------------
# Reports
# --------------------------------------------------------------------------

def _xl(value, limit=EXCEL_CELL_LIMIT):
    if not isinstance(value, str):
        return value
    value = ILLEGAL_CHARACTERS_RE.sub("", value)
    if len(value) > limit:
        value = value[:limit] + "\n...[truncated - full text in output.csv]"
    return value


def _xl_row(ws, values, wrap_cols=()):
    ws.append([_xl(v) for v in values])
    for col, cell in enumerate(ws[ws.max_row], start=1):
        if cell.data_type == "f":   # output like "=====" must stay text, not a formula
            cell.data_type = "s"
        if col in wrap_cols:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
        else:
            cell.alignment = Alignment(vertical="top")


def _status_fill(status: str):
    if status == "Success":
        color = "C6EFCE"
    elif status.startswith(("Failed", "Config error", "Save failed")):
        color = "FFC7CE"
    else:
        color = "FFEB9C"
    return PatternFill("solid", start_color=color, end_color=color)


def write_reports(run_dir: Path, results: list[DeviceResult], job: Job) -> list[Path]:
    files = []

    p = run_dir / "summary.csv"
    with open(p, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(SUMMARY_HEADERS)
        for r in results:
            w.writerow(r.summary_row())
    files.append(p)

    p = run_dir / "output.csv"
    with open(p, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Device", "Status", "Command", "Output"])
        for r in results:
            if not r.outputs:
                w.writerow([r.device, r.status, "", r.message])
            for c, out in r.outputs:
                w.writerow([r.device, r.status, c, out])
    files.append(p)

    if openpyxl is None:
        return files

    wb = openpyxl.Workbook()
    bold = Font(bold=True)
    head_fill = PatternFill("solid", start_color="D9D9D9", end_color="D9D9D9")

    ws = wb.active
    ws.title = "Summary"
    ws.append(SUMMARY_HEADERS)
    for r in results:
        _xl_row(ws, r.summary_row(), wrap_cols=(7,))
        ws.cell(ws.max_row, 3).fill = _status_fill(r.status)
    for col, width in enumerate([22, 14, 24, 9, 30, 10, 70, 20, 12], start=1):
        ws.column_dimensions[get_column_letter(col)].width = width

    ws2 = wb.create_sheet("Output")
    ws2.append(["Device", "Command", "Output"])
    for r in results:
        if not r.outputs:
            _xl_row(ws2, [r.device, "", f"[{r.status}] {r.message}"], wrap_cols=(3,))
        for c, out in r.outputs:
            _xl_row(ws2, [r.device, c, out], wrap_cols=(3,))
    for col, width in enumerate([22, 34, 130], start=1):
        ws2.column_dimensions[get_column_letter(col)].width = width

    for sheet in (ws, ws2):
        for cell in sheet[1]:
            cell.font, cell.fill = bold, head_fill
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions

    ws3 = wb.create_sheet("Run info")
    info = [("Run time", f"{datetime.now():%Y-%m-%d %H:%M:%S}"),
            ("Target", KIND_LABEL[job.kind]),
            ("Devices", len(job.devices)),
            ("Jumphost", f"{job.jump_user}@{job.jump_host}:{job.jump_port}"),
            ("Device user", job.dev_user)]
    if job.kind == SWITCH:
        info += [("Exec commands", "\n".join(job.exec_cmds)),
                 ("Config commands", "\n".join(job.config_cmds)),
                 ("Reload after save", "Yes" if job.reload else "No")]
    else:
        info += [("AP commands", "\n".join(job.ap_cmds))]
    for k, v in info:
        _xl_row(ws3, [k, v], wrap_cols=(2,))
        ws3.cell(ws3.max_row, 1).font = bold
    ws3.column_dimensions["A"].width = 20
    ws3.column_dimensions["B"].width = 90

    p = run_dir / "results.xlsx"
    wb.save(p)
    files.insert(0, p)
    return files


# --------------------------------------------------------------------------
# Settings persistence (no passwords, ever)
# --------------------------------------------------------------------------

def load_settings() -> dict:
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_settings(data: dict) -> None:
    try:
        SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

def choose_kind(root: tk.Tk, default: str) -> str | None:
    """Start-up dialog: switches or APs?"""
    dlg = tk.Toplevel(root)
    dlg.title(APP_NAME)
    dlg.resizable(False, False)
    choice = {"kind": None}

    def pick(kind):
        choice["kind"] = kind
        dlg.destroy()

    frame = ttk.Frame(dlg, padding=24)
    frame.pack()
    ttk.Label(frame, text="What do you want to run commands on?",
              font=("TkDefaultFont", 15, "bold")).pack(pady=(0, 16))
    row = ttk.Frame(frame)
    row.pack()
    for kind in (SWITCH, AP):
        b = ttk.Button(row, text=KIND_LABEL[kind], width=18, command=lambda k=kind: pick(k))
        b.pack(side="left", padx=8, ipady=10)
        if kind == default:
            b.focus_set()
    ttk.Label(frame, text="You can switch later from the top of the main window.",
              foreground="gray").pack(pady=(14, 0))
    dlg.bind("<Return>", lambda e: pick(default))
    dlg.bind("<Escape>", lambda e: dlg.destroy())
    dlg.update_idletasks()
    x = (dlg.winfo_screenwidth() - dlg.winfo_reqwidth()) // 2
    y = (dlg.winfo_screenheight() - dlg.winfo_reqheight()) // 3
    dlg.geometry(f"+{x}+{y}")
    dlg.lift()
    dlg.focus_force()
    dlg.grab_set()
    root.wait_window(dlg)
    return choice["kind"]


class App:
    TAGS = {"ok": "#1a7f37", "fail": "#c62828", "warn": "#b26a00", "run": "#1f5fbf"}

    def __init__(self, root: tk.Tk, kind: str):
        self.root = root
        s = self.settings = load_settings()
        root.title(APP_NAME)
        root.minsize(980, 700)

        self.events: queue.Queue = queue.Queue()
        self.runner: Runner | None = None
        self.stop_event: threading.Event | None = None
        self.last_run_dir: Path | None = None

        self.kind = tk.StringVar(value=kind)
        self.jump_host = tk.StringVar(value=s.get("jump_host", ""))
        self.jump_port = tk.StringVar(value=str(s.get("jump_port", 22)))
        self.jump_user = tk.StringVar(value=s.get("jump_user", ""))
        self.jump_pw = tk.StringVar()
        self.sw_user = tk.StringVar(value=s.get("sw_user", ""))
        self.sw_pw = tk.StringVar()
        self.ap_user = tk.StringVar(value=s.get("ap_user", ""))
        self.ap_pw = tk.StringVar()
        self.sw_list = tk.StringVar(value=s.get("sw_list", ""))
        self.ap_list = tk.StringVar(value=s.get("ap_list", ""))
        self.reload_var = tk.BooleanVar(value=False)      # deliberately never remembered
        self.workers = tk.StringVar(value=str(s.get("workers", 10)))
        self.timeout = tk.StringVar(value=str(s.get("timeout", 60)))
        self.ssh_opts = tk.StringVar(value=s.get("ssh_opts", DEFAULT_SSH_OPTS))
        self.sw_ssh_opts = tk.StringVar(value=s.get("sw_ssh_opts", DEFAULT_SWITCH_SSH_OPTS))
        self.out_dir = tk.StringVar(value=s.get("out_dir", str(DEFAULT_OUTPUT_DIR)))
        self.count_text = tk.StringVar()
        self.progress_text = tk.StringVar(value="Not started")

        self._build()
        for var in (self.sw_list, self.ap_list):
            var.trace_add("write", lambda *a: self._update_count())
        self._apply_kind()
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.after(100, self._poll)

    # ---------- layout ----------
    def _build(self) -> None:
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=10, pady=10)
        setup = ttk.Frame(self.nb, padding=10)
        results = ttk.Frame(self.nb, padding=10)
        self.nb.add(setup, text="  Setup  ")
        self.nb.add(results, text="  Results  ")
        self.results_tab = results
        self._build_setup(setup)
        self._build_results(results)

    def _field(self, parent, row, label, var, show=None, width=28):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
        e = ttk.Entry(parent, textvariable=var, width=width, show=show or "")
        e.grid(row=row, column=1, sticky="ew", pady=2)
        parent.columnconfigure(1, weight=1)
        return e

    def _build_setup(self, f: ttk.Frame) -> None:
        f.columnconfigure(0, weight=1)

        # Target
        top = ttk.Frame(f)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(top, text="Target:", font=("TkDefaultFont", 13, "bold")).pack(side="left")
        for k in (SWITCH, AP):
            ttk.Radiobutton(top, text=KIND_LABEL[k], value=k, variable=self.kind,
                            command=self._apply_kind).pack(side="left", padx=10)

        # Credentials
        creds = ttk.Frame(f)
        creds.grid(row=1, column=0, sticky="ew")
        creds.columnconfigure((0, 1), weight=1, uniform="c")
        jf = ttk.LabelFrame(creds, text="Jumphost (SSH)", padding=8)
        jf.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        self._field(jf, 0, "Host", self.jump_host)
        self._field(jf, 1, "Port", self.jump_port, width=8)
        self._field(jf, 2, "Username", self.jump_user)
        self._field(jf, 3, "Password", self.jump_pw, show="•")

        self.login_box = ttk.LabelFrame(creds, text="Device login", padding=8)
        self.login_box.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        self.login_box.columnconfigure(0, weight=1)
        self.sw_login = ttk.Frame(self.login_box)
        self._field(self.sw_login, 0, "Username", self.sw_user)
        self._field(self.sw_login, 1, "Password", self.sw_pw, show="•")
        ttk.Label(self.sw_login, text="Enable mode is entered automatically (no password).",
                  foreground="gray").grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.ap_login = ttk.Frame(self.login_box)
        self._field(self.ap_login, 0, "Username", self.ap_user)
        self._field(self.ap_login, 1, "Password", self.ap_pw, show="•")
        ttk.Label(self.ap_login, text="SmartZone AP admin login (rkscli).",
                  foreground="gray").grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))

        # Device list
        df = ttk.LabelFrame(f, text="Device list - plain text file, one IP or hostname per line",
                            padding=8)
        df.grid(row=2, column=0, sticky="ew", pady=8)
        df.columnconfigure(0, weight=1)
        self.list_entry = ttk.Entry(df)
        self.list_entry.grid(row=0, column=0, sticky="ew")
        ttk.Button(df, text="Browse...", command=self._browse_list).grid(row=0, column=1, padx=6)
        ttk.Label(df, textvariable=self.count_text, width=22).grid(row=0, column=2, sticky="w")

        # Commands (one panel per target, stacked in the same cell)
        cmds = ttk.Frame(f)
        cmds.grid(row=3, column=0, sticky="nsew")
        cmds.columnconfigure(0, weight=1)
        cmds.rowconfigure(0, weight=1)
        f.rowconfigure(3, weight=1)

        self.sw_cmd_frame = ttk.LabelFrame(cmds, text="Switch commands (one per line)", padding=8)
        self.sw_cmd_frame.columnconfigure((0, 1), weight=1, uniform="t")
        self.sw_cmd_frame.rowconfigure(1, weight=1)
        ttk.Label(self.sw_cmd_frame, text="Show / exec commands (run first, enable mode)"
                  ).grid(row=0, column=0, sticky="w")
        ttk.Label(self.sw_cmd_frame, text="Config commands (configure terminal → end → write memory)"
                  ).grid(row=0, column=1, sticky="w", padx=(8, 0))
        self.sw_exec_txt = self._text(self.sw_cmd_frame, self.settings.get(
            "sw_exec", "show version\nshow interfaces brief"))
        self.sw_exec_txt.grid(row=1, column=0, sticky="nsew")
        self.sw_cfg_txt = self._text(self.sw_cmd_frame, self.settings.get("sw_cfg", ""))
        self.sw_cfg_txt.grid(row=1, column=1, sticky="nsew", padx=(8, 0))
        ttk.Checkbutton(self.sw_cmd_frame, text="Reload switches after saving (asks you to confirm)",
                        variable=self.reload_var).grid(row=2, column=0, columnspan=2,
                                                       sticky="w", pady=(6, 0))
        ttk.Label(self.sw_cmd_frame, foreground="gray", text=(
            "If any config line errors on a switch, its remaining config is skipped and nothing "
            "is saved or reloaded on that switch.")).grid(row=3, column=0, columnspan=2, sticky="w")

        self.ap_cmd_frame = ttk.LabelFrame(cmds, text="AP commands - rkscli (one per line)",
                                           padding=8)
        self.ap_cmd_frame.columnconfigure(0, weight=1)
        self.ap_cmd_frame.rowconfigure(0, weight=1)
        self.ap_txt = self._text(self.ap_cmd_frame, self.settings.get(
            "ap_cmds", "get version\nget boarddata"))
        self.ap_txt.grid(row=0, column=0, sticky="nsew")
        ttk.Label(self.ap_cmd_frame, foreground="gray", text=(
            "Lines starting with set / reboot / factory / fw / del count as changes and need "
            "confirmation. 'reboot' must be the last line.")).grid(row=1, column=0, sticky="w",
                                                                  pady=(6, 0))
        for frame in (self.sw_cmd_frame, self.ap_cmd_frame):
            frame.grid(row=0, column=0, sticky="nsew")

        # Options - collapsible; a one-line summary shows while it's closed
        opt = ttk.Frame(f)
        opt.grid(row=4, column=0, sticky="ew", pady=8)
        opt.columnconfigure(1, weight=1)
        self.opts_open = bool(self.settings.get("options_open", False))
        self.opts_btn = ttk.Button(opt, style="Toolbutton", command=self._toggle_options)
        self.opts_btn.grid(row=0, column=0, sticky="w")
        self.opts_summary = tk.StringVar()
        self.opts_summary_lbl = ttk.Label(opt, textvariable=self.opts_summary, foreground="gray")
        self.opts_summary_lbl.grid(row=0, column=1, sticky="w", padx=8)
        of = ttk.Frame(opt, padding=(18, 6, 0, 0))
        of.grid(row=1, column=0, columnspan=2, sticky="ew")
        self.opts_frame = of
        of.columnconfigure(5, weight=1)
        for var in (self.workers, self.timeout, self.out_dir):
            var.trace_add("write", lambda *a: self._update_opts_summary())
        ttk.Label(of, text="Parallel sessions").grid(row=0, column=0, sticky="w")
        ttk.Spinbox(of, from_=1, to=30, textvariable=self.workers, width=5
                    ).grid(row=0, column=1, sticky="w", padx=(6, 18))
        ttk.Label(of, text="Command timeout (s)").grid(row=0, column=2, sticky="w")
        ttk.Spinbox(of, from_=5, to=1800, increment=5, textvariable=self.timeout, width=6
                    ).grid(row=0, column=3, sticky="w", padx=(6, 18))
        ttk.Label(of, text="Extra SSH options (jumphost → device)").grid(row=1, column=0,
                                                                         columnspan=2, sticky="w",
                                                                         pady=(6, 0))
        ttk.Entry(of, textvariable=self.ssh_opts).grid(row=1, column=2, columnspan=4, sticky="ew",
                                                      pady=(6, 0))
        # Shown only when the target is switches (see _apply_kind).
        self.sw_ssh_widgets = []
        w = ttk.Label(of, text="Switch-only SSH options")
        w.grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.sw_ssh_widgets.append(w)
        w = ttk.Entry(of, textvariable=self.sw_ssh_opts)
        w.grid(row=2, column=2, columnspan=4, sticky="ew", pady=(6, 0))
        self.sw_ssh_widgets.append(w)
        w = ttk.Button(of, text="Default",
                       command=lambda: self.sw_ssh_opts.set(DEFAULT_SWITCH_SSH_OPTS))
        w.grid(row=2, column=6, padx=(6, 0), pady=(6, 0))
        self.sw_ssh_widgets.append(w)
        ttk.Label(of, text="Output folder").grid(row=3, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(of, textvariable=self.out_dir).grid(row=3, column=2, columnspan=4, sticky="ew",
                                                     pady=(6, 0))
        ttk.Button(of, text="Browse...", command=self._browse_out).grid(row=3, column=6,
                                                                       padx=(6, 0), pady=(6, 0))
        self._render_options()

        bar = ttk.Frame(f)
        bar.grid(row=5, column=0, sticky="ew")
        self.run_btn = ttk.Button(bar, text="Run", command=self._on_run)
        self.run_btn.pack(side="right", ipadx=20, ipady=4)

    def _build_results(self, f: ttk.Frame) -> None:
        f.columnconfigure(0, weight=1)
        f.rowconfigure(1, weight=1)

        bar = ttk.Frame(f)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        bar.columnconfigure(1, weight=1)
        ttk.Label(bar, textvariable=self.progress_text, width=34).grid(row=0, column=0, sticky="w")
        self.progress = ttk.Progressbar(bar, mode="determinate")
        self.progress.grid(row=0, column=1, sticky="ew", padx=8)
        self.stop_btn = ttk.Button(bar, text="Stop", command=self._on_stop, state="disabled")
        self.stop_btn.grid(row=0, column=2, padx=4)
        self.open_btn = ttk.Button(bar, text="Open output folder", command=self._open_output,
                                   state="disabled")
        self.open_btn.grid(row=0, column=3, padx=4)

        pane = ttk.PanedWindow(f, orient="vertical")
        pane.grid(row=1, column=0, sticky="nsew")

        tree_frame = ttk.Frame(pane)
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        cols = ("device", "status", "attempt", "message")
        self.tree = ttk.Treeview(tree_frame, columns=cols, show="headings", height=14)
        for col, text, width, stretch in (("device", "Device", 170, False),
                                          ("status", "Status", 190, False),
                                          ("attempt", "Try", 50, False),
                                          ("message", "Message", 500, True)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, stretch=stretch, anchor="w")
        for tag, color in self.TAGS.items():
            self.tree.tag_configure(tag, foreground=color)
        sb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        pane.add(tree_frame, weight=3)

        log_frame = ttk.LabelFrame(pane, text="Log", padding=4)
        self.log_txt = scrolledtext.ScrolledText(log_frame, height=8, wrap="word",
                                                 font=(MONO_FONT, 11), state="disabled")
        self.log_txt.pack(fill="both", expand=True)
        pane.add(log_frame, weight=1)

    def _text(self, parent, initial: str):
        t = scrolledtext.ScrolledText(parent, height=9, width=40, wrap="none", undo=True,
                                      font=(MONO_FONT, 12))
        t.insert("1.0", initial)
        return t

    # ---------- small UI actions ----------
    def _list_var(self) -> tk.StringVar:
        return self.sw_list if self.kind.get() == SWITCH else self.ap_list

    def _toggle_options(self) -> None:
        self.opts_open = not self.opts_open
        self._render_options()

    def _render_options(self) -> None:
        self.opts_btn.configure(text=("▾ Options" if self.opts_open else "▸ Options"))
        if self.opts_open:
            self.opts_frame.grid()
            self.opts_summary_lbl.grid_remove()
        else:
            self.opts_frame.grid_remove()
            self.opts_summary_lbl.grid()
        self._update_opts_summary()

    def _update_opts_summary(self) -> None:
        out = Path(self.out_dir.get().strip() or DEFAULT_OUTPUT_DIR).name
        self.opts_summary.set(f"{self.workers.get()} parallel · {self.timeout.get()}s timeout · "
                              f"saves to '{out}'")

    def _apply_kind(self) -> None:
        is_sw = self.kind.get() == SWITCH
        self.login_box.configure(text="Switch login" if is_sw else "AP login")
        (self.ap_login if is_sw else self.sw_login).grid_remove()
        (self.sw_login if is_sw else self.ap_login).grid(row=0, column=0, sticky="nsew")
        (self.sw_cmd_frame if is_sw else self.ap_cmd_frame).tkraise()
        for w in self.sw_ssh_widgets:
            w.grid() if is_sw else w.grid_remove()   # grid() restores the saved position
        self.list_entry.configure(textvariable=self._list_var())
        self._update_count()

    def _update_count(self) -> None:
        path = self._list_var().get().strip()
        if not path:
            self.count_text.set("no file chosen")
            return
        try:
            devices, bad = parse_device_file(Path(path).expanduser())
            text = f"{len(devices)} device(s)"
            if bad:
                text += f", {len(bad)} bad line(s)"
            self.count_text.set(text)
        except OSError:
            self.count_text.set("file not found")

    def _browse_list(self) -> None:
        p = filedialog.askopenfilename(title="Choose device list",
                                       filetypes=[("Text files", "*.txt"), ("All files", "*")])
        if p:
            self._list_var().set(p)

    def _browse_out(self) -> None:
        p = filedialog.askdirectory(title="Choose output folder", mustexist=False)
        if p:
            self.out_dir.set(p)

    def _open_output(self) -> None:
        if self.last_run_dir and self.last_run_dir.exists():
            opener = "open" if sys.platform == "darwin" else (
                "explorer" if sys.platform.startswith("win") else "xdg-open")
            subprocess.run([opener, str(self.last_run_dir)], check=False)

    def _log(self, line: str) -> None:
        self.log_txt.configure(state="normal")
        self.log_txt.insert("end", line + "\n")
        self.log_txt.see("end")
        self.log_txt.configure(state="disabled")

    @staticmethod
    def _tag(status: str) -> str:
        if status == "Success":
            return "ok"
        if status.startswith(("Failed", "Config error", "Save failed")):
            return "fail"
        if status in ("Queued",):
            return ""
        if status.startswith(("Done", "Skipped", "Retrying")):
            return "warn"
        return "run"

    # ---------- run ----------
    def _build_job(self) -> Job | None:
        def err(msg):
            messagebox.showerror(APP_NAME, msg, parent=self.root)
            return None

        if paramiko is None:
            return err("The 'paramiko' package is missing.\n\nInstall it with:\n"
                       "python3 -m pip install paramiko openpyxl")
        kind = self.kind.get()
        is_sw = kind == SWITCH

        jump_host = self.jump_host.get().strip()
        jump_user = self.jump_user.get().strip()
        jump_pw = self.jump_pw.get()
        try:
            port = int(self.jump_port.get())
            assert 1 <= port <= 65535
        except Exception:
            return err("Jumphost port must be a number between 1 and 65535.")
        if not (jump_host and jump_user and jump_pw):
            return err("Fill in the jumphost host, username and password.")

        dev_user = (self.sw_user if is_sw else self.ap_user).get().strip()
        dev_pw = (self.sw_pw if is_sw else self.ap_pw).get()
        if not (dev_user and dev_pw):
            return err(f"Fill in the {'switch' if is_sw else 'AP'} username and password.")

        list_path = self._list_var().get().strip()
        if not list_path:
            return err("Choose a device list file.")
        try:
            devices, bad = parse_device_file(Path(list_path).expanduser())
        except OSError as e:
            return err(f"Cannot read the device list:\n{e}")
        if bad:
            return err("These lines in the device list are not valid IPs/hostnames:\n\n"
                       + "\n".join(bad[:15]))
        if not devices:
            return err("The device list is empty.")

        try:
            workers = int(self.workers.get())
            timeout = int(self.timeout.get())
            assert 1 <= workers <= 30 and 5 <= timeout <= 1800
        except Exception:
            return err("Parallel sessions must be 1-30 and command timeout 5-1800 seconds.")

        job = Job(kind=kind, devices=devices, jump_host=jump_host, jump_port=port,
                  jump_user=jump_user, jump_pw=jump_pw, dev_user=dev_user, dev_pw=dev_pw,
                  workers=min(workers, len(devices)), cmd_timeout=timeout,
                  ssh_opts=self.ssh_opts.get().strip(),
                  switch_ssh_opts=self.sw_ssh_opts.get().strip(),
                  out_dir=Path(self.out_dir.get().strip() or DEFAULT_OUTPUT_DIR).expanduser())

        if is_sw:
            job.exec_cmds = parse_command_lines(self.sw_exec_txt.get("1.0", "end"))
            job.config_cmds = [c for c in parse_command_lines(self.sw_cfg_txt.get("1.0", "end"))
                               if not CONF_T_RE.match(c) and not WRITE_MEM_RE.match(c)]
            job.reload = self.reload_var.get()
            for c in job.exec_cmds + job.config_cmds:
                if c.lower().startswith("reload"):
                    return err(f"Remove '{c}' from the command boxes and tick "
                               "'Reload switches after saving' instead.")
            if not (job.exec_cmds or job.config_cmds or job.reload):
                return err("Enter at least one switch command.")
        else:
            job.ap_cmds = parse_command_lines(self.ap_txt.get("1.0", "end"))
            if not job.ap_cmds:
                return err("Enter at least one AP command.")
            reboots = [i for i, c in enumerate(job.ap_cmds) if c.split()[0].lower() == "reboot"]
            if reboots and reboots != [len(job.ap_cmds) - 1]:
                return err("'reboot' can only appear once, as the last AP command.")
        return job

    def _confirm(self, job: Job) -> bool:
        def block(title, cmds):
            shown = "\n".join(f"    {c}" for c in cmds[:15])
            more = f"\n    ... and {len(cmds) - 15} more" if len(cmds) > 15 else ""
            return f"{title} ({len(cmds)}):\n{shown}{more}\n\n"

        msg = (f"Target: {len(job.devices)} {KIND_LABEL[job.kind]}\n"
               f"Jumphost: {job.jump_user}@{job.jump_host}\n"
               f"Parallel sessions: {job.workers}\n\n")
        changes = False
        if job.kind == SWITCH:
            if job.exec_cmds:
                msg += block("Show / exec commands", job.exec_cmds)
            if job.config_cmds:
                changes = True
                msg += block("CONFIG CHANGES - applied, then saved with 'write memory'",
                             job.config_cmds)
            if job.reload:
                changes = True
                msg += "SWITCHES WILL RELOAD after saving.\n\n"
        else:
            changed = [c for c in job.ap_cmds if c.split()[0].lower() in AP_CHANGE_WORDS]
            changes = bool(changed)
            msg += block("AP commands", job.ap_cmds)
            if changed:
                msg += block("These lines CHANGE the APs", changed)

        msg += "Proceed?"
        ok = messagebox.askyesno(f"{APP_NAME} - confirm", msg,
                                 icon="warning" if changes else "question",
                                 default="no" if changes else "yes", parent=self.root)
        if not ok:
            return False
        if job.kind == SWITCH and job.reload:
            typed = simpledialog.askstring(
                f"{APP_NAME} - confirm reload",
                f"{len(job.devices)} switches will reload.\n\nType RELOAD to confirm:",
                parent=self.root)
            if (typed or "").strip() != "RELOAD":
                messagebox.showinfo(APP_NAME, "Reload not confirmed. Nothing was run.",
                                    parent=self.root)
                return False
        return True

    def _save_settings(self) -> None:
        save_settings({
            "kind": self.kind.get(),
            "jump_host": self.jump_host.get().strip(),
            "jump_port": self.jump_port.get().strip(),
            "jump_user": self.jump_user.get().strip(),
            "sw_user": self.sw_user.get().strip(),
            "ap_user": self.ap_user.get().strip(),
            "sw_list": self.sw_list.get().strip(),
            "ap_list": self.ap_list.get().strip(),
            "workers": self.workers.get(),
            "timeout": self.timeout.get(),
            "ssh_opts": self.ssh_opts.get(),
            "sw_ssh_opts": self.sw_ssh_opts.get(),
            "options_open": self.opts_open,
            "out_dir": self.out_dir.get().strip(),
            "sw_exec": self.sw_exec_txt.get("1.0", "end-1c"),
            "sw_cfg": self.sw_cfg_txt.get("1.0", "end-1c"),
            "ap_cmds": self.ap_txt.get("1.0", "end-1c"),
        })

    def _on_run(self) -> None:
        if self.runner and self.runner.is_alive():
            return
        job = self._build_job()
        if not job or not self._confirm(job):
            return
        self._save_settings()

        self.tree.delete(*self.tree.get_children())
        for d in job.devices:
            self.tree.insert("", "end", iid=d, values=(d, "Queued", 0, ""))
        self.progress.configure(maximum=len(job.devices), value=0)
        self.progress_text.set(f"0 / {len(job.devices)} done")
        self.log_txt.configure(state="normal")
        self.log_txt.delete("1.0", "end")
        self.log_txt.configure(state="disabled")

        self.stop_event = threading.Event()
        self.runner = Runner(job, self.events, self.stop_event)
        self.runner.start()
        self.run_btn.state(["disabled"])
        self.stop_btn.state(["!disabled"])
        self.open_btn.state(["disabled"])
        self.nb.select(self.results_tab)

    def _on_stop(self) -> None:
        if self.stop_event and not self.stop_event.is_set():
            self.stop_event.set()
            self.stop_btn.state(["disabled"])
            self._log("Stop requested: devices already running will finish; "
                      "queued devices are skipped.")

    def _on_finished(self, run_dir, counts: dict, fatal: str | None) -> None:
        self.run_btn.state(["!disabled"])
        self.stop_btn.state(["disabled"])
        if run_dir:
            self.last_run_dir = Path(run_dir)
            self.open_btn.state(["!disabled"])
        if fatal:
            self.progress_text.set("Stopped - see log")
            messagebox.showerror(APP_NAME, fatal, parent=self.root)
            return
        summary = ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
        self.progress_text.set("Finished")
        where = f"\n\nResults saved to:\n{run_dir}"
        if openpyxl is None:
            where += "\n\n(openpyxl is not installed, so only CSV files were written.)"
        messagebox.showinfo(APP_NAME, f"Run finished: {summary}{where}", parent=self.root)

    def _poll(self) -> None:
        try:
            while True:
                ev = self.events.get_nowait()
                kind = ev[0]
                if kind == "log":
                    self._log(ev[1])
                elif kind == "status":
                    _, dev, status, attempt, msg = ev
                    if self.tree.exists(dev):
                        self.tree.item(dev, values=(dev, status, attempt, msg),
                                       tags=(self._tag(status),))
                elif kind == "progress":
                    done, total = ev[1], ev[2]
                    self.progress.configure(value=done)
                    self.progress_text.set(f"{done} / {total} done")
                elif kind == "alert":
                    messagebox.showwarning(APP_NAME, ev[1], parent=self.root)
                elif kind == "finished":
                    self._on_finished(*ev[1:])
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _on_close(self) -> None:
        if self.runner and self.runner.is_alive():
            if not messagebox.askyesno(APP_NAME, "A run is still in progress. Quit anyway?\n\n"
                                       "Devices mid-session will be disconnected.",
                                       icon="warning", default="no", parent=self.root):
                return
            self.stop_event.set()
        self._save_settings()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    root.withdraw()
    kind = choose_kind(root, load_settings().get("kind", SWITCH))
    if kind is None:
        root.destroy()
        return
    App(root, kind)
    root.deiconify()
    root.geometry("1100x820")
    root.mainloop()


if __name__ == "__main__":
    main()
