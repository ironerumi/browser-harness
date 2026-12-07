import json
import os
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

import pytest

from browser_harness import automation_browser, helpers
from browser_harness import locked_capture as lc

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="

# A fake Chrome: records its argv and the pid of a helper child it spawns, writes
# DevToolsActivePort into --user-data-dir, and answers CDP on --remote-debugging-port.
# It ignores Browser.close, so only the process-group kill can end it.
FAKE_CHROME = """
import json, os, subprocess, sys
from websockets.sync.server import serve

args = dict(a[2:].split("=", 1) for a in sys.argv[1:] if a.startswith("--") and "=" in a)
helper = subprocess.Popen(["sleep", "60"])
with open(os.environ["FAKE_CHROME_LOG"], "w") as f:
    json.dump({"argv": sys.argv[1:], "pid": os.getpid(), "helper": helper.pid}, f)

def handle(ws):
    for raw in ws:
        m = json.loads(raw)
        method, sid, result = m["method"], m.get("sessionId"), {}
        if method == "Target.createTarget":
            result = {"targetId": "T"}
        elif method == "Target.attachToTarget":
            result = {"sessionId": "S"}
        elif method == "Page.setLifecycleEventsEnabled":
            ws.send(json.dumps({"method": "Page.loadEventFired", "params": {}, "sessionId": sid}))
            ws.send(json.dumps({"method": "Page.lifecycleEvent", "params": {"name": "load", "loaderId": "initial"}, "sessionId": sid}))
        elif method == "Page.navigate":
            if os.environ.get("FAKE_CHROME_NAV_ERROR"):
                result = {"frameId": "F", "errorText": os.environ["FAKE_CHROME_NAV_ERROR"]}
            else:
                ws.send(json.dumps({"method": "Page.frameStartedLoading", "params": {}, "sessionId": sid}))
                ws.send(json.dumps({"method": "Page.lifecycleEvent", "params": {"name": "DOMContentLoaded", "loaderId": "requested"}, "sessionId": sid}))
                ws.send(json.dumps({"id": m["id"], "result": {"frameId": "F", "loaderId": "requested"}}))
                ws.send(json.dumps({"method": "Page.lifecycleEvent", "params": {"name": "load", "loaderId": "requested"}, "sessionId": "other"}))
                ws.send(json.dumps({"method": "Page.lifecycleEvent", "params": {"name": "load", "loaderId": "requested"}, "sessionId": sid}))
                continue
        elif method == "Page.captureScreenshot":
            result = {"data": "PNG_DATA"}
        elif method == "Page.captureSnapshot":
            result = {"data": "MIME-Version: 1.0"}
        ws.send(json.dumps({"id": m["id"], "result": result}))

port = int(args["remote-debugging-port"])

def version(connection, request):
    if request.path == "/json/version":
        return connection.respond(200, json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/fake"}))

with serve(handle, "127.0.0.1", port, process_request=version) as server:
    server.serve_forever()
""".replace("PNG_DATA", PNG)


@pytest.fixture
def fake_chrome(tmp_path, monkeypatch):
    script = tmp_path / "fake_chrome.py"
    script.write_text(FAKE_CHROME)
    binary = tmp_path / "Google Chrome Beta"
    binary.write_text(f"#!/bin/sh\nexec {sys.executable} {script} \"$@\"\n")
    binary.chmod(0o755)
    config = tmp_path / "config"
    config.write_text(f"kind=chrome\nbinary={binary}\nwork.port=9223\n")
    temp_root = tmp_path / "tmp"
    temp_root.mkdir()
    log = tmp_path / "fake_chrome.json"
    monkeypatch.setattr(automation_browser, "CONFIG", config)
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    monkeypatch.setenv("FAKE_CHROME_LOG", str(log))
    return temp_root, log


def _gone(pid):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def _assert_disposed(temp_root, log):
    record = json.loads(log.read_text())
    assert "--headless=new" in record["argv"]
    profile = next(a.split("=", 1)[1] for a in record["argv"] if a.startswith("--user-data-dir="))
    assert profile.startswith(str(temp_root))
    assert list(temp_root.iterdir()) == []
    assert _gone(record["pid"]) and _gone(record["helper"])


def test_captures_png_and_mhtml_after_requested_load_then_disposes_browser(fake_chrome, tmp_path, monkeypatch):
    temp_root, log = fake_chrome
    connect = lc.connect
    requested_loaded = False

    def observed_connect(*args, **kwargs):
        ws = connect(*args, **kwargs)
        recv, send = ws.recv, ws.send

        def observed_recv(*args, **kwargs):
            nonlocal requested_loaded
            raw = recv(*args, **kwargs)
            event = json.loads(raw)
            if (event.get("method") == "Page.lifecycleEvent" and event.get("sessionId") == "S"
                    and event.get("params") == {"name": "load", "loaderId": "requested"}):
                requested_loaded = True
            return raw

        def observed_send(raw):
            command = json.loads(raw)
            if command["method"] in ("Page.captureScreenshot", "Page.captureSnapshot"):
                assert requested_loaded
            if command["method"] == "Page.captureScreenshot":
                assert command["params"] == {"format": "png"}
            return send(raw)

        monkeypatch.setattr(ws, "recv", observed_recv)
        monkeypatch.setattr(ws, "send", observed_send)
        return ws

    monkeypatch.setattr(lc, "connect", observed_connect)
    out = lc.locked_capture("http://localhost:1/", str(tmp_path / "s.png"), str(tmp_path / "s.mhtml"), timeout=20)

    assert out == {"png": str(tmp_path / "s.png"), "mhtml": str(tmp_path / "s.mhtml")}
    assert (tmp_path / "s.png").read_bytes().startswith(b"\x89PNG")
    assert (tmp_path / "s.mhtml").read_text() == "MIME-Version: 1.0"
    _assert_disposed(temp_root, log)


def test_failed_capture_still_disposes_browser(fake_chrome, tmp_path, monkeypatch):
    temp_root, log = fake_chrome
    monkeypatch.setenv("FAKE_CHROME_NAV_ERROR", "net::ERR_CONNECTION_REFUSED")
    with pytest.raises(RuntimeError, match="ERR_CONNECTION_REFUSED"):
        lc.locked_capture("http://localhost:1/", str(tmp_path / "s.png"), timeout=20)

    assert not (tmp_path / "s.png").exists()
    _assert_disposed(temp_root, log)


def test_missing_binary_names_the_fix_and_creates_nothing(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.write_text("kind=chrome\nwork.port=9223\n")
    temp_root = tmp_path / "tmp"
    temp_root.mkdir()
    monkeypatch.setattr(automation_browser, "CONFIG", config)
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    with pytest.raises(RuntimeError, match="no binary= in"):
        lc.locked_capture("http://localhost:1/")
    assert list(temp_root.iterdir()) == []


@pytest.mark.parametrize("value, locked", [("Yes", True), ("No", False)])
def test_screen_locked_reads_ioreg(value, locked, monkeypatch):
    monkeypatch.setattr(lc.sys, "platform", "darwin")
    out = f'"IOConsoleUsers" = ({{"kCGSSessionOnConsoleKey"=Yes,"CGSSessionScreenIsLocked"={value}}})'
    with patch.object(lc.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=out)) as run:
        assert lc.screen_locked() is locked
    assert run.call_args.args[0] == ["ioreg", "-n", "Root", "-d1"]


@pytest.mark.parametrize("locked", [True, False])
def test_screenshot_timeout_names_locked_screen_and_fallback(locked, tmp_path):
    with patch("browser_harness.helpers._send", side_effect=helpers._IPCResponseTimeout), \
         patch("browser_harness.helpers.screen_locked", return_value=locked):
        with pytest.raises(RuntimeError, match="Page.captureScreenshot timed out after 60s") as exc:
            helpers.capture_screenshot(str(tmp_path / "shot.png"))
    message = str(exc.value)
    assert ("screen is locked" in message and "locked_capture(url)" in message) is locked
