"""Disposable headless capture for a locked macOS screen (ironerumi fork).

While the Mac screen is locked, Chrome paints nothing: Page.captureScreenshot on the
headed automation browser times out and MHTML capture hangs the daemon. Chrome started
with --headless=new renders without a display, so locked_capture() starts a throwaway
one per call - the automation config's `binary=`, a free loopback port and a fresh
temporary profile (logged out: no identity, cookies or extensions) - captures the
page, and always closes the browser, kills its process group and deletes the profile.
It never touches the persistent automation browsers or the daemon. Pages that need
a login cannot be captured this way; read them through the AX tree or DOM instead.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from websockets.sync.client import connect

from . import _ipc as ipc
from . import automation_browser


def screen_locked() -> bool:
    """True when macOS reports the console session's screen as locked."""
    if sys.platform != "darwin":
        return False
    try:
        out = subprocess.run(["ioreg", "-n", "Root", "-d1"], capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return '"CGSSessionScreenIsLocked"=Yes' in out


def locked_capture(url, path=None, mhtml_path=None, timeout=30.0, width=1280, height=800):
    """Capture `url` in a disposable logged-out headless Chrome; works while the screen is locked.

    Writes a `width`x`height` viewport PNG to `path`
    (and MHTML to `mhtml_path` when given) and returns
    {"png": path, "mhtml": mhtml_path}. For public, local and dev pages only: the
    browser has no cookies, so a page behind a login captures its login wall."""
    path = path or str(ipc._TMP / "locked-shot.png")
    binary = _binary()
    deadline = time.monotonic() + timeout
    port = _free_port()
    profile = tempfile.mkdtemp(prefix="bh-locked-capture-")
    proc = ws = None
    try:
        proc = subprocess.Popen(
            [binary, "--headless=new", f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
             "--no-first-run", "--no-default-browser-check",
             "--use-mock-keychain", "about:blank"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        ws = connect(_browser_ws(proc, port, deadline), max_size=None, proxy=None,
                     open_timeout=_remaining(deadline))
        cdp = _CDP(ws, deadline)
        target = cdp.call("Target.createTarget", url="about:blank")["targetId"]
        sid = cdp.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
        cdp.call("Emulation.setDeviceMetricsOverride", sid, width=width, height=height, deviceScaleFactor=1, mobile=False)
        cdp.call("Page.enable", sid)
        cdp.call("Page.setLifecycleEventsEnabled", sid, enabled=True)
        nav = cdp.call("Page.navigate", sid, url=url)
        if nav.get("errorText"):
            raise RuntimeError(f"locked_capture: navigating to {url} failed: {nav['errorText']}")
        cdp.wait_event("Page.lifecycleEvent", sid, name="load", loaderId=nav["loaderId"])
        png = cdp.call("Page.captureScreenshot", sid, format="png")["data"]
        Path(path).write_bytes(base64.b64decode(png))
        if mhtml_path:
            Path(mhtml_path).write_text(cdp.call("Page.captureSnapshot", sid, format="mhtml")["data"])
        return {"png": path, "mhtml": mhtml_path}
    finally:
        _dispose(ws, proc, profile)


def _binary():
    config = automation_browser.CONFIG
    binary = automation_browser.read_config(config).get("binary", "") if config.is_file() else ""
    if not binary:
        raise RuntimeError(f"locked_capture: no binary= in {config}; re-run dotfiles scripts/setup-automation-browser.sh")
    return binary


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("locked_capture timed out")
    return left


def _browser_ws(proc, port, deadline):
    """Browser WebSocket URL from /json/version once headless Chrome's DevTools is listening."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while True:
        if proc.poll() is not None:
            raise RuntimeError(f"locked_capture: headless Chrome exited with code {proc.returncode} before DevTools opened")
        try:
            with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=1) as r:
                return json.load(r)["webSocketDebuggerUrl"]
        except OSError:
            pass
        _remaining(deadline)
        time.sleep(0.05)


class _CDP:
    """Minimal synchronous CDP client over one browser WebSocket."""

    def __init__(self, ws, deadline):
        self.ws, self.deadline, self.next_id, self.events = ws, deadline, 0, []

    def _recv(self):
        return json.loads(self.ws.recv(timeout=_remaining(self.deadline)))

    def call(self, method, session_id=None, **params):
        self.next_id += 1
        msg = {"id": self.next_id, "method": method, "params": params}
        if session_id:
            msg["sessionId"] = session_id
        self.ws.send(json.dumps(msg))
        while True:
            m = self._recv()
            if m.get("id") == self.next_id:
                if "error" in m:
                    raise RuntimeError(f"locked_capture: {method} failed: {m['error'].get('message')}")
                return m.get("result", {})
            if "method" in m:
                self.events.append(m)

    def wait_event(self, method, session_id, **params):
        while True:
            for m in self.events:
                if (m["method"] == method and m.get("sessionId") == session_id
                        and all(m.get("params", {}).get(k) == v for k, v in params.items())):
                    self.events.remove(m)
                    return m
            m = self._recv()
            if "method" in m:
                self.events.append(m)


def _dispose(ws, proc, profile):
    """Browser.close, then SIGKILL the whole process group, then delete the profile.

    The group is killed before the leader is reaped, so its id cannot have been reused."""
    try:
        if ws is not None:
            try:
                ws.send(json.dumps({"id": 0, "method": "Browser.close"}))
                ws.recv(timeout=2)  # the reply, or the connection closing as Chrome exits
            except Exception:
                pass
            ws.close()
    finally:
        try:
            if proc is not None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=10)
        finally:
            shutil.rmtree(profile, ignore_errors=True)
