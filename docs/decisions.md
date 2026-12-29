# Design decisions

Why um-vpn is built the way it is, and what was tried instead. Newest first.

## 2026-12: opt-in `--wait` retry for `max-sessions`

Checked on 2026-12-29:

- **Reuse the running Chrome via CDP `Page.navigate`:** `um-vpn on --wait`
  retries only Ivanti's `max-sessions` redirect every 5–7 s (5 s base plus up to
  2 s jitter) inside the existing browser instead of restarting Chrome or adding
  an HTTP client dependency. Recording the main frame's `loaderId` before
  `Page.navigate` prevents re-triggering on the previous document while the 302
  chain is still in flight.
- **Stop retrying once SSO begins:** As soon as any tab leaves the portal host
  (ADFS/Duo) or credentials are submitted, `--wait` never retries a later
  `max-sessions` bounce, avoiding duplicate password submissions or Duo pushes.
  Non-transient rejections (`max-user-sessions`, `license-limit`) fail at once.

## 2026-12: headless fast-path, opt-in Duo proxy, and verified status RTT

Checked on 2026-12-01:

- **Silent headless sign-in when a profile already exists:** Once Chrome has
  saved Duo's remembered-device cookies in the profile (`Default/Cookies`) and
  credentials are stored in the keyring, `um-vpn on` tries `--headless=new`
  first and opens a compact `--app=` window only if Duo displays a loaded
  interactive prompt or ADFS reports an error. Stored credentials are loaded
  only for portals under `um.edu.mo`, never for an untrusted
  `UM_VPN_PORTAL_URL`.
- **Opt-in `UM_VPN_PROXY`:** Direct login (`--no-proxy-server`) stays the
  default because the tunnel connects directly. When `UM_VPN_PROXY` is set,
  Chrome gets `--proxy-server` paired with `--proxy-bypass-list` covering the
  portal and `*.um.edu.mo` (`socks5h://` is normalized to `socks5://` for
  Chromium) so Duo can traverse a proxy while portal and ADFS stay direct.
- **Verified DNS RTT in `status`:** `um-vpn status` sends a DNS query with a
  random transaction ID to the tunnel's pushed DNS servers and requires a
  matching `QR=1` response within a shared 1.5 s budget, reporting either live
  RTT or `stalled`. Default `disable_udp=yes` remains for zero-sudo users.

## 2026-09: pixi manages the project

pixi replaces uv for development, and `pixi global install --git` installs
um-vpn with its own Python and `secret-tool`. Checked on 2026-09-26 with pixi
0.80:

- pixi installs conda packages, so an install can bring `secret-tool` from
  conda-forge's `libsecret`. The `um-vpn` command that pixi exposes puts its
  environment's `bin` on `PATH`, where um-vpn finds `secret-tool`. uv installs
  Python packages only, so its installs needed `libsecret-tools` from apt.
- `network-manager-openconnect` still comes from apt, because the system's
  NetworkManager loads it as a plugin.
- `pixi global install --git` builds um-vpn from `pyproject.toml` with
  `pixi-build-python`, which needs the `pixi-build` preview. An install from git
  gets its own copy of `um_vpn.py`. An install with `--path` is editable and
  runs the checkout's file.
- The curl install stays. It is one file that needs only the standard library,
  plus `libsecret-tools` from apt for the stored sign-in.
- For development, pixi provides pytest and pre-commit from conda-forge. The
  tests import `um_vpn` from the checkout (`pythonpath = ["."]`), so nothing is
  installed into the environment.

## 2026-09: the UMPASS sign-in from the keyring

`um-vpn remember` stores the UMPASS ID and password in the login keyring, and
`um-vpn on` types them into UM's ADFS form and submits it.

- UM's ADFS page hides **Keep me signed in**
  (`<div id="kmsiArea" style="display:none">`, checked on 2026-09-26), so the
  ADFS sign-in lasts only as long as the browser runs. um-vpn starts a new
  Chrome for every connect, so without a stored sign-in, every connect asks for
  the ID and password.
- UMPASS locks the account, which also holds email, after a few wrong passwords.
  So the password goes to the page in one DevTools call per connect, whatever
  that call returns. A form that already shows an error is never filled, and a
  password that ADFS refuses is deleted from the keyring, so that no later
  connect tries it again.
- The first new page after the submit decides. If it is the sign-in form again,
  ADFS refused the password. A later return to the form, for example after a
  failed Duo prompt, is not blamed on the stored password.
- The password goes only into ADFS's own form (`#loginForm`, `#userNameInput`,
  `#passwordInput`), on a page with the portal's scheme and a host under the
  portal's host minus its first label (`um.edu.mo`). A portal at an IP address,
  or one that leaves a single label, gets no autofill.
- The script runs in an isolated world, whose built-ins the page cannot replace.
  In the same call as the fill, it compares `location.protocol` and
  `location.hostname` with the exact host um-vpn expects, using only `===`. The
  check holds even if a reused context id sends the call to the page's own
  world.
- The script clicks the **Sign in** button instead of submitting the form, so
  UM's own handler runs. That handler adds `@um.edu.mo` to a bare ID.
- The ID and password travel as arguments of a DevTools call over the private
  pipe, never in argv, the environment or the script's source.
- `secret-tool` stores and reads the items. It comes from `libsecret-tools`,
  which Ubuntu does not install by default, or from conda-forge's `libsecret` in
  a pixi install. `gdbus` would need the password on its command line to store
  it, and a D-Bus client written with the standard library would take several
  hundred lines.
- The items (`service=um-vpn`, `field=username` or `field=password`) are the
  ones the bash version used, so items it stored still work.
- Chrome's password manager fills the form but does not submit it. A `gpg` file
  or `pass` only trades one unlock prompt for another.

## 2026-09: ESP off, and a keepalive

With ESP on and no keepalive, the tunnel stops passing traffic about five
minutes after a connect and recovers by itself about sixteen minutes later. So
um-vpn turns ESP off and keeps a small process running that sends one DNS query
through the tunnel every minute. Measured on 2026-09-26 with openconnect 9.12
and network-manager-openconnect 1.2.10:

- While ESP carries the traffic, the TLS connection to the gateway carries
  nothing. About 300 seconds after the connect, the gateway stopped answering
  ESP, and by then the TLS connection was dead too. Data sent on it was never
  acknowledged, and no FIN or RST ever arrived. Of the sessions logged since the
  rewrite that lasted more than six minutes, seven lost ESP between 5:00 and
  5:27 after the connect, and four lost it sooner.
- openconnect sends no keepalive on the TLS connection of the `nc` protocol.
  That code sits behind `#if 0 /* Not understood for Juniper yet */`, still so
  after 9.21, and openconnect never turns on TCP keepalive. So it moved the
  traffic onto the dead connection, and nothing noticed until the kernel stopped
  retransmitting (`tcp_retries2`), about 1000 seconds later. openconnect then
  reconnected with the same cookie. The gateway's session had not expired, and
  the gateway never sent the idle timeout message that openconnect reports.
- With ESP off and one query a minute, the tunnel stayed up through a 20-minute
  test. For the first ten minutes it carried nothing but the queries, and the
  TLS connection never retransmitted. It then carried a download of about 840 MB
  at about 28 Mbit/s.
- Either change alone is not enough. With ESP on, the queries travel over ESP
  and the TLS connection still sits idle. With ESP off and no queries, the
  tunnel dies after any five minutes without traffic.
- `um-vpn on` starts the process as `um-vpn keepalive`, detached from the
  terminal. It asks the first DNS server that the gateway pushed for the
  portal's own address, and exits once NetworkManager no longer lists the
  tunnel. A lock file keeps it to one process.
- Everything crosses one TCP connection, which handles packet loss worse than
  ESP does.
- Lowering `tcp_retries2` would shorten the outage, but it needs root and
  changes every TCP connection on the machine.
- Where the five-minute limit sits, in the home network or in front of the
  gateway, is unknown. All of the measured sessions ran on the same home Wi-Fi.

## 2026-09: one Python file on NetworkManager

um-vpn replaced a bash script that ran `sudo openconnect` itself, plus a Python
helper that read the cookie over a DevTools port. Much of that code dealt with
problems the design created, and the choices below remove them.

- **NetworkManager runs the tunnel, not `sudo openconnect`.** Its polkit rules
  let the desktop user connect without a password. It owns the openconnect
  process, so there is no root-owned PID file in the home directory, no `/proc`
  probing and no teardown script. It sets routes and DNS, and it puts the tunnel
  in GNOME's quick settings. Tried on 2026-09-24 with NetworkManager 1.54 and
  network-manager-openconnect 1.2.10: the tunnel was up in about a second. UM
  pushes 7 routes and leaves the default route alone, so it is a split tunnel.
  - nmcli takes the cookie from a `passwd-file`, which um-vpn feeds through a
    pipe. nmcli gives up on the whole request if any secret it asks for is
    missing, so `gwcert` and `resolve` are passed empty. Otherwise GNOME opens
    NetworkManager's own login dialog, which cannot do UM's login.
  - nmcli reports a refused cookie only as "Unknown reason", so um-vpn quotes
    openconnect's own lines from the journal.
- **No cookie cache.** Disconnecting makes openconnect log the session out, and
  NetworkManager disconnects on suspend too, so a saved cookie would almost
  never work again. Every connect signs in afresh, and the cookie is never
  written to disk.
- **DevTools over a pipe, not a port.** With `--remote-debugging-pipe`, only
  um-vpn can talk to Chrome. The port it replaces was open to every local
  process while the login window was up, and it needed a hand-written WebSocket
  client.
- **The login goes direct.** Chrome starts with `--no-proxy-server`, because the
  tunnel connects to the gateway directly and ignores desktop proxies. Without
  it, users behind a proxy have to switch the proxy off around each connect.
- **One Python file, standard library only.** Python 3 is on every Ubuntu
  desktop, so the file installs by being copied. A Go binary would be as easy to
  hand out, but it would need a full port and a build step.
- **Tests instead of warnings.** Headless Chrome against a stand-in portal and
  ADFS checks the login and the sign-in. A fake nmcli checks what reaches
  NetworkManager, and that the cookie never lands on a command line. A fake
  secret-tool keeps every test away from the real keyring.

## 2026-07, re-checked 2026-08: how to authenticate at all

`https://sslvpn.um.edu.mo` redirects straight to ADFS over SAML, with Duo as an
ADFS MFA adapter.

- **Official Ivanti client:** no package for Ubuntu 26.04.
- **`openconnect --protocol=nc` with a username and password:** impossible. `nc`
  cannot follow the SAML redirect, and `--external-browser` only works for
  `anyconnect` and `gp`.
- **`openconnect --protocol=pulse`, OpenConnect 9.12 from apt:** rejected in the
  handshake with
  `errorType=6 errorString=clientCapabilities key or value not present`. Gateway
  firmware updated after CVE-2025-0282 requires an attribute that 9.12 does not
  send.
- **`--protocol=pulse` from OpenConnect's git master:** passes the handshake,
  then fails with `Authentication failure: Code 0x00`, whatever `--useragent` or
  `--os` claim. Most likely a server-side realm policy, such as a minimum client
  version or Host Checker.
- **`--protocol=pulse --cookie <DSID>`:** rejected the same way.
- **Reading `DSID` from Chrome's cookie database:** unreliable. It is an
  HttpOnly session cookie that may never be written to disk, and what is written
  is encrypted with a key from the keyring.
- **NetworkManager's openconnect plugin with its own login dialog:** its
  embedded WebKit window was an unknown against Duo's Universal Prompt.
  NetworkManager runs the tunnel instead, with um-vpn doing the login.
- **`--protocol=nc` with a `DSID` taken from a browser login:** works, even with
  stock OpenConnect 9.12, because the legacy protocol skips the newer client
  policy checks. Everything in um-vpn follows from this.
