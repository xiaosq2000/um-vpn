#!/usr/bin/env python3
"""Connect to the University of Macau SSL VPN from a Linux desktop.

The portal hands its login to ADFS and Duo, which openconnect cannot drive
by itself. So um-vpn opens Chrome on the portal, reads the DSID session
cookie over the DevTools protocol once you are signed in, and passes it to
NetworkManager, whose openconnect plugin runs the tunnel without sudo. With
your UMPASS ID and password in the login keyring, it also fills in the
sign-in form, which leaves only Duo to you.

Standard library only: installing is copying this file onto PATH.
"""

import argparse
import fcntl
import getpass
import ipaddress
import json
import os
import pwd
import random
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

# The NetworkManager connection's name: GNOME shows it under VPN, and um-vpn
# finds the connection by it.
CONNECTION = "University of Macau"
DEFAULT_PORTAL = "https://sslvpn.um.edu.mo"
# Chromium-family only: the login is read over the Chrome DevTools Protocol.
BROWSERS = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
)
LOGIN_TIMEOUT = 300  # seconds to get through UMPASS and Duo
HEADLESS_TIMEOUT = 25  # seconds for a silent remembered-device attempt
HEADLESS_MFA_GRACE = 2.5  # seconds on a loaded MFA page before GUI popup
PAGE_TIMEOUT = 5  # seconds; a tab that is closing may never answer
POLL_INTERVAL = 0.3  # seconds between DevTools login polls
WAIT_RETRY_INTERVAL = 5.0  # base seconds between --wait portal retries
WAIT_RETRY_JITTER = 2.0  # max random jitter added to --wait retries
PROBE_TIMEOUT = 1.5  # shared seconds budget for status DNS RTT probes
KEEPALIVE_INTERVAL = 60  # seconds; an idle tunnel dies at about 300
DNS_PORT = 53
# The login keyring items that hold the UMPASS sign-in, one per field, so
# that `secret-tool lookup` returns one secret and nothing beside it.
KEYRING = ("service", "um-vpn")


class Error(Exception):
    """A failure worth one line to the user, not a traceback."""


class BrowserClosed(Exception):
    """Chrome went away: its window was closed, or it never started."""


def note(message):
    print(message, file=sys.stderr, flush=True)


def first_line(text):
    lines = text.strip().splitlines()
    return lines[0] if lines else "no details"


# --- configuration ---------------------------------------------------------


def effective_port(parts):
    try:
        port = parts.port
    except ValueError:
        return None
    if port is not None:
        return port
    if parts.scheme == "https":
        return 443
    if parts.scheme == "http":
        return 80
    return None


def portal_url():
    url = os.environ.get("UM_VPN_PORTAL_URL") or DEFAULT_PORTAL
    parts = urllib.parse.urlsplit(url)
    # The URL is also written into NetworkManager's secrets, one per line.
    if (
        parts.scheme != "https"
        or not parts.hostname
        or effective_port(parts) is None
        or not url.isprintable()
    ):
        raise Error(f"UM_VPN_PORTAL_URL is not an https:// URL: {url!r}")
    return url


def trusted_portal(url):
    """True when url belongs to the default portal's trusted login domain."""
    parts = urllib.parse.urlsplit(url)
    default_host = urllib.parse.urlsplit(DEFAULT_PORTAL).hostname or ""
    expected = login_domain(default_host)
    return (
        parts.scheme == "https"
        and expected is not None
        and login_domain(parts.hostname or "") == expected
    )


def normalize_proxy_url(raw):
    """Validate and normalize an opt-in UM_VPN_PROXY value for Chromium.

    Chromium rejects socks5h:// (its socks5:// already resolves DNS remotely).
    Credentials and whitespace/control characters are refused so nothing
    sensitive or malformed reaches Chrome's argv.
    """
    value = raw.strip()
    if (
        not value
        or not value.isprintable()
        or any(ch.isspace() or ch in "@;" for ch in value)
    ):
        raise Error(f"UM_VPN_PROXY is invalid: {raw!r}")
    parts = urllib.parse.urlsplit(value)
    scheme = parts.scheme.lower()
    if scheme == "socks5h":
        scheme = "socks5"
    if scheme not in ("http", "https", "socks5"):
        raise Error(f"UM_VPN_PROXY scheme must be http/https/socks5: {raw!r}")
    try:
        port = parts.port
    except ValueError:
        port = None
    if (
        not parts.hostname
        or not port
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise Error(f"UM_VPN_PROXY must be scheme://host:port: {raw!r}")
    host = parts.hostname.lower()
    if ":" in host:
        return f"{scheme}://[{host}]:{port}"
    return f"{scheme}://{host}:{port}"


def proxy_args(url):
    """Chrome proxy flags: direct by default, or opt-in split proxy for Duo."""
    raw = os.environ.get("UM_VPN_PROXY", "").strip()
    if not raw:
        return ["--no-proxy-server"]
    proxy = normalize_proxy_url(raw)
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    domain = login_domain(host)
    bypass = f"{host};*.{domain}" if domain else host
    return [f"--proxy-server={proxy}", f"--proxy-bypass-list={bypass}"]


def profile_dir():
    data = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share"
    return Path(data) / "um-vpn" / "chrome"


def find_browser():
    override = os.environ.get("UM_VPN_BROWSER")
    for name in [override] if override else BROWSERS:
        path = shutil.which(name)
        if not path:
            continue
        # Snap confinement keeps Chromium out of hidden directories such as
        # ~/.local/share, so it could never open the login profile.
        if path.startswith("/snap/"):
            raise Error(
                f"{path} is a snap, which cannot use um-vpn's login profile; "
                "install Google Chrome, or set UM_VPN_BROWSER"
            )
        return path
    if override:
        raise Error(f"UM_VPN_BROWSER not found: {override}")
    raise Error("no Chrome or Chromium found; install Google Chrome")


# --- stored sign-in --------------------------------------------------------


def secret_tool(*args, stdin=""):
    """Run secret-tool, or return None when it is not installed.

    stdin is always a pipe: on a terminal, secret-tool would prompt there.
    """
    try:
        return subprocess.run(
            ["secret-tool", *args], input=stdin.encode(), capture_output=True
        )
    except FileNotFoundError:
        return None


def keyring_get(field):
    """A stored value, or None: no item, no keyring, or no secret-tool."""
    result = secret_tool("lookup", *KEYRING, "field", field)
    if result is None or result.returncode != 0 or not result.stdout:
        return None
    # Exactly as stored: secret-tool adds a newline only on a terminal, and
    # a password that comes back changed is a failed UMPASS attempt.
    try:
        return result.stdout.decode()
    except UnicodeDecodeError:
        return None


def keyring_set(field, label, value):
    result = secret_tool(
        "store", f"--label={label}", *KEYRING, "field", field, stdin=value
    )
    if result is None:
        raise Error("secret-tool not found; install libsecret-tools")
    if result.returncode != 0:
        details = first_line(result.stderr.decode(errors="replace"))
        raise Error(f"could not write to the keyring: {details}")


def keyring_clear():
    """Delete the stored sign-in; True when there was one to delete."""
    result = secret_tool("clear", *KEYRING)
    return result is not None and result.returncode == 0


def stored_sign_in():
    """The stored (ID, password), or None."""
    user = keyring_get("username")
    # Only once there is an ID: each lookup can raise the keyring's unlock
    # prompt.
    password = keyring_get("password") if user else None
    return (user, password) if password else None


# --- browser login ---------------------------------------------------------


class DevTools:
    """The Chrome DevTools Protocol over --remote-debugging-pipe.

    Chrome reads commands on its fd 3 and answers on its fd 4, one JSON
    message per NUL-terminated record. Unlike a debugging port, a pipe is
    out of reach of every other process on the machine.
    """

    def __init__(self, to_chrome, from_chrome):
        self.to_chrome = to_chrome
        self.from_chrome = from_chrome
        self.pending = b""
        self.last_id = 0

    def call(self, method, timeout=30, session=None, **params):
        self.last_id += 1
        message = {"id": self.last_id, "method": method, "params": params}
        # A call to a tab goes down the same pipe, tagged with the session
        # that um-vpn opened on the tab.
        if session:
            message["sessionId"] = session
        try:
            os.write(self.to_chrome, json.dumps(message).encode() + b"\0")
        except BrokenPipeError:
            raise BrowserClosed from None
        deadline = time.monotonic() + timeout
        while True:
            reply = self._receive(deadline)
            if reply.get("id") != self.last_id:
                continue  # an event, or the reply to a call that timed out
            if "error" in reply:
                raise Error(f"{method}: {reply['error'].get('message')}")
            return reply.get("result", {})

    def _receive(self, deadline):
        while b"\0" not in self.pending:
            wait = max(0, deadline - time.monotonic())
            if not select.select([self.from_chrome], [], [], wait)[0]:
                raise Error("Chrome stopped responding")
            chunk = os.read(self.from_chrome, 65536)
            if not chunk:
                raise BrowserClosed
            self.pending += chunk
        message, self.pending = self.pending.split(b"\0", 1)
        return json.loads(message)

    def close(self):
        os.close(self.to_chrome)
        os.close(self.from_chrome)


def launch_chrome(browser, profile, url, headless=False, app_window=False):
    """Start Chrome on the portal, with its DevTools pipe on fds 3 and 4."""
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    commands_r, commands_w = os.pipe()
    replies_r, replies_w = os.pipe()

    def move_pipe_to_3_and_4():
        # Runs in the child, just before exec. Both ends are copied above 4
        # first, so neither dup2 can land on the other's original number.
        high_r = fcntl.fcntl(commands_r, fcntl.F_DUPFD, 5)
        high_w = fcntl.fcntl(replies_w, fcntl.F_DUPFD, 5)
        os.dup2(high_r, 3)
        os.dup2(high_w, 4)

    cmd = [
        browser,
        f"--user-data-dir={profile}",
        "--remote-debugging-pipe",
        "--no-first-run",
        "--no-default-browser-check",
        *proxy_args(url),
    ]
    if headless:
        cmd.extend(["--headless=new", url])
    elif app_window:
        cmd.append(f"--app={url}")
    else:
        cmd.extend(["--new-window", url])

    try:
        chrome = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            preexec_fn=move_pipe_to_3_and_4,
            pass_fds=(3, 4),  # keep what move_pipe_to_3_and_4 put there
            start_new_session=True,  # Ctrl-C is ours to handle, not Chrome's
        )
    except OSError as e:
        os.close(commands_w)
        os.close(replies_r)
        raise Error(f"could not start {browser}: {e.strerror}") from None
    finally:
        # Chrome has its own copies now. Holding these would keep EOF from
        # ever arriving when it exits.
        os.close(commands_r)
        os.close(replies_w)
    return chrome, DevTools(commands_w, replies_r)


def close_chrome(chrome, devtools):
    # Browser.close is a clean shutdown, which is what saves Duo's
    # remembered device to the profile, so that the next login can skip Duo.
    try:
        devtools.call("Browser.close", timeout=5)
    except (BrowserClosed, Error):
        pass
    # Chrome also exits once the pipe closes, so the kill below is only for
    # one that has hung.
    devtools.close()
    try:
        chrome.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(chrome.pid, signal.SIGKILL)
        chrome.wait()


def profile_in_use(profile, own_pid=0):
    """True when another Chrome has the profile, e.g. a window left open.

    A second Chrome on the same profile hands its window to the first and
    exits, which from here looks just like the user closing the window.
    """
    try:
        owner = os.readlink(profile / "SingletonLock")  # "<host>-<pid>"
    except OSError:
        return False
    pid = owner.rpartition("-")[2]
    if not pid.isdigit() or int(pid) == own_pid:
        return False
    return Path("/proc", pid).exists()


def host_in_domain(host, domain):
    return host == domain or host.endswith("." + domain)


def find_dsid(devtools, domain):
    """The portal's DSID cookie, read live: it is HttpOnly and never saved."""
    for cookie in devtools.call("Storage.getCookies").get("cookies", []):
        host = cookie.get("domain", "").lstrip(".")
        if (
            cookie.get("name") == "DSID"
            and host_in_domain(host, domain)
            and cookie.get("value")
        ):
            return cookie["value"]
    return None


def login_domain(host):
    """Where the sign-in may be typed: the portal's host minus one label.

    sslvpn.um.edu.mo gives um.edu.mo, which holds UM's ADFS. None for an IP
    address, and for a single label, which would take in a whole TLD.
    """
    try:
        ipaddress.ip_address(host)
    except ValueError:
        domain = host.partition(".")[2]
        return domain if "." in domain else None
    return None


# Runs in the tab, in a world of um-vpn's own that the page's scripts cannot
# reach. Returns [state, page], where page tells one document from the next.
FILL_SIGN_IN = """\
function (scheme, host, user, password) {
    "use strict";
    // location's fields cannot be redefined and === runs no page code, so
    // this holds even in the page's own world, where the call can land if
    // a new renderer process reuses the context id it names.
    if (location.protocol !== scheme || location.hostname !== host) {
        return ["elsewhere", 0];
    }
    const page = performance.timeOrigin;
    // Until then, the handler behind the button may be missing.
    if (document.readyState !== "complete") {
        return ["loading", page];
    }
    const shown = (id) => {
        const element = document.getElementById(id);
        return element && element.getClientRects().length ? element : null;
    };
    const name = shown("userNameInput");
    const secret = shown("passwordInput");
    const button = shown("submitButton");
    if (!document.getElementById("loginForm") || !name || !secret
            || !button) {
        return ["other", page];  // Duo, the portal, or a changed page
    }
    const error = document.getElementById("errorText");
    if (error && error.textContent.trim()) {
        return ["error", page];
    }
    if (typeof password !== "string") {
        return ["form", page];
    }
    name.value = user;
    secret.value = password;
    // The button, not form.submit(): its handler is UM's own, which turns
    // a bare ID into ID@um.edu.mo. A page's handlers run in the page's
    // world, even for a click from this one.
    button.click();
    return ["submitted", page];
}
"""


def call_in_page(devtools, tab, function, *args):
    """Call a JavaScript function in a tab; None when it throws.

    It runs in an isolated world, whose built-ins the page cannot replace.
    The arguments travel as values, never as script text.
    """
    session = devtools.call(
        "Target.attachToTarget",
        timeout=PAGE_TIMEOUT,
        targetId=tab,
        flatten=True,
    )["sessionId"]
    try:
        tree = devtools.call(
            "Page.getFrameTree", timeout=PAGE_TIMEOUT, session=session
        )
        world = devtools.call(
            "Page.createIsolatedWorld",
            timeout=PAGE_TIMEOUT,
            session=session,
            frameId=tree["frameTree"]["frame"]["id"],
            # Named, so that a document gets one world however many calls.
            worldName="um-vpn",
        )
        reply = devtools.call(
            "Runtime.callFunctionOn",
            timeout=PAGE_TIMEOUT,
            session=session,
            functionDeclaration=function,
            executionContextId=world["executionContextId"],
            arguments=[{"value": arg} for arg in args],
            returnByValue=True,
        )
    finally:
        try:
            devtools.call(
                "Target.detachFromTarget",
                timeout=PAGE_TIMEOUT,
                sessionId=session,
            )
        except Error:
            pass
    if "exceptionDetails" in reply:
        return None  # and never shown, in case it quotes an argument
    return reply.get("result", {}).get("value")


PORTAL_CAPACITY_ERRORS = {
    "max-sessions": "gateway concurrent session limit reached",
    "max-user-sessions": "account concurrent session limit reached",
    "license-limit": "gateway license limit reached",
}


def ivanti_blocking_url_error(raw_url, portal_url_str):
    """Static (code, message) for Ivanti capacity redirects under /dana-na/."""
    portal = urllib.parse.urlsplit(portal_url_str)
    tab = urllib.parse.urlsplit(raw_url)
    portal_host = (portal.hostname or "").lower()
    tab_host = (tab.hostname or "").lower()
    portal_port = effective_port(portal)
    if (
        not portal_host
        or portal_port is None
        or tab.scheme != portal.scheme
        or tab_host != portal_host
        or effective_port(tab) != portal_port
        or not tab.path.startswith("/dana-na/")
    ):
        return None
    for value in urllib.parse.parse_qs(tab.query).get("p", ()):
        code = value.strip().lower()
        if code in PORTAL_CAPACITY_ERRORS:
            return (
                code,
                f"{portal_host} rejected login ({code}): "
                f"{PORTAL_CAPACITY_ERRORS[code]}",
            )
    return None


def detect_portal_rejection(targets, portal_url_str):
    """Return (target_id, code, msg) only if no other HTTP(S) tab is active."""
    rejected = None
    for target in targets:
        if target.get("type") != "page":
            continue
        raw_url = target.get("url", "")
        tab = urllib.parse.urlsplit(raw_url)
        if tab.scheme not in ("http", "https") or not tab.hostname:
            continue
        err = ivanti_blocking_url_error(raw_url, portal_url_str)
        if err is None:
            return None
        if rejected is None:
            rejected = (target.get("targetId", ""), err[0], err[1])
    return rejected


def wait_retry_delay(base):
    """Delay before the next --wait retry, with bounded jitter."""
    if base <= 0:
        return 0.0
    max_jitter = min(base / 2.0, WAIT_RETRY_JITTER)
    return base + random.uniform(0.0, max_jitter)


def _with_tab_session(devtools, tab, fn):
    """Run fn(session) on an attached tab, always detaching afterwards."""
    try:
        session = devtools.call(
            "Target.attachToTarget",
            timeout=PAGE_TIMEOUT,
            targetId=tab,
            flatten=True,
        )["sessionId"]
    except Error:
        return None
    try:
        return fn(session)
    except Error:
        return None
    finally:
        try:
            devtools.call(
                "Target.detachFromTarget",
                timeout=PAGE_TIMEOUT,
                sessionId=session,
            )
        except (BrowserClosed, Error):
            pass


def _frame_loader_id(devtools, session):
    tree = devtools.call(
        "Page.getFrameTree", timeout=PAGE_TIMEOUT, session=session
    )
    return tree.get("frameTree", {}).get("frame", {}).get("loaderId")


def tab_loader_id(devtools, tab):
    """Current main-frame loaderId for tab, or None if unavailable."""
    return _with_tab_session(
        devtools, tab, lambda s: _frame_loader_id(devtools, s)
    )


def navigate_tab(devtools, tab, url):
    """Navigate tab to url and return its pre-navigation loaderId."""

    def go(session):
        before = _frame_loader_id(devtools, session)
        reply = devtools.call(
            "Page.navigate", timeout=PAGE_TIMEOUT, session=session, url=url
        )
        return None if reply.get("errorText") else before

    return _with_tab_session(devtools, tab, go)


def safe_page_location(targets):
    """Sanitized host/path of the active HTTP(S) tab, without query tokens."""
    for target in targets:
        if target.get("type") != "page":
            continue
        tab = urllib.parse.urlsplit(target.get("url", ""))
        if tab.scheme not in ("http", "https") or not tab.hostname:
            continue
        raw = f"{tab.hostname.lower()}{tab.path or '/'}"
        clean = "".join(ch for ch in raw if ch.isascii() and not ch.isspace())
        if clean:
            return clean[:120]
    return None


# Read-only check for loaded external MFA pages (no arguments, no secrets).
OBSERVE_MFA_PAGE = """\
function () {
    "use strict";
    const body = document.body;
    const text = !!(body && body.innerText && body.innerText.trim().length);
    return [document.readyState, text];
}
"""


def observe_external_targets(devtools, portal_host, allowed_domain):
    """Classify non-portal/non-ADFS tabs: error, mfa_ready, loading, none."""
    try:
        targets = devtools.call("Target.getTargets", timeout=PAGE_TIMEOUT).get(
            "targetInfos", []
        )
    except Error:
        return "none"
    saw_loading = False
    for target in targets:
        if target.get("type") != "page":
            continue
        raw_url = target.get("url", "")
        if raw_url.startswith("chrome-error://"):
            return "error"
        parts = urllib.parse.urlsplit(raw_url)
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("http", "https") or not host:
            continue
        if host == portal_host or (
            allowed_domain and host_in_domain(host, allowed_domain)
        ):
            continue
        try:
            answer = call_in_page(
                devtools, target["targetId"], OBSERVE_MFA_PAGE
            )
        except Error:
            answer = None
        if isinstance(answer, list) and len(answer) >= 2:
            if answer[0] == "complete" and answer[1]:
                return "mfa_ready"
        saw_loading = True
    return "loading" if saw_loading else "none"


def has_saved_profile(profile):
    """True once Chrome has persisted cookies (e.g. Duo remembered device)."""
    return (profile / "Default" / "Cookies").is_file() or (
        profile / "Cookies"
    ).is_file()


class SignIn:
    """Types the stored UMPASS ID and password into ADFS's form, once.

    UMPASS locks the account after a few wrong passwords, and the account
    holds email too. So the password goes to the page in one call per
    login, whatever comes of it; a form that already shows an error is left
    alone; and a password that UMPASS refuses is forgotten.
    """

    def __init__(self, devtools, url, user, password):
        parts = urllib.parse.urlsplit(url)
        self.devtools = devtools
        self.scheme = parts.scheme
        self.domain = login_domain(parts.hostname or "")
        self.user = user
        self.password = password
        self.watching = None  # (tab, page) once the password has gone out
        self.done = self.domain is None
        self.outcome = None  # "error", "refused", "fill_failed", or None

    def step(self):
        """Take one more look at the tabs; called at every poll."""
        if self.done:
            return
        try:
            tabs = self.tabs()
        except Error:
            return  # again at the next poll
        if self.watching:
            self.watch(tabs)
        else:
            self.wait(tabs)

    def tabs(self):
        """{tab: host} for the tabs whose page may be given the sign-in."""
        tabs = {}
        for target in self.devtools.call("Target.getTargets")["targetInfos"]:
            url = urllib.parse.urlsplit(target["url"])
            host = url.hostname or ""
            if (
                target["type"] == "page"
                and url.scheme == self.scheme
                and host_in_domain(host, self.domain)
            ):
                tabs[target["targetId"]] = host
        return tabs

    def ask(self, tab, host, password=None):
        """The form's [state, page] in a tab; [None, None] when unknown."""
        try:
            answer = call_in_page(
                self.devtools,
                tab,
                FILL_SIGN_IN,
                self.scheme + ":",
                host,
                self.user if password else None,
                password,
            )
        except Error:
            answer = None
        return answer or [None, None]

    def wait(self, tabs):
        for tab, host in tabs.items():
            state, page = self.ask(tab, host)
            if state == "error":
                self.outcome = "error"
                self.stop(
                    "The sign-in page already shows an error; sign in by hand."
                )
                return
            if state == "form":
                self.submit(tab, host, page)
                return

    def submit(self, tab, host, page):
        # Dropped before the call, so that nothing can send it twice.
        password, self.password = self.password, None
        state, sent = self.ask(tab, host, password)
        if state == "submitted":
            note("Filled in the stored UMPASS sign-in.")
            self.watching = (tab, sent)
        elif state is None:
            # The call failed, but the form may have gone all the same.
            self.watching = (tab, page)
        else:
            self.outcome = "fill_failed"
            self.stop("Could not fill in the sign-in; sign in by hand.")

    def watch(self, tabs):
        tab, page = self.watching
        if tab not in tabs:
            self.stop()  # closed, or gone to Duo: past the password
            return
        state, now = self.ask(tab, tabs[tab])
        if state in (None, "elsewhere", "loading"):
            return
        if now == page:
            if state == "error":
                self.refused()
            return  # still the page that sent the form
        if state in ("form", "error"):
            self.refused()  # the sign-in came back
        else:
            self.stop()  # Duo, or on to the portal: past the password

    def refused(self):
        self.outcome = "refused"
        keyring_clear()
        self.stop(
            "UMPASS did not accept the stored ID and password, so um-vpn "
            "has forgotten them.",
            "Finish in the window, then run 'um-vpn remember'.",
        )

    def stop(self, *lines):
        for line in lines:
            note(line)
        self.watching = None
        self.done = True


def _browser_attempt(
    browser,
    profile,
    url,
    timeout,
    sign_in=None,
    *,
    headless=False,
    app_window=False,
    wait=False,
):
    domain = (urllib.parse.urlsplit(url).hostname or "").lower()
    allowed = login_domain(domain)
    chrome, devtools = launch_chrome(
        browser, profile, url, headless=headless, app_window=app_window
    )
    form = SignIn(devtools, url, *sign_in) if sign_in else None
    mfa_ready_since = None
    last_location = None
    entered_sso = False
    wait_retries = 0
    retry_at = None
    pending_nav = None
    notified_slot = False
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            dsid = find_dsid(devtools, domain)
            if dsid:
                return ("dsid", dsid)
            try:
                targets = devtools.call(
                    "Target.getTargets", timeout=PAGE_TIMEOUT
                ).get("targetInfos", [])
            except Error:
                targets = []
            loc = safe_page_location(targets)
            if loc:
                last_location = loc
            if form:
                form.step()
                if headless and form.outcome in (
                    "error",
                    "refused",
                    "fill_failed",
                ):
                    return ("escalate", False, form.outcome)
            on_external = any(
                t.get("type") == "page"
                and urllib.parse.urlsplit(t.get("url", "")).scheme
                in ("http", "https")
                and (
                    urllib.parse.urlsplit(t.get("url", "")).hostname or ""
                ).lower()
                not in ("", domain)
                for t in targets
            )
            if (form and form.password is None) or on_external:
                entered_sso = True
                retry_at = None
                pending_nav = None
                if wait_retries > 0 and not notified_slot:
                    notified_slot = True
                    noun = "retry" if wait_retries == 1 else "retries"
                    note(
                        f"Portal slot opened after {wait_retries} {noun}; "
                        "signing in..."
                    )
            if not (form and form.watching and not form.done):
                rej = detect_portal_rejection(targets, url)
                if rej:
                    tab_id, code, message = rej
                    dsid = find_dsid(devtools, domain)
                    if dsid:
                        return ("dsid", dsid)
                    if wait and code == "max-sessions" and not entered_sso:
                        if pending_nav is not None:
                            nav_tab, before_lid = pending_nav
                            if (
                                nav_tab == tab_id
                                and tab_loader_id(devtools, nav_tab)
                                == before_lid
                            ):
                                time.sleep(POLL_INTERVAL)
                                continue
                            pending_nav = None
                        now = time.monotonic()
                        if retry_at is None:
                            delay = wait_retry_delay(WAIT_RETRY_INTERVAL)
                            retry_at = now + delay
                            deadline = max(deadline, now + delay + timeout)
                            if wait_retries == 0:
                                note(
                                    "Portal full (max-sessions); retrying "
                                    "every ~5s until a slot opens "
                                    "(Ctrl-C to cancel)."
                                )
                            elif wait_retries % 5 == 0:
                                note(
                                    "Still waiting for a VPN slot "
                                    f"({wait_retries} retries)..."
                                )
                        elif now >= retry_at:
                            wait_retries += 1
                            retry_at = None
                            before_lid = navigate_tab(devtools, tab_id, url)
                            pending_nav = (
                                (tab_id, before_lid) if before_lid else None
                            )
                            deadline = time.monotonic() + timeout
                        time.sleep(POLL_INTERVAL)
                        continue
                    raise Error(message)
                retry_at = None
                pending_nav = None
            if headless:
                ext = observe_external_targets(devtools, domain, allowed)
                if ext == "error":
                    return ("escalate", False, "network error")
                if ext == "mfa_ready":
                    now = time.monotonic()
                    if mfa_ready_since is None:
                        mfa_ready_since = now
                    elif now - mfa_ready_since >= HEADLESS_MFA_GRACE:
                        return ("escalate", True, "Duo approval required")
                else:
                    mfa_ready_since = None
            time.sleep(POLL_INTERVAL)
        suffix = f" (last page: {last_location})" if last_location else ""
        if headless:
            return ("escalate", True, f"headless sign-in timed out{suffix}")
        raise Error(
            f"no session from {domain} after {timeout}s; gave up{suffix}"
        )
    except BrowserClosed:
        if profile_in_use(profile, chrome.pid):
            raise Error(
                "Chrome is already running on um-vpn's profile, probably a "
                "login window left open; close it and try again"
            ) from None
        raise Error("the login window closed before you were in") from None
    finally:
        close_chrome(chrome, devtools)


def browser_login(
    browser, profile, url, timeout=LOGIN_TIMEOUT, sign_in=None, *, wait=False
):
    """Open the portal in Chrome and return the DSID once the user is in.

    sign_in, a stored (ID, password), goes into the UMPASS form. When both a
    stored sign-in and an existing login profile are present, tries a silent
    headless pass first and opens a compact --app window only if interactive
    approval or manual sign-in is needed.
    """
    app_window = False
    if sign_in and has_saved_profile(profile) and not profile_in_use(profile):
        kind, payload, *rest = _browser_attempt(
            browser,
            profile,
            url,
            min(timeout, HEADLESS_TIMEOUT),
            sign_in=sign_in,
            headless=True,
            wait=wait,
        )
        if kind == "dsid":
            return payload
        keep_sign_in = bool(payload)
        reason = rest[0] if rest else "interactive sign-in required"
        note(f"{reason}; opening login window.")
        if not keep_sign_in:
            sign_in = None
        app_window = True

    kind, dsid = _browser_attempt(
        browser,
        profile,
        url,
        timeout,
        sign_in=sign_in,
        headless=False,
        app_window=app_window,
        wait=wait,
    )
    return dsid


# --- NetworkManager --------------------------------------------------------


def nmcli(*args, pass_fds=()):
    try:
        return subprocess.run(
            ["nmcli", *args], capture_output=True, text=True, pass_fds=pass_fds
        )
    except FileNotFoundError:
        raise Error("nmcli not found; um-vpn needs NetworkManager") from None


def connection_exists():
    show = nmcli("-g", "connection.id", "connection", "show", CONNECTION)
    return show.returncode == 0


def connection_state():
    """'activated', 'activating', ... or None when the tunnel is down."""
    active = nmcli("-t", "-f", "NAME,STATE", "connection", "show", "--active")
    for line in active.stdout.splitlines():
        name, _, state = line.rpartition(":")
        if name == CONNECTION:
            return state
    return None


def create_connection(url):
    user = pwd.getpwuid(os.getuid()).pw_name
    host = urllib.parse.urlsplit(url).hostname
    result = nmcli(
        "connection",
        "add",
        "type",
        "vpn",
        "con-name",
        CONNECTION,
        "vpn-type",
        "openconnect",
        "connection.autoconnect",
        "no",
        # Private to this user, so polkit lets the desktop session manage
        # it without a password.
        "connection.permissions",
        f"user:{user}",
        # disable_udp turns ESP off, so everything crosses the TLS
        # connection that the keepalive holds open. flags=2 is "not saved":
        # NetworkManager asks for these on every connect and never writes
        # them to disk.
        "vpn.data",
        f"protocol=nc, gateway={host}, disable_udp=yes, "
        "cookie-flags=2, gateway-flags=2, gwcert-flags=2",
    )
    if result.returncode != 0:
        raise Error(
            "could not create the NetworkManager connection: "
            f"{first_line(result.stderr)}\n"
            "Is network-manager-openconnect installed?"
        )
    note(f"Created the NetworkManager connection '{CONNECTION}'.")


def disable_esp():
    """Turn ESP off on a connection made before um-vpn did so itself."""
    result = nmcli(
        "connection", "modify", CONNECTION, "+vpn.data", "disable_udp=yes"
    )
    if result.returncode != 0:
        raise Error(
            f"could not update the connection: {first_line(result.stderr)}"
        )


def connect(dsid, url):
    """Hand the cookie to NetworkManager and wait for the tunnel."""
    if not dsid.isprintable():
        raise Error("the portal's cookie has unexpected characters")
    # nmcli reads these from a file; a pipe keeps the cookie off the disk
    # and out of every process's argv. All four are given because nmcli
    # drops the whole request over a missing one, and GNOME then opens its
    # own login dialog. Empty gwcert and resolve mean the usual certificate
    # check and DNS lookup.
    secrets = (
        f"vpn.secrets.cookie:DSID={dsid}\n"
        f"vpn.secrets.gateway:{url}\n"
        "vpn.secrets.gwcert:\n"
        "vpn.secrets.resolve:\n"
    )
    read_end, write_end = os.pipe()
    os.write(write_end, secrets.encode())
    os.close(write_end)
    started = time.time()
    try:
        result = nmcli(
            "--wait",
            "60",
            "connection",
            "up",
            CONNECTION,
            "passwd-file",
            f"/dev/fd/{read_end}",
            pass_fds=(read_end,),
        )
    finally:
        os.close(read_end)
    if result.returncode != 0:
        raise Error(
            f"NetworkManager could not connect: {first_line(result.stderr)}"
            + openconnect_log(started)
        )


def openconnect_log(since):
    """openconnect's own account of a failure; nmcli rarely gives one."""
    try:
        log = subprocess.run(
            [
                "journalctl",
                "--no-pager",
                "--output=cat",
                f"--since=@{int(since)}",
                "_COMM=openconnect",
            ],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return ""
    lines = log.stdout.strip().splitlines()[-5:]
    if not lines:
        return "\nDetails: journalctl -b _COMM=openconnect"
    return "".join(f"\n  openconnect: {line}" for line in lines)


# --- keepalive -------------------------------------------------------------


def tunnel_dns():
    """The DNS servers the gateway pushed, none once the tunnel is down.

    They are inside the tunnel, so a query to one has to cross it.
    """
    show = nmcli("-g", "IP4.DNS", "connection", "show", CONNECTION)
    return show.stdout.replace("|", " ").split()


def dns_query(name, txid=None):
    """A DNS query for name's address, as it goes on the wire."""
    if txid is None:
        txid = os.urandom(2)
    header = txid + struct.pack(">HHHHH", 0x0100, 1, 0, 0, 0)
    labels = b"".join(
        bytes([len(label)]) + label for label in name.encode().split(b".")
    )
    return header + labels + b"\0" + struct.pack(">HH", 1, 1)


def probe_dns(server, name, timeout=PROBE_TIMEOUT):
    """Query server for name and verify QR=1 and TXID; return RTT in ms."""
    try:
        family = (
            socket.AF_INET6
            if ipaddress.ip_address(server).version == 6
            else socket.AF_INET
        )
    except ValueError:
        return None
    txid = os.urandom(2)
    query = dns_query(name, txid)
    target = (server, DNS_PORT)
    started = time.monotonic()
    deadline = started + timeout
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        try:
            sock.settimeout(timeout)
            sock.sendto(query, target)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                sock.settimeout(remaining)
                reply, src = sock.recvfrom(512)
                if (
                    src[:2] == target
                    and len(reply) >= 12
                    and reply[:2] == txid
                    and (reply[2] & 0x80) != 0
                ):
                    return int((time.monotonic() - started) * 1000)
        except OSError:
            return None


def probe_tunnel(url, timeout=PROBE_TIMEOUT):
    """Verify tunnel DNS health within one shared timeout budget.

    Returns ("ok", rtt_ms), ("stalled", None), or ("no-dns", None).
    """
    servers = tunnel_dns()
    if not servers:
        return ("no-dns", None)
    name = urllib.parse.urlsplit(url).hostname or ""
    deadline = time.monotonic() + timeout
    for server in servers:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        rtt = probe_dns(server, name, timeout=remaining)
        if rtt is not None:
            return ("ok", rtt)
    return ("stalled", None)


def poke_tunnel(server, name):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(5)
        try:
            sock.sendto(dns_query(name), (server, DNS_PORT))
            sock.recv(512)  # only so the answer has somewhere to land
        except OSError:
            pass  # the query crossed the tunnel, answered or not


def keepalive_lock():
    """An exclusive lock on a file, or None when another process has it."""
    path = profile_dir().parent / "keepalive.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = open(path, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return None
    return lock


def start_keepalive():
    # Detached, so it outlives this command and the terminal's Ctrl-C.
    return subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "keepalive"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd="/",
        start_new_session=True,
    )


# --- commands --------------------------------------------------------------


def cmd_status():
    state = connection_state()
    if state is None:
        print("um-vpn: disconnected")
        return
    if state != "activated":
        print(f"um-vpn: {state}")
        return
    # Only the address: for a VPN, NetworkManager's GENERAL.IP-IFACE is the
    # Wi-Fi or Ethernet device underneath, not the tunnel. Several addresses
    # come back joined by " | ".
    show = nmcli("-g", "IP4.ADDRESS", "connection", "show", CONNECTION)
    address = show.stdout.split("|")[0].strip()
    kind, rtt = probe_tunnel(portal_url())
    if kind == "stalled":
        label = f"stalled, {address}" if address else "stalled"
        print(f"um-vpn: {label} (no reply from tunnel DNS)")
        return
    base = f"um-vpn: connected, {address}" if address else "um-vpn: connected"
    print(f"{base} ({rtt} ms)" if kind == "ok" else base)


def cmd_on(wait=False):
    if connection_state() is not None:
        cmd_status()
        return
    url = portal_url()
    browser = find_browser()
    # Before the login, so a missing plugin surfaces before a Duo push.
    if connection_exists():
        disable_esp()
    else:
        create_connection(url)
    sign_in = stored_sign_in() if trusted_portal(url) else None
    if sign_in and has_saved_profile(profile_dir()):
        note("Signing in silently with stored UMPASS credentials...")
    elif sign_in:
        note(
            "Opening the portal in Chrome: um-vpn fills in your UMPASS "
            "sign-in; approve Duo if it asks."
        )
        note("The window closes by itself once you are in.")
    else:
        note(
            "Opening the portal in Chrome: sign in with UMPASS and approve "
            "Duo."
        )
        note("The window closes by itself once you are in.")
    dsid = browser_login(
        browser, profile_dir(), url, sign_in=sign_in, wait=wait
    )
    connect(dsid, url)
    start_keepalive()
    cmd_status()


def cmd_off():
    if connection_state() is None:
        note("Not connected.")
        return
    result = nmcli("connection", "down", CONNECTION)
    if result.returncode != 0:
        raise Error(f"could not disconnect: {first_line(result.stderr)}")
    # openconnect logs the session out on its way down, so the next connect
    # is a fresh login, which um-vpn fills in from the keyring.
    note("Disconnected.")


def cmd_remember():
    if not shutil.which("secret-tool"):
        raise Error("secret-tool not found; install libsecret-tools")
    if not sys.stdin.isatty():
        raise Error("remember reads the password from a terminal")
    try:
        user = input("UMPASS ID: ").strip()
        password = getpass.getpass("UMPASS password: ")
    except EOFError:
        raise Error("nothing stored") from None
    if not user or not password:
        raise Error("nothing stored: it takes both an ID and a password")
    # Cleared first, so that a store failing halfway leaves an ID on its
    # own, which is ignored, and never a new ID with an old password.
    keyring_clear()
    keyring_set("username", "um-vpn: UMPASS ID", user)
    keyring_set("password", "um-vpn: UMPASS password", password)
    note("Stored in the login keyring.")
    note("um-vpn on now fills in the UMPASS sign-in; approve Duo if it asks.")


def cmd_forget():
    profile = profile_dir()
    if profile_in_use(profile):
        raise Error("a login window is still open; close it first")
    removed = []
    if connection_exists():
        # Deleting an active connection disconnects it first.
        result = nmcli("connection", "delete", CONNECTION)
        if result.returncode != 0:
            raise Error(
                f"could not delete the connection: {first_line(result.stderr)}"
            )
        removed.append(f"the NetworkManager connection '{CONNECTION}'")
    if profile.exists():
        shutil.rmtree(profile)
        removed.append(f"the login profile {profile}")
    if keyring_clear():
        removed.append("the stored UMPASS sign-in")
    for item in removed:
        note(f"Removed {item}.")
    if not removed:
        note("Nothing to do.")


def cmd_keepalive():
    """Query the tunnel's DNS every minute until the tunnel is down.

    'on' starts this in the background. openconnect sends nothing on the
    TLS connection of an idle tunnel, and something between here and the
    gateway drops it after about five minutes without a word.
    """
    name = urllib.parse.urlsplit(portal_url()).hostname
    lock = keepalive_lock()
    if lock is None:
        return  # one is already running
    with lock:
        while connection_state() is not None:
            servers = tunnel_dns()
            if servers:
                poke_tunnel(servers[0], name)
            time.sleep(KEEPALIVE_INTERVAL)


COMMANDS = {
    "on": cmd_on,
    "off": cmd_off,
    "status": cmd_status,
    "remember": cmd_remember,
    "forget": cmd_forget,
    "keepalive": cmd_keepalive,
}


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="um-vpn",
        usage="%(prog)s [-h] command",
        description="Connect to the University of Macau SSL VPN.",
        epilog="Environment: UM_VPN_PORTAL_URL (default "
        f"{DEFAULT_PORTAL}), UM_VPN_BROWSER (a Chrome or Chromium to use), "
        "UM_VPN_PROXY (optional proxy for Duo while keeping portal direct).",
    )
    commands = parser.add_subparsers(dest="command", metavar="command")
    on_parser = commands.add_parser(
        "on", help="sign in through Chrome and connect"
    )
    on_parser.add_argument(
        "--wait",
        action="store_true",
        help="keep retrying while the portal reports max-sessions",
    )
    commands.add_parser("off", help="disconnect, ending the portal session")
    commands.add_parser("status", help="show whether the tunnel is up")
    commands.add_parser(
        "remember",
        help="store your UMPASS ID and password in the login keyring",
    )
    commands.add_parser(
        "forget",
        help="delete the NetworkManager connection, the login profile and "
        "the stored sign-in",
    )
    # Started by 'on'. Without a help= it stays out of the help.
    commands.add_parser("keepalive")
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    try:
        if args.command == "on":
            cmd_on(wait=args.wait)
        else:
            COMMANDS[args.command]()
    except Error as e:
        note(f"um-vpn: {e}")
        return 1
    except KeyboardInterrupt:
        note("um-vpn: cancelled")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
