import asyncio
import os
import tempfile
from pathlib import Path

import pytest

from browser_harness import daemon


def test_publish_own_pid_never_truncates_parent_record(tmp_path, monkeypatch):
    pid_file = tmp_path / "daemon.pid"
    pid_file.write_text('{"pid":4321,"started":"process start with spaces"}')
    real_replace = os.replace
    observed = []

    def replace(src, dst):
        observed.append(pid_file.read_text())
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    daemon._publish_own_pid(pid_file, pid=4321)

    expected = '{"pid":4321,"started":"process start with spaces"}'
    assert observed == [expected]
    assert pid_file.read_text() == expected


@pytest.mark.parametrize(
    ("url", "label"),
    [
        (
            "ws://openclaw-internal:secret@127.0.0.1:18792/devtools/browser/id?token=x",
            "ws://127.0.0.1:18792",
        ),
        ("wss://provider.example/session/private-id?token=secret", "wss://provider.example"),
        ("wss://[::1]:9222/devtools/browser/id", "wss://[::1]:9222"),
        ("not-a-url", "<redacted-cdp-endpoint>"),
    ],
)
def test_safe_connection_label_removes_credentials_paths_and_queries(url, label):
    assert daemon._safe_connection_label(url) == label


def test_remote_stop_retries_and_succeeds(monkeypatch):
    attempts = []
    monkeypatch.setattr(daemon, "REMOTE_ID", "browser-1")
    monkeypatch.setattr(daemon, "_REMOTE_STOPPED", False)
    monkeypatch.setattr(daemon.auth, "get_browser_use_api_key", lambda: "key")
    monkeypatch.setattr(daemon.time, "sleep", lambda _seconds: None)

    def urlopen(_request, timeout):
        attempts.append(timeout)
        if len(attempts) < 3:
            raise OSError("temporary")
        return type("Response", (), {"read": lambda self: b""})()

    monkeypatch.setattr(daemon.urllib.request, "urlopen", urlopen)

    assert daemon.stop_remote(strict=True) is True
    assert attempts == [15, 15, 15]
    assert daemon._REMOTE_STOPPED is True


def test_shutdown_keeps_daemon_alive_when_cloud_stop_fails(monkeypatch):
    d = daemon.Daemon()
    d.stop = asyncio.Event()
    monkeypatch.setattr(
        daemon,
        "stop_remote",
        lambda strict=False: (_ for _ in ()).throw(RuntimeError("billing stop failed")),
    )

    response = asyncio.run(d.handle({"meta": "shutdown"}))

    assert response == {"error": "billing stop failed"}
    assert d.stop.is_set() is False


class _FakeCDP:
    """Records send_raw calls so tests can assert which CDP methods fired."""

    def __init__(self):
        self.calls = []  # list of (method, params, session_id)

    async def send_raw(self, method, params=None, session_id=None):
        self.calls.append((method, params, session_id))
        # Set-session/initial-attach paths only need a benign response.
        return {}


def _fresh_daemon():
    d = daemon.Daemon()
    d.cdp = _FakeCDP()
    return d


@pytest.mark.parametrize("value", ["0", "false", "NO", "off"])
def test_tab_marker_can_be_disabled_before_set_session_schedules_it(monkeypatch, value):
    monkeypatch.setenv("BH_TAB_MARKER", value)
    d = _fresh_daemon()

    async def run():
        await d.handle({
            "meta": "set_session",
            "session_id": "session-without-marker",
            "target_id": "target-without-marker",
        })
        await asyncio.sleep(0)

    asyncio.run(run())

    assert not [call for call in d.cdp.calls if call[0] == "Runtime.evaluate"]


def test_tab_marker_stays_enabled_by_default(monkeypatch):
    monkeypatch.delenv("BH_TAB_MARKER", raising=False)
    d = _fresh_daemon()

    async def run():
        await d.handle({
            "meta": "set_session",
            "session_id": "session-with-marker",
            "target_id": "target-with-marker",
        })
        await asyncio.sleep(0)

    asyncio.run(run())

    assert [call for call in d.cdp.calls if call[0] == "Runtime.evaluate"] == [
        (
            "Runtime.evaluate",
            {"expression": daemon.TAB_MARKER_JS},
            "session-with-marker",
        )
    ]


@pytest.mark.parametrize("value", ["0", "false", "NO", "off"])
def test_tab_marker_disabled_on_page_load_events(monkeypatch, value):
    monkeypatch.setenv("BH_TAB_MARKER", value)
    d = _fresh_daemon()
    d.session = "loaded-session"

    d._record_event("Page.loadEventFired", {}, "loaded-session")

    assert not [call for call in d.cdp.calls if call[0] == "Runtime.evaluate"]


def test_set_session_enables_all_four_default_domains_on_new_session():
    """Regression: switch_tab() / new_tab() in helpers.py route through the
    `set_session` IPC, which previously only enabled Page on the new
    session. With Network disabled, wait_for_network_idle() silently stops
    receiving events after a tab switch. Initial attach enables all four
    (Page, DOM, Runtime, Network); set_session must enable the same set."""
    d = _fresh_daemon()
    new_session = "session-AFTER-switch"

    asyncio.run(d.handle({
        "meta": "set_session",
        "session_id": new_session,
        "target_id": "target-2",
    }))

    enabled_on_new = [
        method for (method, _params, sid) in d.cdp.calls
        if sid == new_session and method.endswith(".enable")
    ]
    assert set(enabled_on_new) == {"Page.enable", "DOM.enable", "Runtime.enable", "Network.enable"}, (
        f"set_session must enable Page/DOM/Runtime/Network on the new session "
        f"(parity with initial attach). Got: {enabled_on_new}"
    )
    assert d.session == new_session
    assert d.target_id == "target-2"


def test_set_session_falls_back_to_existing_target_id_when_not_provided():
    """If a caller forgets target_id (passes None), the daemon should keep its
    existing target_id rather than overwriting it with None — otherwise
    subsequent calls that depend on self.target_id would break."""
    d = _fresh_daemon()
    d.target_id = "original-target"

    asyncio.run(d.handle({
        "meta": "set_session",
        "session_id": "session-AFTER",
        "target_id": None,
    }))

    assert d.target_id == "original-target"
    assert d.session == "session-AFTER"


def test_enable_default_domains_swallows_errors_per_domain():
    """A single domain failing to enable must not prevent the others from
    being attempted — that would leave the daemon in a partially-configured
    state. Each Domain.enable call has its own try/except inside the helper."""
    class _PartialFailureCDP(_FakeCDP):
        async def send_raw(self, method, params=None, session_id=None):
            self.calls.append((method, params, session_id))
            if method == "DOM.enable":
                raise RuntimeError("simulated DOM failure")
            return {}

    d = daemon.Daemon()
    d.cdp = _PartialFailureCDP()

    asyncio.run(d._enable_default_domains("session-X"))

    attempted = [m for (m, _p, _s) in d.cdp.calls]
    assert "Page.enable" in attempted
    assert "DOM.enable" in attempted  # attempted, but raised
    assert "Runtime.enable" in attempted
    assert "Network.enable" in attempted


def test_set_session_disables_network_on_old_session_before_enabling_new():
    """When switching tabs, the previous session's Network domain must be
    disabled so background tabs (polling, SSE, etc.) stop emitting events
    into the global buffer that wait_for_network_idle reads. Initial attach
    has no `old_session` so this disable doesn't fire then."""
    d = _fresh_daemon()
    d.session = "session-OLD"
    d.target_id = "target-OLD"

    asyncio.run(d.handle({
        "meta": "set_session",
        "session_id": "session-NEW",
        "target_id": "target-NEW",
    }))

    disabled = [
        (method, sid) for (method, _params, sid) in d.cdp.calls
        if method == "Network.disable"
    ]
    assert disabled == [("Network.disable", "session-OLD")], (
        f"Network.disable must fire on the old session before re-enabling on "
        f"the new one. Got: {disabled}"
    )

    # Sanity: the new session still gets Network.enable.
    enabled_on_new = {
        method for (method, _p, sid) in d.cdp.calls
        if sid == "session-NEW" and method.endswith(".enable")
    }
    assert "Network.enable" in enabled_on_new


def test_set_session_does_not_disable_network_when_no_previous_session():
    """First set_session call (e.g. very early in startup before any attach)
    has no old_session — the Network.disable path must be skipped."""
    d = _fresh_daemon()
    d.session = None  # no prior attach

    asyncio.run(d.handle({
        "meta": "set_session",
        "session_id": "session-FIRST",
        "target_id": "target-FIRST",
    }))

    disables = [m for (m, _p, _s) in d.cdp.calls if m == "Network.disable"]
    assert disables == [], (
        f"Network.disable must not fire when there's no previous session "
        f"to disable. Got: {disables}"
    )


def test_set_session_runs_disable_and_enables_in_parallel():
    """The four Domain.enable calls (plus Network.disable on the old session)
    must run concurrently via asyncio.gather, not sequentially. With the old
    sequential code, helpers.switch_tab() would block in _send() for up to
    ~22s on a slow/remote daemon while the helper's IPC socket has a 5s
    read timeout, causing client-side socket timeouts. Verifying that all
    five CDP calls reach send_raw before any returns proves parallelization."""
    class _ConcurrencyProbeCDP:
        def __init__(self):
            self.calls = []
            self.in_flight = 0
            self.max_concurrent = 0
            self.release = None  # asyncio.Event, set inside the test loop

        async def send_raw(self, method, params=None, session_id=None):
            self.calls.append((method, params, session_id))
            self.in_flight += 1
            self.max_concurrent = max(self.max_concurrent, self.in_flight)
            try:
                await self.release.wait()
            finally:
                self.in_flight -= 1
            return {}

    async def run():
        d = daemon.Daemon()
        d.cdp = _ConcurrencyProbeCDP()
        d.session = "session-OLD"  # ensures Network.disable on old fires
        d.cdp.release = asyncio.Event()

        handle_task = asyncio.create_task(d.handle({
            "meta": "set_session",
            "session_id": "session-NEW",
            "target_id": "target-NEW",
        }))
        # Yield repeatedly until everything that's going to be in-flight is
        # in-flight. Cap iterations to avoid hanging if parallelization breaks.
        for _ in range(50):
            await asyncio.sleep(0)
            # 5 = Network.disable on OLD + 4 enables on NEW.
            if d.cdp.in_flight >= 5:
                break
        peak = d.cdp.max_concurrent
        d.cdp.release.set()
        await handle_task
        return peak, d.cdp.calls

    peak, calls = asyncio.run(run())
    assert peak == 5, (
        f"set_session must run disable + 4 enables concurrently via gather "
        f"(observed peak in-flight = {peak}; expected 5 = 1 disable on OLD + "
        f"4 enables on NEW). Sequential await would peak at 1."
    )
    # Sanity: the right calls were made.
    methods = sorted({m for (m, _p, _s) in calls})
    assert "Network.disable" in methods
    assert {"Page.enable", "DOM.enable", "Runtime.enable", "Network.enable"}.issubset(methods)


def test_set_session_first_attach_runs_four_enables_in_parallel():
    """When there's no previous session, the disable path is skipped — only
    the four enables run, still in parallel."""
    class _ConcurrencyProbeCDP:
        def __init__(self):
            self.calls = []
            self.in_flight = 0
            self.max_concurrent = 0
            self.release = None

        async def send_raw(self, method, params=None, session_id=None):
            self.calls.append((method, params, session_id))
            self.in_flight += 1
            self.max_concurrent = max(self.max_concurrent, self.in_flight)
            try:
                await self.release.wait()
            finally:
                self.in_flight -= 1
            return {}

    async def run():
        d = daemon.Daemon()
        d.cdp = _ConcurrencyProbeCDP()
        d.session = None  # no previous session
        d.cdp.release = asyncio.Event()

        handle_task = asyncio.create_task(d.handle({
            "meta": "set_session",
            "session_id": "session-FIRST",
            "target_id": "target-FIRST",
        }))
        for _ in range(50):
            await asyncio.sleep(0)
            if d.cdp.in_flight >= 4:
                break
        peak = d.cdp.max_concurrent
        d.cdp.release.set()
        await handle_task
        return peak

    peak = asyncio.run(run())
    assert peak == 4, (
        f"first set_session must run 4 enables concurrently "
        f"(observed peak = {peak}). No Network.disable should fire."
    )


def test_current_tab_meta_passes_attached_target_id():
    """Regression for issue #304: helpers.current_tab() previously sent
    Target.getTargetInfo with no targetId. The daemon strips session_id for
    Target.* methods, so the call hit the browser-level connection with empty
    params, and Chrome returned info about the *browser* target (empty
    url/title) instead of the attached page. The daemon now resolves this
    server-side using its tracked target_id."""
    class _TargetInfoCDP(_FakeCDP):
        async def send_raw(self, method, params=None, session_id=None):
            self.calls.append((method, params, session_id))
            if method == "Target.getTargetInfo":
                return {"targetInfo": {
                    "targetId": params["targetId"],
                    "url": "https://example.com/",
                    "title": "Example Domain",
                    "type": "page",
                }}
            return {}

    d = daemon.Daemon()
    d.cdp = _TargetInfoCDP()
    d.target_id = "page-target-abc"

    result = asyncio.run(d.handle({"meta": "current_tab"}))

    assert result == {
        "targetId": "page-target-abc",
        "url": "https://example.com/",
        "title": "Example Domain",
    }
    # The targetId must be passed through — that's the whole point of the fix.
    get_info_calls = [(p, s) for (m, p, s) in d.cdp.calls if m == "Target.getTargetInfo"]
    assert get_info_calls == [({"targetId": "page-target-abc"}, None)]


def test_current_tab_meta_returns_not_attached_when_no_target_id():
    """Without an attached page, current_tab() has no meaningful answer.
    Returning {error: not_attached} causes _send() to raise in helpers, which
    is the right signal for callers like ensure_real_tab() that wrap the call
    in try/except."""
    d = _fresh_daemon()
    d.target_id = None

    result = asyncio.run(d.handle({"meta": "current_tab"}))

    assert result == {"error": "not_attached"}
    # No CDP call should have been issued.
    assert d.cdp.calls == []


class _AttachCDP(_FakeCDP):
    """FakeCDP with realistic responses for the attach flow."""

    def __init__(self, targets=None, fail_method=None):
        super().__init__()
        self.targets = targets or []
        self.created = 0
        self.closed = []
        self.fail_method = fail_method

    async def send_raw(self, method, params=None, session_id=None):
        self.calls.append((method, params, session_id))
        if method == self.fail_method:
            raise RuntimeError(f"simulated {method} failure")
        if method == "Target.getTargets":
            return {"targetInfos": self.targets}
        if method == "Target.createTarget":
            self.created += 1
            tid = f"created-{self.created}"
            self.targets.append({"targetId": tid, "url": "about:blank", "type": "page"})
            return {"targetId": tid}
        if method == "Target.attachToTarget":
            return {"sessionId": f"session-for-{params['targetId']}"}
        if method == "Target.getTargetInfo":
            return {"targetInfo": next(t for t in self.targets if t["targetId"] == params["targetId"])}
        if method == "Target.closeTarget":
            self.closed.append(params["targetId"])
            self.targets = [t for t in self.targets if t["targetId"] != params["targetId"]]
        return {}


def test_named_daemon_creates_dedicated_tab(monkeypatch):
    """Named local/CDP daemons must not fight over the first existing tab."""
    monkeypatch.setattr(daemon, "NAME", "worker-a")
    monkeypatch.setattr(daemon, "REMOTE_ID", None)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    existing = [{"targetId": "someone-elses-tab", "url": "https://example.com/", "type": "page"}]
    d = daemon.Daemon()
    d.cdp = _AttachCDP(existing)

    page = asyncio.run(d.attach_first_page())

    assert page["targetId"] == "created-1"
    assert d.target_id == "created-1"
    assert d.dedicated_target_id == "created-1"
    assert d.session == "session-for-created-1"
    attach_calls = [p for (m, p, _s) in d.cdp.calls if m == "Target.attachToTarget"]
    assert attach_calls == [{"targetId": "created-1", "flatten": True}]
    create_calls = [p for (m, p, _s) in d.cdp.calls if m == "Target.createTarget"]
    assert create_calls == [{"url": "about:blank", "background": True}]
    enabled = {m for (m, _p, s) in d.cdp.calls if s == d.session and m.endswith(".enable")}
    assert enabled == {"Page.enable", "DOM.enable", "Runtime.enable", "Network.enable"}


def test_default_daemon_still_attaches_first_page(monkeypatch):
    """The default daemon keeps reusing the user's first real page."""
    monkeypatch.setattr(daemon, "NAME", "default")
    monkeypatch.setattr(daemon, "REMOTE_ID", None)
    existing = [{"targetId": "user-tab", "url": "https://example.com/", "type": "page"}]
    d = daemon.Daemon()
    d.cdp = _AttachCDP(existing)

    page = asyncio.run(d.attach_first_page())

    assert page["targetId"] == "user-tab"
    assert d.dedicated_target_id is None
    assert d.cdp.created == 0


def test_default_daemon_creates_missing_page_in_background(monkeypatch):
    """Fallback tabs must not steal the user's foreground Chrome tab."""
    monkeypatch.setattr(daemon, "NAME", "default")
    monkeypatch.setattr(daemon, "REMOTE_ID", None)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    d = daemon.Daemon()
    d.cdp = _AttachCDP()

    page = asyncio.run(d.attach_first_page())

    assert page["targetId"] == "created-1"
    create_calls = [p for (m, p, _s) in d.cdp.calls if m == "Target.createTarget"]
    assert create_calls == [{"url": "about:blank", "background": True}]


def test_named_remote_daemon_keeps_first_page_attach(monkeypatch):
    """A cloud browser is exclusive, so a named cloud daemon needs no extra tab."""
    monkeypatch.setattr(daemon, "NAME", "r7k2")
    monkeypatch.setattr(daemon, "REMOTE_ID", "remote-browser-id")
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cloud")
    existing = [{"targetId": "cloud-blank", "url": "about:blank", "type": "page"}]
    d = daemon.Daemon()
    d.cdp = _AttachCDP(existing)

    page = asyncio.run(d.attach_first_page())

    assert page["targetId"] == "cloud-blank"
    assert d.dedicated_target_id is None
    assert d.cdp.created == 0


def test_named_reattach_reuses_dedicated_tab(monkeypatch):
    """A stale CDP session should not replace a tab that still exists."""
    monkeypatch.setattr(daemon, "NAME", "worker-a")
    monkeypatch.setattr(daemon, "REMOTE_ID", None)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    d = daemon.Daemon()
    d.cdp = _AttachCDP()

    asyncio.run(d.attach_first_page())
    asyncio.run(d.attach_first_page())

    assert d.cdp.created == 1
    assert d.cdp.closed == []
    assert d.target_id == "created-1"
    assert d.dedicated_target_id == "created-1"


def test_named_reattach_keeps_selected_tab_when_it_still_exists(monkeypatch):
    """A deliberate switch_tab remains the active tab after session recovery."""
    monkeypatch.setattr(daemon, "NAME", "worker-a")
    monkeypatch.setattr(daemon, "REMOTE_ID", None)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    d = daemon.Daemon()
    d.cdp = _AttachCDP()

    asyncio.run(d.attach_first_page())
    d.cdp.targets.append({"targetId": "selected-tab", "url": "https://example.com", "type": "page"})
    d.target_id = "selected-tab"
    asyncio.run(d.attach_first_page())

    assert d.cdp.created == 1
    assert d.cdp.closed == []
    assert d.target_id == "selected-tab"
    assert d.dedicated_target_id == "created-1"
    assert d.session == "session-for-selected-tab"


def test_named_reattach_creates_replacement_only_when_tab_is_gone(monkeypatch):
    """If the user closes the dedicated tab, the daemon creates one replacement."""
    monkeypatch.setattr(daemon, "NAME", "worker-a")
    monkeypatch.setattr(daemon, "REMOTE_ID", None)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    d = daemon.Daemon()
    d.cdp = _AttachCDP()

    asyncio.run(d.attach_first_page())
    d.cdp.targets = [t for t in d.cdp.targets if t["targetId"] != "created-1"]
    asyncio.run(d.attach_first_page())

    assert d.cdp.created == 2
    assert d.cdp.closed == []
    assert d.target_id == "created-2"
    assert d.dedicated_target_id == "created-2"


def test_concurrent_named_reattach_creates_one_replacement(monkeypatch):
    """Concurrent recovery after a user closes the tab shares one replacement."""
    class _ConcurrentAttachCDP(_AttachCDP):
        def __init__(self):
            super().__init__()
            self.get_calls = 0
            self.first_gets_done = asyncio.Event()

        async def send_raw(self, method, params=None, session_id=None):
            if method == "Target.getTargets":
                self.calls.append((method, params, session_id))
                snapshot = list(self.targets)
                self.get_calls += 1
                if self.get_calls <= 2:
                    if self.get_calls == 2:
                        self.first_gets_done.set()
                    await self.first_gets_done.wait()
                return {"targetInfos": snapshot}
            return await super().send_raw(method, params, session_id)

    async def run():
        d = daemon.Daemon()
        d.cdp = _ConcurrentAttachCDP()
        pages = await asyncio.gather(d.attach_first_page(), d.attach_first_page())
        return d, pages

    monkeypatch.setattr(daemon, "NAME", "worker-a")
    monkeypatch.setattr(daemon, "REMOTE_ID", None)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    d, pages = asyncio.run(run())

    assert [page["targetId"] for page in pages] == ["created-1", "created-1"]
    assert d.cdp.created == 1
    assert d.cdp.closed == []
    assert d.target_id == "created-1"
    assert d.dedicated_target_id == "created-1"


def test_named_attach_failure_reuses_created_tab_on_retry(monkeypatch):
    """A transient attach failure leaves the tab available for the next retry."""
    class _FailOnceAttachCDP(_AttachCDP):
        def __init__(self):
            super().__init__()
            self.fail_attach = True

        async def send_raw(self, method, params=None, session_id=None):
            if method == "Target.attachToTarget" and self.fail_attach:
                self.calls.append((method, params, session_id))
                self.fail_attach = False
                raise RuntimeError("simulated Target.attachToTarget failure")
            return await super().send_raw(method, params, session_id)

    monkeypatch.setattr(daemon, "NAME", "worker-a")
    monkeypatch.setattr(daemon, "REMOTE_ID", None)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    d = daemon.Daemon()
    d.cdp = _FailOnceAttachCDP()

    with pytest.raises(RuntimeError, match="Target.attachToTarget"):
        asyncio.run(d.attach_first_page())
    page = asyncio.run(d.attach_first_page())

    assert page["targetId"] == "created-1"
    assert d.cdp.created == 1
    assert d.cdp.closed == []
    assert d.dedicated_target_id == "created-1"


def test_named_local_attach_cleans_inspect_tabs_before_return(monkeypatch):
    """The named-daemon early path must retain local inspect-tab cleanup."""
    monkeypatch.setattr(daemon, "NAME", "worker-a")
    monkeypatch.setattr(daemon, "REMOTE_ID", None)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "local")
    monkeypatch.setattr(daemon, "harness_opened_inspect", lambda: True)
    inspect = {"targetId": "inspect-tab", "url": "chrome://inspect/#remote-debugging", "type": "page"}
    d = daemon.Daemon()
    d.cdp = _AttachCDP([inspect])

    asyncio.run(d.attach_first_page())

    methods = [method for method, _params, _session in d.cdp.calls]
    assert methods.index("Target.closeTarget") < methods.index("Target.createTarget")
    assert d.cdp.closed == ["inspect-tab"]


def _page(target_id, opener=None):
    page = {"targetId": target_id, "url": "https://example.com/", "type": "page"}
    return {**page, "openerId": opener} if opener else page


async def _shut_down(d):
    """Run serve()'s shutdown path on a daemon that was told to stop."""
    d.stop = asyncio.Event()
    d.stop.set()
    await daemon.serve(d, idle_timeout=None)


@pytest.fixture
def kept_tabs(monkeypatch, tmp_path):
    """Keep marks in a directory of this test's own."""
    monkeypatch.setenv("BH_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(daemon, "REMOTE_ID", None)
    return tmp_path / "kept-tabs"


@pytest.fixture
def quiet_serve(monkeypatch, kept_tabs):
    """Stub serve()'s IPC endpoint; returns the messages it logs."""
    async def wait_forever(*_args):
        await asyncio.Event().wait()

    messages = []
    monkeypatch.setattr(daemon.ipc, "serve", wait_forever)
    monkeypatch.setattr(daemon.ipc, "sock_addr", lambda _name: "test-socket")
    monkeypatch.setattr(daemon.ipc, "cleanup_endpoint", lambda _name: None)
    monkeypatch.setattr(daemon, "log", messages.append)
    return messages


def test_shutdown_closes_opened_tabs_and_their_popups_only(quiet_serve):
    """Every created tab and descending pop-up closes; attached tabs stay."""
    async def run():
        d = daemon.Daemon()
        d.cdp = _AttachCDP([_page("user-tab"), _page("user-popup", "user-tab")])
        d.target_id = "user-tab"
        for _ in range(2):
            await d.handle({"method": "Target.createTarget", "params": {"url": "about:blank"}})
        d.cdp.targets += [_page("popup", "created-1"), _page("nested", "popup")]
        await _shut_down(d)
        return d

    d = asyncio.run(run())

    assert sorted(d.cdp.closed) == ["created-1", "created-2", "nested", "popup"]


def test_shutdown_closes_a_popup_whose_opener_closed_first(quiet_serve):
    """Chrome drops openerId with the opener; the recorded one still counts."""
    async def run():
        d = daemon.Daemon()
        d.cdp = _AttachCDP([_page("orphan")])
        d.opened_targets.add("closed-tab")
        d._record_openers([_page("orphan", "closed-tab")])
        await _shut_down(d)
        return d

    assert asyncio.run(run()).cdp.closed == ["orphan"]


def test_kept_tab_and_its_popups_survive_shutdown(quiet_serve):
    """keep_tab covers the attached tab by default, and only its own branch."""
    async def run():
        d = daemon.Daemon()
        d.cdp = _AttachCDP([
            _page("first"), _page("first-popup", "first"),
            _page("second"), _page("kept-popup", "second"), _page("other-popup", "second"),
        ])
        d.opened_targets |= {"first", "second"}
        d.target_id = "first"
        assert await d.handle({"meta": "keep_tab", "target_id": None}) == {"target_id": "first"}
        assert await d.handle({"meta": "keep_tab", "target_id": "kept-popup"}) == {"target_id": "kept-popup"}
        await _shut_down(d)
        return d

    assert sorted(asyncio.run(run()).cdp.closed) == ["other-popup", "second"]


def test_later_daemon_leaves_a_kept_tab_open(monkeypatch, quiet_serve):
    """A kept tab belongs to no later run, even one that attaches to it."""
    monkeypatch.setattr(daemon, "NAME", "worker-a")
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")

    async def run():
        browser = _AttachCDP()
        first = daemon.Daemon()
        first.cdp = browser
        await first.attach_first_page()
        await first.handle({"meta": "keep_tab"})
        await _shut_down(first)
        assert browser.closed == []

        later = daemon.Daemon()
        later.cdp = browser
        await later.attach_first_page()
        await later.handle({"meta": "set_session", "session_id": "s", "target_id": "created-1"})
        await _shut_down(later)
        return browser

    assert asyncio.run(run()).closed == ["created-2"]


def test_tab_kept_through_another_daemon_stays_open(quiet_serve):
    """The mark binds the daemon that opened the tab, not only the one told."""
    async def run():
        browser = _AttachCDP([_page("shared"), _page("other")])
        opener, keeper = daemon.Daemon(), daemon.Daemon()
        opener.cdp = keeper.cdp = browser
        opener.opened_targets |= {"shared", "other"}
        await keeper.handle({"meta": "keep_tab", "target_id": "shared"})
        await _shut_down(opener)
        return browser

    assert asyncio.run(run()).closed == ["other"]


def test_close_tab_closes_a_kept_tab(monkeypatch, kept_tabs):
    """The mark only binds the harness; an explicit close still works."""
    from browser_harness import helpers

    d = daemon.Daemon()
    d.cdp = _AttachCDP([_page("tab")])
    monkeypatch.setattr(helpers, "_send", lambda req, **_kwargs: asyncio.run(d.handle(req)))

    assert helpers.keep_tab({"targetId": "tab"}) == "tab"
    helpers.close_tab("tab")

    assert (kept_tabs / "tab").exists()
    assert d.cdp.closed == ["tab"]


def test_keep_tab_reports_an_unknown_tab(kept_tabs):
    """A mistyped ID must not look like a kept tab."""
    d = daemon.Daemon()
    d.cdp = _AttachCDP(fail_method="Target.getTargetInfo")

    response = asyncio.run(d.handle({"meta": "keep_tab", "target_id": "typo"}))

    assert "typo" in response["error"]
    assert not (kept_tabs / "typo").exists()


@pytest.mark.parametrize("target", ["", {}, {"url": "https://example.com/"}])
def test_keep_tab_rejects_a_target_without_an_id(monkeypatch, target):
    """It must not fall back to keeping the attached tab."""
    from browser_harness import helpers

    monkeypatch.setattr(helpers, "_send", lambda *_args, **_kwargs: pytest.fail("sent"))

    with pytest.raises(ValueError, match="no target id"):
        helpers.keep_tab(target)


def test_keep_tab_fails_in_a_cloud_browser(monkeypatch, kept_tabs):
    """The whole browser stops with the daemon, so a success would be false."""
    monkeypatch.setattr(daemon, "REMOTE_ID", "remote-browser-id")
    d = daemon.Daemon()
    d.cdp = _AttachCDP([_page("tab")])
    d.target_id = "tab"

    response = asyncio.run(d.handle({"meta": "keep_tab"}))

    assert "cloud browser" in response["error"]
    assert not kept_tabs.exists()


def test_one_failed_close_does_not_stop_the_rest(quiet_serve):
    class _FailOneCloseCDP(_AttachCDP):
        async def send_raw(self, method, params=None, session_id=None):
            if method == "Target.closeTarget" and params["targetId"] == "a":
                raise RuntimeError("simulated close failure")
            return await super().send_raw(method, params, session_id)

    async def run():
        d = daemon.Daemon()
        d.cdp = _FailOneCloseCDP([_page("a"), _page("b"), _page("c")])
        d.opened_targets |= {"a", "b", "c"}
        await _shut_down(d)
        return d

    assert sorted(asyncio.run(run()).cdp.closed) == ["b", "c"]
    assert any("simulated close failure" in message for message in quiet_serve)


posix_permissions = pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="needs enforced file permissions"
)


@posix_permissions
def test_read_only_config_dir_does_not_stop_the_closing(quiet_serve, tmp_path):
    """No mark can exist there, and a keep that cannot be recorded must say so."""
    async def run():
        d = daemon.Daemon()
        d.cdp = _AttachCDP([_page("a")])
        d.opened_targets.add("a")
        kept = await d.handle({"meta": "keep_tab", "target_id": "a"})
        await _shut_down(d)
        return d, kept

    tmp_path.chmod(0o500)
    try:
        d, kept = asyncio.run(run())
    finally:
        tmp_path.chmod(0o700)

    assert "error" in kept
    assert d.cdp.closed == ["a"]


@posix_permissions
def test_unreadable_mark_leaves_the_tab_open(quiet_serve, kept_tabs):
    """Not knowing is not the same as not kept: the tab may hold kept work."""
    async def run():
        d = daemon.Daemon()
        d.cdp = _AttachCDP([_page("a")])
        d.opened_targets.add("a")
        assert await d.handle({"meta": "keep_tab", "target_id": "a"}) == {"target_id": "a"}
        kept_tabs.chmod(0)
        await _shut_down(d)
        return d

    try:
        d = asyncio.run(run())
    finally:
        kept_tabs.chmod(0o700)

    assert d.cdp.closed == []
    assert any("cannot tell whether it is kept" in message for message in quiet_serve)


def test_keep_tab_fails_once_a_daemon_is_closing_the_tab(quiet_serve, kept_tabs):
    """Exactly one of keep and close wins; a pop-up's line is claimed whole."""
    class _KeepDuringCloseCDP(_AttachCDP):
        async def send_raw(self, method, params=None, session_id=None):
            if method == "Target.closeTarget" and params["targetId"] == "popup":
                self.answer = await self.keeper.handle({"meta": "keep_tab", "target_id": "opener"})
            return await super().send_raw(method, params, session_id)

    async def run():
        d, keeper = daemon.Daemon(), daemon.Daemon()
        d.cdp = _KeepDuringCloseCDP([_page("popup", "opener"), _page("opener")])
        d.cdp.keeper, keeper.cdp = keeper, d.cdp
        d.opened_targets.add("opener")
        await _shut_down(d)
        return d

    d = asyncio.run(run())

    assert "being closed" in d.cdp.answer["error"]
    assert sorted(d.cdp.closed) == ["opener", "popup"]
    assert list(kept_tabs.iterdir()) == []


def test_keep_tab_rejects_a_target_that_is_not_a_page(kept_tabs):
    """Shutdown closes pages, so a mark on their "tab" target would do nothing."""
    d = daemon.Daemon()
    d.cdp = _AttachCDP([{**_page("tab-target"), "type": "tab"}])

    response = asyncio.run(d.handle({"meta": "keep_tab", "target_id": "tab-target"}))

    assert "not a page target" in response["error"]
    assert not kept_tabs.exists()


def test_keep_tab_fails_for_a_tab_chrome_ends_with_the_daemon(kept_tabs):
    """Through any daemon: the context does not outlive the session that made it."""
    class _ContextCDP(_AttachCDP):
        async def send_raw(self, method, params=None, session_id=None):
            if method == "Target.createBrowserContext":
                return {"browserContextId": "disposable"}
            return await super().send_raw(method, params, session_id)

    async def run():
        d, keeper = daemon.Daemon(), daemon.Daemon()
        d.cdp = keeper.cdp = _ContextCDP([{**_page("in-context"), "browserContextId": "disposable"}])
        await d.handle({"method": "Target.createBrowserContext", "params": {"disposeOnDetach": True}})
        return await keeper.handle({"meta": "keep_tab", "target_id": "in-context"})

    assert "ends with its daemon" in asyncio.run(run())["error"]


@posix_permissions
def test_disposable_context_fails_when_it_cannot_be_recorded(kept_tabs, tmp_path):
    """Otherwise a later keep_tab() could promise to preserve one of its tabs."""
    class _ContextCDP(_AttachCDP):
        async def send_raw(self, method, params=None, session_id=None):
            await super().send_raw(method, params, session_id)
            return {"browserContextId": "disposable"}

    d = daemon.Daemon()
    d.cdp = _ContextCDP()
    tmp_path.chmod(0o500)
    try:
        response = asyncio.run(d.handle(
            {"method": "Target.createBrowserContext", "params": {"disposeOnDetach": True}}
        ))
    finally:
        tmp_path.chmod(0o700)

    assert "cannot record" in response["error"]
    assert d.cdp.calls[-1][:2] == ("Target.disposeBrowserContext", {"browserContextId": "disposable"})


def test_refused_opener_stays_claimed_until_its_popups_close(quiet_serve, kept_tabs):
    class _RefuseOpenerCDP(_AttachCDP):
        async def send_raw(self, method, params=None, session_id=None):
            if method == "Target.closeTarget" and params["targetId"] == "opener":
                raise RuntimeError("refused")
            if method == "Target.closeTarget":
                await asyncio.sleep(0)  # let the refusal arrive first
                self.during = await self.keeper.handle({"meta": "keep_tab", "target_id": "opener"})
            return await super().send_raw(method, params, session_id)

    async def run():
        d, keeper = daemon.Daemon(), daemon.Daemon()
        d.cdp = _RefuseOpenerCDP([_page("opener"), _page("popup", "opener")])
        d.cdp.keeper, keeper.cdp = keeper, d.cdp
        d.opened_targets.add("opener")
        await _shut_down(d)
        return d.cdp, await keeper.handle({"meta": "keep_tab", "target_id": "opener"})

    browser, after = asyncio.run(run())

    assert "being closed" in browser.during["error"]
    assert browser.closed == ["popup"]
    assert after == {"target_id": "opener"}


def test_refused_opener_stays_claimed_while_a_popup_close_is_unanswered(
    monkeypatch, quiet_serve, kept_tabs
):
    class _RefuseAndHangCDP(_AttachCDP):
        async def send_raw(self, method, params=None, session_id=None):
            if method == "Target.closeTarget":
                if params["targetId"] != "popup":
                    raise RuntimeError("refused")
                await asyncio.Event().wait()
            return await super().send_raw(method, params, session_id)

    monkeypatch.setattr(daemon, "CLOSE_TABS_STEP_TIMEOUT", 0.05)

    async def run():
        d, keeper = daemon.Daemon(), daemon.Daemon()
        d.cdp = keeper.cdp = _RefuseAndHangCDP([
            _page("opener"), _page("popup", "opener"), _page("unrelated"),
        ])
        d.opened_targets |= {"opener", "unrelated"}
        await _shut_down(d)
        return [await keeper.handle({"meta": "keep_tab", "target_id": t}) for t in ("opener", "unrelated")]

    opener, unrelated = asyncio.run(run())

    assert "being closed" in opener["error"]
    assert unrelated == {"target_id": "unrelated"}


@pytest.mark.parametrize("remote_id", [None, "remote-browser-id"])
def test_create_target_rejects_for_tab_except_in_a_cloud_browser(monkeypatch, remote_id):
    """Only a local shutdown has to trace the tab's pop-ups."""
    monkeypatch.setattr(daemon, "REMOTE_ID", remote_id)
    d = daemon.Daemon()
    d.cdp = _AttachCDP()

    response = asyncio.run(d.handle({"method": "Target.createTarget", "params": {"forTab": True}}))

    if remote_id:
        assert response == {"result": {"targetId": "created-1"}}
    else:
        assert "forTab" in response["error"]
        assert d.cdp.calls == []


@pytest.mark.parametrize("lost_connection", [False, True])
def test_unanswered_close_still_refuses_a_later_keep(monkeypatch, quiet_serve, lost_connection):
    """Chrome may yet act on the close, so a keep must not report success."""
    class _SilentCloseCDP(_AttachCDP):
        async def send_raw(self, method, params=None, session_id=None):
            if method == "Target.closeTarget":
                if lost_connection:
                    raise ConnectionError("WebSocket connection closed")
                await asyncio.Event().wait()
            return await super().send_raw(method, params, session_id)

    monkeypatch.setattr(daemon, "CLOSE_TABS_STEP_TIMEOUT", 0.05)

    async def run():
        d, keeper = daemon.Daemon(), daemon.Daemon()
        d.cdp = keeper.cdp = _SilentCloseCDP([_page("a")])
        d.opened_targets.add("a")
        await _shut_down(d)
        return await keeper.handle({"meta": "keep_tab", "target_id": "a"})

    assert "being closed" in asyncio.run(run())["error"]


def test_shutdown_closes_a_tab_created_during_the_last_listing(quiet_serve):
    class _CreateDuringListingCDP(_AttachCDP):
        async def send_raw(self, method, params=None, session_id=None):
            result = await super().send_raw(method, params, session_id)
            if method == "Target.getTargets" and not self.created:
                snapshot = {"targetInfos": list(self.targets)}
                await self.daemon._create_tab({"url": "about:blank"})
                return snapshot
            return result

    async def run():
        d = daemon.Daemon()
        d.cdp = _CreateDuringListingCDP()
        d.cdp.daemon = d
        d.opened_targets.add("already-gone")
        await _shut_down(d)
        return d

    assert asyncio.run(run()).cdp.closed == ["created-1"]


def test_leftover_claim_does_not_block_the_closing(quiet_serve, kept_tabs):
    async def run():
        d = daemon.Daemon()
        d.cdp = _AttachCDP([_page("a")])
        d.opened_targets.add("a")
        (kept_tabs / "a").mkdir(parents=True)
        await _shut_down(d)
        return d

    assert asyncio.run(run()).cdp.closed == ["a"]
    assert list(kept_tabs.iterdir()) == []


def test_shutdown_closes_a_popup_opened_while_it_closes_tabs(quiet_serve):
    class _LatePopupCDP(_AttachCDP):
        async def send_raw(self, method, params=None, session_id=None):
            if method == "Target.closeTarget" and params["targetId"] == "opener":
                self.targets.append(_page("late", "opener"))
            return await super().send_raw(method, params, session_id)

    async def run():
        d = daemon.Daemon()
        d.cdp = _LatePopupCDP([_page("opener")])
        d.opened_targets.add("opener")
        await _shut_down(d)
        return d

    assert asyncio.run(run()).cdp.closed == ["opener", "late"]


def test_shutdown_closes_a_tab_still_being_created(quiet_serve):
    """A caller cancelled mid-creation must not leave an untracked tab behind."""
    class _SlowCreateCDP(_AttachCDP):
        async def send_raw(self, method, params=None, session_id=None):
            if method == "Target.createTarget":
                self.create_started.set()
                await self.release_create.wait()
            return await super().send_raw(method, params, session_id)

    async def run():
        d = daemon.Daemon()
        d.cdp = _SlowCreateCDP()
        d.cdp.create_started, d.cdp.release_create = asyncio.Event(), asyncio.Event()
        request = asyncio.create_task(d.handle({"method": "Target.createTarget", "params": {}}))
        await d.cdp.create_started.wait()
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
        closing = asyncio.create_task(_shut_down(d))
        d.cdp.release_create.set()
        await closing
        return d

    assert asyncio.run(run()).cdp.closed == ["created-1"]


def test_request_in_a_closing_tab_fails_without_replay(monkeypatch):
    """Chrome never answers it; hanging would block the idle shutdown, and a
    replay could repeat a click on another tab."""
    class _SilentCDP(_AttachCDP):
        async def send_raw(self, method, params=None, session_id=None):
            self.calls.append((method, params, session_id))
            self.sent.set()
            await asyncio.Event().wait()

    async def run():
        d = daemon.Daemon()
        d.cdp = _SilentCDP()
        d.cdp.sent = asyncio.Event()
        d.session = "closing"
        request = asyncio.create_task(d.handle({"method": "Input.dispatchMouseEvent"}))
        await d.cdp.sent.wait()
        d._record_event("Target.detachedFromTarget", {"sessionId": "other"})
        d._record_event("Target.detachedFromTarget", {"sessionId": "closing"})
        return d, await asyncio.wait_for(request, timeout=2)

    d, response = asyncio.run(run())

    assert "before Input.dispatchMouseEvent was answered" in response["error"]
    assert d.cdp.calls == [("Input.dispatchMouseEvent", {}, "closing")]


def test_opener_events_stay_out_of_the_client_event_buffer(monkeypatch):
    """Discovery runs on its own session and never reaches drain_events()."""
    class _Client(_AttachCDP):
        def __init__(self, _url):
            super().__init__([_page("user-tab")])
            self._event_registry = type("Registry", (), {})()
            self._event_registry.handle_event = self._unhandled

        async def _unhandled(self, *_args):
            return False

        async def start(self):
            pass

        async def send_raw(self, method, params=None, session_id=None):
            if method == "Target.attachToBrowserTarget":
                return {"sessionId": "browser-session"}
            return await super().send_raw(method, params, session_id)

    monkeypatch.setattr(daemon, "NAME", "default")
    monkeypatch.setattr(daemon, "REMOTE_ID", None)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    monkeypatch.setattr(daemon, "CDPClient", _Client)
    monkeypatch.setattr(daemon, "get_ws_url", lambda: "ws://127.0.0.1/devtools")
    monkeypatch.setattr(daemon, "log", lambda _message: None)

    async def run():
        d = daemon.Daemon()
        await d.start()
        emit = d.cdp._event_registry.handle_event
        await emit("Target.targetCreated", {"targetInfo": _page("popup", "user-tab")}, "browser-session")
        await emit("Target.targetCreated", {"targetInfo": _page("client-seen")}, None)
        return d

    d = asyncio.run(run())

    assert ("Target.setDiscoverTargets", {"discover": True}, "browser-session") in d.cdp.calls
    assert d.openers == {"popup": "user-tab"}
    assert [e["params"]["targetInfo"]["targetId"] for e in d.events] == ["client-seen"]


def test_delayed_stale_request_follows_recovery_during_domain_enable(monkeypatch):
    """Publish the replacement before post-attach domain setup can yield."""
    class _RecoveryWindowCDP(_FakeCDP):
        def __init__(self):
            super().__init__()
            self.slow_started = None
            self.release_slow = None
            self.enable_started = None
            self.release_enables = None

        async def send_raw(self, method, params=None, session_id=None):
            self.calls.append((method, params, session_id))
            if method == "Runtime.evaluate" and session_id == "stale-session":
                if params["expression"] == "slow":
                    self.slow_started.set()
                    await self.release_slow.wait()
                raise RuntimeError("Session with given id not found")
            if method == "Target.getTargets":
                return {"targetInfos": [
                    {"targetId": "same-tab", "url": "https://example.com", "type": "page"}
                ]}
            if method == "Target.attachToTarget":
                return {"sessionId": "replacement-session"}
            if method.endswith(".enable") and session_id == "replacement-session":
                self.enable_started.set()
                await self.release_enables.wait()
                return {}
            if method == "Runtime.evaluate" and session_id == "replacement-session":
                return {"value": params["expression"]}
            return {}

    async def run():
        d = daemon.Daemon()
        d.cdp = _RecoveryWindowCDP()
        d.cdp.slow_started = asyncio.Event()
        d.cdp.release_slow = asyncio.Event()
        d.cdp.enable_started = asyncio.Event()
        d.cdp.release_enables = asyncio.Event()
        d.session = "stale-session"
        d.target_id = "same-tab"

        slow = asyncio.create_task(d.handle({
            "method": "Runtime.evaluate", "params": {"expression": "slow"}
        }))
        await d.cdp.slow_started.wait()
        fast = asyncio.create_task(d.handle({
            "method": "Runtime.evaluate", "params": {"expression": "fast"}
        }))
        await d.cdp.enable_started.wait()
        # Recovery has attached but is still blocked enabling domains. The
        # delayed request must already be able to find the replacement.
        d.cdp.release_slow.set()
        slow_result = await slow
        d.cdp.release_enables.set()
        return d, await fast, slow_result

    monkeypatch.setattr(daemon, "NAME", "default")
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    d, fast, slow = asyncio.run(run())

    assert fast == {"result": {"value": "fast"}}
    assert slow == {"result": {"value": "slow"}}
    assert d._session_replacements == {"stale-session": "replacement-session"}


def test_tab_switch_waits_for_recovery_and_keeps_old_action_on_old_tab(monkeypatch):
    """A switch during target discovery cannot redirect the recovered action."""
    class _SwitchRaceCDP(_FakeCDP):
        def __init__(self):
            super().__init__()
            self.discovery_started = None
            self.release_discovery = None

        async def send_raw(self, method, params=None, session_id=None):
            self.calls.append((method, params, session_id))
            if (
                method == "Runtime.evaluate"
                and params.get("expression") == "old-tab-action"
                and session_id == "old-session"
            ):
                raise RuntimeError("Session with given id not found")
            if method == "Target.getTargets":
                self.discovery_started.set()
                await self.release_discovery.wait()
                return {"targetInfos": [
                    {"targetId": "old-tab", "url": "https://example.com", "type": "page"}
                ]}
            if method == "Target.attachToTarget":
                return {"sessionId": "recovered-old-session"}
            if (
                method == "Runtime.evaluate"
                and params.get("expression") == "old-tab-action"
                and session_id == "recovered-old-session"
            ):
                return {"value": "old-tab-action"}
            return {}

    async def run():
        d = daemon.Daemon()
        d.cdp = _SwitchRaceCDP()
        d.cdp.discovery_started = asyncio.Event()
        d.cdp.release_discovery = asyncio.Event()
        d.session = "old-session"
        d.target_id = "old-tab"

        request = asyncio.create_task(d.handle({
            "method": "Runtime.evaluate",
            "params": {"expression": "old-tab-action"},
        }))
        await d.cdp.discovery_started.wait()
        switch = asyncio.create_task(d.handle({
            "meta": "set_session",
            "session_id": "new-session",
            "target_id": "new-tab",
        }))
        await asyncio.sleep(0)  # let set_session wait on the recovery lock
        d.cdp.release_discovery.set()
        result, switch_result = await asyncio.gather(request, switch)
        await asyncio.sleep(0)  # let the cosmetic marker task finish
        return d, result, switch_result

    monkeypatch.setattr(daemon, "NAME", "default")
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    d, result, switch_result = asyncio.run(run())

    assert result == {"result": {"value": "old-tab-action"}}
    assert switch_result == {"session_id": "new-session"}
    assert d.session == "new-session"
    assert d.target_id == "new-tab"
    assert d._session_replacements == {"old-session": "recovered-old-session"}
    redirected = [
        (params, sid)
        for method, params, sid in d.cdp.calls
        if method == "Runtime.evaluate"
        and params.get("expression") == "old-tab-action"
        and sid == "new-session"
    ]
    assert redirected == []


def test_explicit_stale_session_is_not_redirected():
    """Explicit session requests retain their exact-session semantics."""
    class _AlwaysStaleCDP(_FakeCDP):
        async def send_raw(self, method, params=None, session_id=None):
            self.calls.append((method, params, session_id))
            raise RuntimeError("Session with given id not found")

    d = daemon.Daemon()
    d.cdp = _AlwaysStaleCDP()
    d.session = "current-session"

    result = asyncio.run(d.handle({
        "method": "Runtime.evaluate",
        "params": {"expression": "1"},
        "session_id": "explicit-stale-session",
    }))

    assert result == {"error": "Session with given id not found"}
    assert d.cdp.calls == [
        ("Runtime.evaluate", {"expression": "1"}, "explicit-stale-session")
    ]


# ---------------------------------------------------------------------------
# Idle timeout
# ---------------------------------------------------------------------------


def test_idle_timeout_seconds_default(monkeypatch):
    monkeypatch.delenv("BH_IDLE_TIMEOUT", raising=False)
    assert daemon.idle_timeout_seconds() == daemon.DEFAULT_IDLE_TIMEOUT


@pytest.mark.parametrize("raw,expected", [
    ("60", 60.0),
    ("0.25", 0.25),
    (" 300 ", 300.0),
])
def test_idle_timeout_seconds_positive(monkeypatch, raw, expected):
    monkeypatch.setenv("BH_IDLE_TIMEOUT", raw)
    assert daemon.idle_timeout_seconds() == expected


@pytest.mark.parametrize("raw", ["0", "-1", "-0.5", "off", "OFF", "false", "no", "none"])
def test_idle_timeout_seconds_disabled(monkeypatch, raw):
    monkeypatch.setenv("BH_IDLE_TIMEOUT", raw)
    assert daemon.idle_timeout_seconds() is None


@pytest.mark.parametrize("raw", ["not-a-number", "nan", "inf", "-inf"])
def test_idle_timeout_seconds_invalid_falls_back_to_default(monkeypatch, raw):
    monkeypatch.setenv("BH_IDLE_TIMEOUT", raw)
    assert daemon.idle_timeout_seconds() == daemon.DEFAULT_IDLE_TIMEOUT


async def _send_ipc(name, payload):
    """Send one JSON-line request over the daemon's live IPC endpoint."""
    def _roundtrip():
        conn, token = daemon.ipc.connect(name, timeout=2.0)
        try:
            return daemon.ipc.request(conn, token, payload)
        finally:
            conn.close()
    return await asyncio.to_thread(_roundtrip)


@pytest.fixture
def serve_runtime_dir(tmp_path):
    if daemon.ipc.IS_WINDOWS:
        yield tmp_path
    else:
        with tempfile.TemporaryDirectory(prefix="bh-", dir="/tmp") as runtime:
            yield Path(runtime)


def _setup_serve_ipc(monkeypatch, tmp_path, name="idle-test"):
    monkeypatch.setattr(daemon, "NAME", name)
    monkeypatch.setattr(daemon, "REMOTE_ID", None)
    monkeypatch.setattr(daemon.ipc, "BH_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(daemon.ipc, "_RUNTIME", tmp_path)
    monkeypatch.setattr(daemon.ipc, "BH_RUNTIME_DIR_SHARED", False)
    return name


def test_serve_exits_on_idle_timeout_and_cleans_up(monkeypatch, serve_runtime_dir, kept_tabs):
    """An idle daemon shuts down cleanly, closes its opened tab, and removes its socket."""
    name = _setup_serve_ipc(monkeypatch, serve_runtime_dir, "idle-exit")

    async def run():
        d = _fresh_daemon()
        d.stop = asyncio.Event()
        d.opened_targets.add("opened-tab-1")
        await asyncio.wait_for(daemon.serve(d, idle_timeout=0.06), timeout=2.0)
        return d

    d = asyncio.run(run())
    assert d.stop.is_set()
    assert d._shutting_down
    assert ("Target.closeTarget", {"targetId": "opened-tab-1"}, None) in d.cdp.calls
    assert d.dedicated_target_id is None
    endpoint = daemon.ipc.port_path(name) if daemon.ipc.IS_WINDOWS else daemon.ipc._sock_path(name)
    assert not endpoint.exists()


def test_serve_resets_idle_timeout_on_ipc_activity(monkeypatch, serve_runtime_dir):
    """Periodic IPC calls keep the daemon alive past the initial idle deadline."""
    name = _setup_serve_ipc(monkeypatch, serve_runtime_dir, "idle-reset")

    async def run():
        d = _fresh_daemon()
        d.stop = asyncio.Event()
        ready = asyncio.Event()
        monkeypatch.setattr(daemon, "log", lambda message: ready.set())
        task = asyncio.create_task(daemon.serve(d, idle_timeout=0.3))
        await asyncio.wait_for(ready.wait(), timeout=2.0)
        started = asyncio.get_running_loop().time()
        responses = []
        for _ in range(4):
            await asyncio.sleep(0.1)
            responses.append(await _send_ipc(name, {"meta": "ping"}))
            assert not task.done()
        assert asyncio.get_running_loop().time() - started > 0.3
        await asyncio.wait_for(task, timeout=2.0)
        return responses, d

    responses, d = asyncio.run(run())
    assert all(response["pong"] is True for response in responses)
    assert d.stop.is_set()


@pytest.mark.parametrize("barrier", ["shutting_down", "stopped"])
def test_serve_rejects_requests_after_shutdown_decision(monkeypatch, serve_runtime_dir, barrier):
    """Queued connections cannot dispatch browser work after shutdown admission closes."""
    name = _setup_serve_ipc(monkeypatch, serve_runtime_dir, "idle-admission")
    ipc_serve = daemon.ipc.serve

    async def run():
        d = _fresh_daemon()
        d.stop = asyncio.Event()
        ready = asyncio.Event()
        monkeypatch.setattr(daemon, "log", lambda message: ready.set())

        async def serve_with_shutdown(name, handler):
            async def queued_handler(reader, writer):
                if barrier == "shutting_down":
                    d._shutting_down = True
                else:
                    d.stop.set()
                await handler(reader, writer)
            await ipc_serve(name, queued_handler)

        monkeypatch.setattr(daemon.ipc, "serve", serve_with_shutdown)
        task = asyncio.create_task(daemon.serve(d, idle_timeout=None))
        try:
            await asyncio.wait_for(ready.wait(), timeout=2.0)
            response = await _send_ipc(name, {
                "method": "Runtime.evaluate",
                "params": {"expression": "1+1"},
            })
            assert response == {"error": "daemon is shutting down"}
            assert d.cdp.calls == []
        finally:
            d.stop.set()
            await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(run())


def test_serve_does_not_timeout_during_in_flight_request(monkeypatch, serve_runtime_dir):
    """A slow in-flight IPC request must finish even if it runs longer than idle_timeout."""
    name = _setup_serve_ipc(monkeypatch, serve_runtime_dir, "idle-inflight")

    class _SlowCDP(_FakeCDP):
        def __init__(self):
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def send_raw(self, method, params=None, session_id=None):
            self.calls.append((method, params, session_id))
            if method == "Runtime.evaluate":
                self.started.set()
                await self.release.wait()
                return {"value": "slow-ok"}
            return {}

    async def run():
        d = daemon.Daemon()
        d.cdp = _SlowCDP()
        d.session = "sess-1"
        d.target_id = "tab-1"
        d.stop = asyncio.Event()
        ready = asyncio.Event()
        monkeypatch.setattr(daemon, "log", lambda message: ready.set())
        serve_task = asyncio.create_task(daemon.serve(d, idle_timeout=0.3))
        await asyncio.wait_for(ready.wait(), timeout=2.0)
        req_task = asyncio.create_task(_send_ipc(name, {
            "method": "Runtime.evaluate",
            "params": {"expression": "1+1"},
        }))
        await asyncio.wait_for(d.cdp.started.wait(), timeout=2.0)
        await asyncio.sleep(0.65)
        assert not serve_task.done(), "daemon timed out while IPC request was still in flight"
        d.cdp.release.set()
        resp = await asyncio.wait_for(req_task, timeout=2.0)
        await asyncio.wait_for(serve_task, timeout=2.0)
        return resp, d

    resp, d = asyncio.run(run())
    assert resp == {"result": {"value": "slow-ok"}}
    assert d.stop.is_set()


def test_serve_disabled_idle_timeout_waits_for_shutdown(monkeypatch, serve_runtime_dir):
    """idle_timeout=None keeps the daemon alive until an explicit shutdown request."""
    name = _setup_serve_ipc(monkeypatch, serve_runtime_dir, "idle-disabled")

    async def run():
        d = _fresh_daemon()
        d.stop = asyncio.Event()
        ready = asyncio.Event()
        monkeypatch.setattr(daemon, "log", lambda message: ready.set())
        serve_task = asyncio.create_task(daemon.serve(d, idle_timeout=None))
        await asyncio.wait_for(ready.wait(), timeout=2.0)
        await asyncio.sleep(0.12)
        assert not serve_task.done()
        ping = await _send_ipc(name, {"meta": "ping"})
        stop = await _send_ipc(name, {"meta": "shutdown"})
        await asyncio.wait_for(serve_task, timeout=2.0)
        return ping, stop

    ping, stop = asyncio.run(run())
    assert ping["pong"] is True
    assert stop == {"ok": True}
