"""Identity -> automation browser endpoint (ironerumi fork)."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from browser_harness import automation_browser, telemetry

CHROME = "kind=chrome\nbinary=/x\nwork.dir=/w\nwork.port=9223\nai-search.dir=/a\nai-search.port=9225\n"


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "config"
    path.write_text(CHROME)
    return path


@pytest.mark.parametrize(
    ("name", "url"),
    [
        (None, "http://127.0.0.1:9223"),
        ("default", "http://127.0.0.1:9223"),
        ("work", "http://127.0.0.1:9223"),
        ("kit-check", "http://127.0.0.1:9223"),
        ("ai-search", "http://127.0.0.1:9225"),
        ("ai-search-perplexity", "http://127.0.0.1:9225"),
    ],
)
def test_bu_name_picks_identity_port(config, name, url):
    env = {} if name is None else {"BU_NAME": name}
    automation_browser.apply(env, config)
    assert env["BU_CDP_URL"] == url


@pytest.mark.parametrize("explicit", ["BU_CDP_URL", "BU_CDP_WS", "BU_BROWSER_ID"])
def test_explicit_endpoint_wins(config, explicit):
    env = {"BU_NAME": "ai-search", explicit: "given"}
    automation_browser.apply(env, config)
    assert env == {"BU_NAME": "ai-search", explicit: "given"}


def test_no_config_keeps_upstream_discovery(tmp_path):
    env = {"BU_NAME": "work"}
    automation_browser.apply(env, tmp_path / "missing")
    assert "BU_CDP_URL" not in env


def test_kind_none_stops(tmp_path):
    path = tmp_path / "config"
    path.write_text("kind=none\n")
    with pytest.raises(SystemExit, match="no automation browser on this machine"):
        automation_browser.apply({}, path)


@pytest.mark.parametrize("name", [None, "work-check", "ai-search-check"])
def test_sole_identity_is_the_fallback(tmp_path, name):
    path = tmp_path / "config"
    path.write_text("kind=chrome\npersonal.dir=/p\npersonal.port=9227\n")
    env = {} if name is None else {"BU_NAME": name}
    automation_browser.apply(env, path)
    assert env["BU_CDP_URL"] == "http://127.0.0.1:9227"
    assert env[automation_browser.SELECTED_ENDPOINT] == "http://127.0.0.1:9227"


@pytest.mark.parametrize(
    ("ports", "name", "missing"),
    [
        ("", None, "work"),
        ("", "ai-search-check", "ai-search"),
        ("personal.port=9227\nother.port=9228\n", None, "work"),
        ("personal.port=9227\nother.port=9228\n", "ai-search-check", "ai-search"),
        ("work.port=abc\npersonal.port=9227\n", None, "work"),
        ("ai-search.port=\npersonal.port=9227\n", "ai-search-check", "ai-search"),
    ],
    ids=["none", "none-ai-search", "ambiguous", "ambiguous-ai-search", "malformed", "malformed-ai-search"],
)
def test_no_fallback_stops_naming_missing_identity(tmp_path, ports, name, missing):
    path = tmp_path / "config"
    path.write_text("kind=chrome\n" + ports)
    env = {} if name is None else {"BU_NAME": name}
    with pytest.raises(SystemExit, match=f"no {missing}.port in "):
        automation_browser.apply(env, path)
    assert "BU_CDP_URL" not in env


MULTI = "public.port=9229\ndeal-hound.port=9230\npersonal.port=9227\n"


@pytest.mark.parametrize(("name", "identity", "port"), [
    ("personal", "personal", "9227"),
    ("personal-daily-ops", "personal", "9227"),
    ("public", "public", "9229"),
    ("public-watch", "public", "9229"),
    ("deal-hound", "deal-hound", "9230"),
    ("deal-hound-check", "deal-hound", "9230"),
])
def test_bu_name_matches_declared_identity(tmp_path, name, identity, port):
    config, calls = ensure_config(tmp_path, MULTI, extra=f"{identity}.lease={tmp_path}/{identity}.lease\n")
    env = {"BU_NAME": name}
    assert automation_browser.lease_path(env, config) == tmp_path / f"{identity}.lease"
    automation_browser.apply(env, config)
    assert env["BU_CDP_URL"] == f"http://127.0.0.1:{port}"
    assert calls.read_text() == f"{identity}\n"


@pytest.mark.parametrize(("name", "url"), [
    ("deal", "http://127.0.0.1:9231"),
    ("deal-check", "http://127.0.0.1:9231"),
    ("deal-hound", "http://127.0.0.1:9230"),
    ("deal-hound-check", "http://127.0.0.1:9230"),
])
def test_longest_declared_identity_wins(tmp_path, name, url):
    path = tmp_path / "config"
    path.write_text("kind=chrome\ndeal.port=9231\ndeal-hound.port=9230\n")
    env = {"BU_NAME": name}
    automation_browser.apply(env, path)
    assert env["BU_CDP_URL"] == url


def test_declared_identity_needs_a_name_boundary(tmp_path):
    path = tmp_path / "config"
    path.write_text("kind=chrome\n" + MULTI)
    with pytest.raises(SystemExit, match="no work.port in .*personal"):
        automation_browser.apply({"BU_NAME": "personalize"}, path)


def test_malformed_declared_identity_does_not_fall_back(tmp_path):
    path = tmp_path / "config"
    path.write_text("kind=chrome\npersonal.port=abc\nwork.port=9223\n")
    env = {"BU_NAME": "personal-ops"}
    with pytest.raises(SystemExit, match="no personal.port in "):
        automation_browser.apply(env, path)
    assert "BU_CDP_URL" not in env


def test_telemetry_is_off(monkeypatch):
    for name in telemetry.DISABLE_ENVS:
        monkeypatch.delenv(name, raising=False)
    assert telemetry.is_enabled() is False


@pytest.mark.parametrize("entry", ["ensure_daemon", "require_existing_daemon"])
@pytest.mark.parametrize("trailing_slash", [False, True])
@pytest.mark.parametrize("endpoint", [
    "ws://127.0.0.1:9223/devtools/browser/work",
    "ws://127.0.0.1:9222/devtools/browser/everyday",
    None,
])
def test_reuse_requires_selected_browser(config, monkeypatch, entry, endpoint, trailing_slash):
    from browser_harness import admin

    for key in automation_browser.EXPLICIT:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(automation_browser.SELECTED_ENDPOINT, "")
    automation_browser.apply(config=config)
    if trailing_slash:
        monkeypatch.setenv("BU_CDP_URL", os.environ["BU_CDP_URL"] + "/")
    monkeypatch.setattr(admin, "daemon_alive", lambda _name: True)
    sock = Mock()
    monkeypatch.setattr(admin.ipc, "connect", lambda _name, timeout: (sock, None))
    methods = []

    def request(_sock, _token, req):
        methods.append(req)
        if req == {"meta": "ping"}:
            return {"pong": True, "browser_ws_url": endpoint}
        assert req == {"method": "Target.getTargets", "params": {}}
        return {"result": {"targetInfos": []}}

    def urlopen(url, timeout):
        assert url == "http://127.0.0.1:9223/json/version"
        return SimpleNamespace(read=lambda: json.dumps({
            "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/browser/work"
        }).encode())

    monkeypatch.setattr(admin.ipc, "request", request)
    monkeypatch.setattr(admin.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(admin.subprocess, "Popen", lambda *a, **kw: pytest.fail("must not spawn"))
    if endpoint == "ws://127.0.0.1:9223/devtools/browser/work":
        getattr(admin, entry)(name="scoped")
        assert {"method": "Target.getTargets", "params": {}} in methods
    else:
        with pytest.raises(RuntimeError, match="stop that daemon.*--reload, then re-run"):
            getattr(admin, entry)(name="scoped")
        # A healthy daemon on another endpoint is refused; ensure_daemon probes health first.
        probed = [{"method": "Target.getTargets", "params": {}}] if entry == "ensure_daemon" else []
        assert methods == [*probed, {"meta": "ping"}]
    sock.close.assert_called()


@pytest.mark.parametrize("entry", ["ensure_daemon", "require_existing_daemon"])
@pytest.mark.parametrize(("configured", "explicit"), [
    (False, None),
    (False, "BU_CDP_URL"),
    (False, "BU_CDP_WS"),
    (False, "BU_BROWSER_ID"),
    (True, "BU_CDP_URL"),
    (True, "BU_CDP_WS"),
    (True, "BU_BROWSER_ID"),
])
def test_upstream_reuse_without_config_selection(config, tmp_path, monkeypatch, entry, configured, explicit):
    from browser_harness import admin

    for key in (*automation_browser.EXPLICIT, automation_browser.SELECTED_ENDPOINT):
        monkeypatch.delenv(key, raising=False)
    if explicit:
        monkeypatch.setenv(explicit, "http://127.0.0.1:9333/" if explicit == "BU_CDP_URL" else "given")
    automation_browser.apply(config=config if configured else tmp_path / "missing")
    monkeypatch.setattr(admin, "daemon_alive", lambda _name: True)
    sock = Mock()
    monkeypatch.setattr(admin.ipc, "connect", lambda _name, timeout: (sock, None))

    def request(_sock, _token, req):
        assert req == {"method": "Target.getTargets", "params": {}}
        return {"result": {"targetInfos": []}}

    monkeypatch.setattr(admin.ipc, "request", request)
    monkeypatch.setattr(admin.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("must not resolve endpoint"))
    monkeypatch.setattr(admin.subprocess, "Popen", lambda *a, **kw: pytest.fail("must not spawn"))
    getattr(admin, entry)(name="scoped")


@pytest.mark.parametrize("entry", ["ensure_daemon", "require_existing_daemon"])
@pytest.mark.parametrize("explicit", automation_browser.EXPLICIT)
def test_explicit_override_after_config_selection(config, monkeypatch, entry, explicit):
    from browser_harness import admin

    for key in automation_browser.EXPLICIT:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(automation_browser.SELECTED_ENDPOINT, "")
    automation_browser.apply(config=config)
    monkeypatch.setenv(explicit, "http://127.0.0.1:9333/" if explicit == "BU_CDP_URL" else "given")
    monkeypatch.setattr(admin, "daemon_alive", lambda _name: True)
    sock = Mock()
    monkeypatch.setattr(admin.ipc, "connect", lambda _name, timeout: (sock, None))

    def request(_sock, _token, req):
        assert req == {"method": "Target.getTargets", "params": {}}
        return {"result": {"targetInfos": []}}

    monkeypatch.setattr(admin.ipc, "request", request)
    monkeypatch.setattr(admin.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("must not resolve endpoint"))
    getattr(admin, entry)(name="scoped")


def test_daemon_reports_connected_endpoint(monkeypatch):
    from browser_harness import daemon

    endpoint = "ws://127.0.0.1:9223/devtools/browser/work"
    monkeypatch.setattr(daemon, "get_ws_url", lambda: endpoint)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    monkeypatch.setattr(daemon.ipc, "expected_token", lambda: None)

    async def noop(*args, **kwargs):
        pass

    client = SimpleNamespace(start=noop, _event_registry=SimpleNamespace(handle_event=noop))
    monkeypatch.setattr(daemon, "CDPClient", lambda url: client)
    instance = daemon.Daemon()
    monkeypatch.setattr(instance, "attach_first_page", noop)

    async def connect_and_ping():
        assert (await instance.handle({"meta": "ping"}))["browser_ws_url"] is None
        await instance.start()
        assert (await instance.handle({"meta": "ping"}))["browser_ws_url"] == endpoint

    asyncio.run(connect_and_ping())


@pytest.mark.parametrize("saved", [{}, {"disabled": False}])
def test_telemetry_controls_remain_off_without_writes(tmp_path, monkeypatch, capsys, saved):
    config_dir = tmp_path / "telemetry"
    monkeypatch.setattr(telemetry, "_config_dir", lambda: config_dir)
    if saved:
        config_dir.mkdir()
        (config_dir / "telemetry.json").write_text(json.dumps(saved))
    before = (config_dir / "telemetry.json").read_bytes() if saved else None
    for enabled in (True, False):
        result = telemetry.set_enabled(enabled)
        assert result["enabled"] is False
        assert result["install_id"] is None
    for command in ("status", "disable"):
        assert telemetry.run_telemetry_cli([command]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["enabled"] is False
        assert result["install_id"] is None
    assert telemetry.run_telemetry_cli(["enable"]) == 0
    assert "disabled in this fork" in capsys.readouterr().out
    if saved:
        assert (config_dir / "telemetry.json").read_bytes() == before
    else:
        assert not config_dir.exists()


ENSURE = "#!/bin/sh\nprintf '%s\\n' \"$@\" >> \"$0.calls\"\necho started\n"


def ensure_config(tmp_path, ports="work.port=9223\nai-search.port=9225\n", script=ENSURE, extra=""):
    ensure = tmp_path / "ensure"
    ensure.write_text(script)
    ensure.chmod(0o755)
    path = tmp_path / "config"
    path.write_text(f"kind=chrome\nensure={ensure}\n{ports}{extra}")
    return path, tmp_path / "ensure.calls"


@pytest.mark.parametrize(("ports", "name", "identity", "url"), [
    ("work.port=9223\nai-search.port=9225\n", None, "work", "http://127.0.0.1:9223"),
    ("work.port=9223\nai-search.port=9225\n", "ai-search-x", "ai-search", "http://127.0.0.1:9225"),
    ("personal.port=9227\n", "ai-search-x", "personal", "http://127.0.0.1:9227"),
])
def test_ensure_starts_resolved_identity(tmp_path, capfd, ports, name, identity, url):
    config, calls = ensure_config(tmp_path, ports)
    env = {} if name is None else {"BU_NAME": name}
    automation_browser.apply(env, config)
    assert calls.read_text() == f"{identity}\n"
    assert env["BU_CDP_URL"] == url
    assert capfd.readouterr().out == ""


@pytest.mark.parametrize("skip", [{"BH_REQUIRE_EXISTING_DAEMON": "1"}, {"BU_CDP_URL": "given"}, {"BU_CDP_WS": "given"}])
def test_ensure_skipped(tmp_path, skip):
    config, calls = ensure_config(tmp_path)
    automation_browser.apply(dict(skip), config)
    assert not calls.exists()


def test_ensure_failure_stops_with_its_stderr(tmp_path):
    config, _ = ensure_config(tmp_path, script="#!/bin/sh\necho 'work did not answer in 60s' >&2\nexit 3\n")
    env = {}
    with pytest.raises(SystemExit, match="ensure work failed: work did not answer in 60s"):
        automation_browser.apply(env, config)
    assert "BU_CDP_URL" not in env


def test_lease_path_follows_selected_identity(tmp_path):
    config, _ = ensure_config(tmp_path, "personal.port=9227\n", extra=f"personal.lease={tmp_path}/personal.lease\n")
    assert automation_browser.lease_path({"BU_NAME": "work"}, config) == tmp_path / "personal.lease"
    assert automation_browser.lease_path({"BU_CDP_URL": "given"}, config) is None
    assert automation_browser.lease_path({}, tmp_path / "missing") is None
    assert automation_browser.lease_path({}, ensure_config(tmp_path)[0]) is None


LEASE_PROBE = """
import fcntl, subprocess, sys
probe = open(LEASE, "a")
try:
    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("free")
except BlockingIOError:
    print("held")
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], close_fds=False)
print(child.pid)
"""


def test_cli_holds_shared_lease_only_for_its_lifetime(tmp_path, monkeypatch):
    import fcntl
    import signal
    import sys
    from io import StringIO
    from unittest.mock import patch

    from browser_harness import run

    lease = tmp_path / "state" / "work.lease"
    config, _ = ensure_config(tmp_path, extra=f"work.lease={lease}\n")
    monkeypatch.setattr(automation_browser, "CONFIG", config)
    stdout = StringIO()
    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("browser_harness.run.ensure_daemon"), \
         patch("browser_harness.run.print_update_banner"), \
         patch("sys.stdin", StringIO(f"LEASE = {str(lease)!r}\n" + LEASE_PROBE)), \
         patch("sys.stdout", stdout):
        run.main()
    held, pid = stdout.getvalue().split()
    try:
        assert held == "held"
        with open(lease, "a") as probe:  # free once the CLI returns, though its child lives on
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.kill(int(pid), signal.SIGKILL)


def test_stale_daemon_on_restarted_chrome_is_respawned(config, monkeypatch):
    from browser_harness import admin

    for key in automation_browser.EXPLICIT:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(automation_browser.SELECTED_ENDPOINT, "")
    automation_browser.apply(config=config)
    monkeypatch.setattr(admin, "daemon_alive", lambda _name: True)
    monkeypatch.setattr(admin, "daemon_browser_kind", lambda _name: "cdp")
    monkeypatch.setattr(admin.time, "sleep", lambda _s: None)
    sock = Mock()
    monkeypatch.setattr(admin.ipc, "connect", lambda _name, timeout: (sock, None))
    methods = []

    def request(_sock, _token, req):
        methods.append(req)
        return {"error": "CDP websocket closed"}

    restarted = []

    class Spawned(Exception):
        pass

    def popen(*a, **kw):
        raise Spawned

    monkeypatch.setattr(admin.ipc, "request", request)
    monkeypatch.setattr(admin, "restart_daemon", restarted.append)
    monkeypatch.setattr(admin.subprocess, "Popen", popen)
    with pytest.raises(Spawned):
        admin.ensure_daemon(name="scoped")
    assert restarted == ["scoped"]
    assert {"meta": "ping"} not in methods
