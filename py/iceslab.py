#!/usr/bin/env python3
"""iceslab: set up and maintain experiment-lab stations.

Standard library only, so it runs on a stock Fedora install. The repository
checkout at /opt/iceslab *is* the installation; `update` pulls it from GitHub.

Commands:
  install   First-time setup of a station (root).
  update    Pull the latest repo state, then apply it (root; run by a timer).
  apply     Render bookmarks into the browser policies and sync systemd units (root).
  check     Validate every bookmark file; optionally preview a station's bookmarks.
  status    Show station ID, repo commit and last successful update.
  idle      Power off after 20 minutes with nobody logged in (root; run by a timer).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import tomllib
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

PY_DIR = Path(__file__).resolve().parent
REPO_DIR = PY_DIR.parent
BOOKMARKS_DIR = REPO_DIR / "bookmarks"
SCRIPTS_DIR = PY_DIR / "scripts"
UNITS_DIR = PY_DIR / "systemd"
ETC_FILES_DIR = PY_DIR / "etc"  # mirrored into /etc
POLICY_TEMPLATES_DIR = PY_DIR / "policies"

INSTALL_DIR = Path("/opt/iceslab")
STATION_FILE = Path("/etc/iceslab/station")
LEGACY_STATION_FILE = INSTALL_DIR / ".station_id"  # written by the Go version
STATE_DIR = Path("/var/lib/iceslab")
LAST_UPDATE_FILE = STATE_DIR / "last-update"
PACKAGES_MARKER = STATE_DIR / "packages-installed"
LAST_GOOD_FILE = STATE_DIR / "last-good-bookmarks.json"
SYSTEMD_DIR = Path("/etc/systemd/system")
ETC_DIR = Path("/etc")
GUEST_USER = "guest"  # created by scripts/create_guest_template.sh
GUEST_LINGER_FILE = Path("/var/lib/systemd/linger") / GUEST_USER
# Timers every station runs; `apply` enables any that aren't, so new ones reach
# stations that were installed before they existed.
TIMERS = ("iceslab-update.timer", "iceslab-idle.timer")

# Power off after this long with nobody logged in. Inside a session, KDE does
# the same after the same time without input (py/etc/xdg/powerdevilrc).
IDLE_POWEROFF_SEC = 20 * 60
NO_USER_SINCE_FILE = Path("/run/iceslab/no-user-since")  # /run is cleared at boot

# Browser -> (policy template in the repo, installed policy file)
POLICIES = {
    "firefox": (POLICY_TEMPLATES_DIR / "firefox.json", Path("/etc/firefox/policies/policies.json")),
    "chromium": (POLICY_TEMPLATES_DIR / "chromium.json", Path("/etc/chromium/policies/managed/policies.json")),
}

PLACEHOLDER = "{station}"
GIT_BRANCH = "main"

log = logging.getLogger("iceslab")


class IcesError(Exception):
    """An error that should stop the command with a readable message."""


# --------------------------------------------------------------------------
# Station ID
# --------------------------------------------------------------------------

def normalize_station(value: str) -> str:
    """Canonical form used for table lookups: "01" and "1" are the same station."""
    value = value.strip()
    return str(int(value)) if value.isdigit() else value


def validate_station(value: str) -> str:
    value = value.strip()
    if not value:
        raise IcesError("station ID must not be empty")
    if any(ch.isspace() for ch in value):
        raise IcesError(f"station ID {value!r} must not contain whitespace")
    return value


def read_station() -> str | None:
    try:
        return validate_station(STATION_FILE.read_text())
    except FileNotFoundError:
        return None


def prompt_station(default: str | None) -> str:
    hint = f" [{default}]" if default else ""
    while True:
        answer = input(f"Station ID (e.g. 1, 2, ... 27){hint}: ").strip() or (default or "")
        try:
            return validate_station(answer)
        except IcesError as e:
            print(e)


# --------------------------------------------------------------------------
# Bookmarks
# --------------------------------------------------------------------------

@dataclass
class Bookmark:
    source: str  # file name, for messages
    name: str
    template: str | None = None  # single URL, may contain {station}
    table: dict[str, str] | None = None  # normalized station -> URL


def _check_url(url: str) -> None:
    parts = urlsplit(url.replace(PLACEHOLDER, "1"))
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise IcesError(f"URL must start with http:// or https://: {url!r}")


def parse_bookmark(path: Path) -> Bookmark:
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise IcesError(f"invalid TOML: {e}") from None

    unknown = set(data) - {"name", "url", "urls"}
    if unknown:
        raise IcesError(f"unknown keys: {', '.join(sorted(unknown))}")

    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise IcesError("'name' must be a non-empty string")

    if ("url" in data) == ("urls" in data):
        raise IcesError("set exactly one of 'url' (template) or 'urls' (per-station table)")

    if "url" in data:
        url = data["url"]
        if not isinstance(url, str):
            raise IcesError("'url' must be a string")
        _check_url(url)
        return Bookmark(path.name, name, template=url)

    urls = data["urls"]
    if not isinstance(urls, dict) or not urls:
        raise IcesError("'urls' must be a non-empty table of station = URL")
    table: dict[str, str] = {}
    for key, url in urls.items():
        if not isinstance(url, str):
            raise IcesError(f"URL for station {key!r} must be a string")
        _check_url(url)
        station = normalize_station(key)
        if station in table:
            raise IcesError(f"station {key!r} is listed more than once")
        table[station] = url
    return Bookmark(path.name, name, table=table)


def load_bookmarks(directory: Path | None = None) -> tuple[list[Bookmark], dict[str, str]]:
    """Parse every bookmark file independently.

    Returns (valid bookmarks, {file name: error}). A bad file never affects
    the others; see `with_last_good` for what happens to the bad one."""
    directory = directory or BOOKMARKS_DIR
    if not directory.is_dir():
        raise IcesError(f"bookmarks directory not found: {directory}")
    bookmarks, errors = [], {}
    for path in sorted(directory.iterdir()):
        if path.name.startswith("."):
            continue
        if path.suffix != ".toml" or not path.is_file():
            errors[path.name] = "not a .toml file"
            continue
        try:
            bookmarks.append(parse_bookmark(path))
        except IcesError as e:
            errors[path.name] = str(e)
    return bookmarks, errors


def with_last_good(bookmarks: list[Bookmark], errors: dict[str, str]) -> tuple[list[Bookmark], list[str]]:
    """Replace each broken file with the last version of it that parsed, so a
    typo in one file keeps that bookmark as it was instead of removing it.

    Returns (bookmarks in file-name order, files kept at their last good version).
    Files deleted from the repo drop out of the cache."""
    try:
        cache = {k: Bookmark(**v) for k, v in json.loads(LAST_GOOD_FILE.read_text()).items()}
    except (FileNotFoundError, ValueError, TypeError, AttributeError):
        cache = {}
    kept = {name: cache[name] for name in errors if name in cache}
    merged = sorted([*bookmarks, *kept.values()], key=lambda b: b.source)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    write_if_changed(LAST_GOOD_FILE, json.dumps({b.source: asdict(b) for b in merged}, indent=2) + "\n")
    return merged, sorted(kept)


def render_bookmarks(bookmarks: list[Bookmark], station: str) -> tuple[list[dict], list[str]]:
    """Return (ManagedBookmarks entries, names skipped because the station has no entry)."""
    entries, skipped = [], []
    for b in bookmarks:
        if b.table is not None:
            url = b.table.get(normalize_station(station))
            if url is None:
                skipped.append(b.name)
                continue
        else:
            url = b.template
        entries.append({"name": b.name, "url": url.replace(PLACEHOLDER, quote(station, safe=""))})
    return entries, skipped


# --------------------------------------------------------------------------
# Writing system files
# --------------------------------------------------------------------------

def write_if_changed(path: Path, content: str, mode: int = 0o644) -> bool:
    """Atomically replace `path` if its content differs. Readers (e.g. a running
    browser) only ever see the old file or the new one, never a partial write."""
    try:
        if path.read_text() == content:
            return False
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.iceslab-tmp")
    tmp.write_text(content)
    tmp.chmod(mode)
    os.replace(tmp, path)
    return True


def build_policy(browser: str, entries: list[dict]) -> str:
    template, _ = POLICIES[browser]
    policy = json.loads(template.read_text())
    target = policy["policies"] if browser == "firefox" else policy
    target["ManagedBookmarks"] = entries
    return json.dumps(policy, indent=2) + "\n"


def sync_tree(src: Path, dest: Path) -> list[str]:
    """Copy every file under `src` to the same relative path under `dest`.
    Returns the relative paths that changed. Files are never deleted."""
    return [
        str(rel)
        for f in sorted(src.rglob("*"))
        if f.is_file() and write_if_changed(dest / (rel := f.relative_to(src)), f.read_text())
    ]


def sync_units() -> list[str]:
    # Units, and drop-in directories (name.service.d/) if any are added
    changed = sync_tree(UNITS_DIR, SYSTEMD_DIR)
    if changed:
        run(["systemctl", "daemon-reload"])
    return changed


def ensure_timers_enabled() -> None:
    for timer in TIMERS:
        if subprocess.run(["systemctl", "is-enabled", "--quiet", timer]).returncode != 0:
            run(["systemctl", "enable", "--now", timer])
            log.info("enabled %s", timer)


def user_logged_in() -> bool:
    """True if anyone has a session: a desktop login or ssh. The login screen
    itself (class "greeter") and per-user service managers don't count."""
    out = subprocess.run(["loginctl", "list-sessions", "--json=short"],
                         check=True, capture_output=True, text=True).stdout
    return any(s.get("class") == "user" for s in json.loads(out or "[]"))


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    log.debug("running: %s", " ".join(cmd))
    return subprocess.run(cmd, check=True, **kwargs)


def git(*args: str, timeout: int = 120) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    result = subprocess.run(
        ["git", "-C", str(REPO_DIR), *args],
        check=True, capture_output=True, text=True, timeout=timeout, env=env,
    )
    return result.stdout.strip()


def require_root() -> None:
    if os.geteuid() != 0:
        raise IcesError("this command must be run as root (sudo)")


def require_install_dir() -> None:
    # `update` runs `git reset --hard`; never do that to a development checkout.
    if REPO_DIR != INSTALL_DIR:
        raise IcesError(f"this command only runs from {INSTALL_DIR}, not {REPO_DIR}")


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def cmd_apply(_args) -> None:
    require_root()
    station = read_station()
    if station is None:
        raise IcesError(f"no station ID in {STATION_FILE}; run `install` first")

    bookmarks, errors = load_bookmarks()
    bookmarks, kept = with_last_good(bookmarks, errors)
    for source, error in errors.items():
        fallback = "keeping its last good version" if source in kept else "skipped (no earlier good version)"
        log.warning("%s: %s; %s", source, error, fallback)

    entries, skipped = render_bookmarks(bookmarks, station)
    for name in skipped:
        log.info("bookmark %r has no URL for station %s; skipped", name, station)

    for browser in POLICIES:
        _, dest = POLICIES[browser]
        if write_if_changed(dest, build_policy(browser, entries)):
            log.info("updated %s", dest)

    for name in sync_tree(ETC_FILES_DIR, ETC_DIR):
        log.info("updated %s", ETC_DIR / name)

    for name in sync_units():
        log.info("updated unit %s", name)

    ensure_timers_enabled()

    # The polkit rule stops the guest from turning lingering on; undo it if it
    # was turned on before the rule existed (it would stop the home reset).
    if GUEST_LINGER_FILE.exists():
        run(["loginctl", "disable-linger", GUEST_USER])
        log.info("disabled lingering for %s", GUEST_USER)

    log.info("applied %d bookmarks for station %s", len(entries), station)
    if errors:
        # Everything else is applied; fail so the unit shows up as failed in `systemctl status`.
        raise IcesError(f"{len(errors)} invalid bookmark file(s), see warnings above")


def cmd_update(_args) -> None:
    require_root()
    require_install_dir()
    try:
        git("fetch", "--quiet", "origin", GIT_BRANCH)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        stderr = getattr(e, "stderr", "") or ""
        raise IcesError(f"git fetch failed: {stderr.strip() or e}") from None

    head, remote = git("rev-parse", "HEAD"), git("rev-parse", f"origin/{GIT_BRANCH}")
    if head != remote:
        git("reset", "--quiet", "--hard", f"origin/{GIT_BRANCH}")
        log.info("updated %s -> %s", head[:7], remote[:7])

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LAST_UPDATE_FILE.write_text(datetime.now(timezone.utc).isoformat(timespec="seconds") + "\n")

    # Apply with a fresh interpreter so the newly pulled code is the code that runs.
    os.execv(sys.executable, [sys.executable, str(PY_DIR / "iceslab.py"), "apply"])


def cmd_idle(_args) -> None:
    """Run every minute by iceslab-idle.timer. After IDLE_POWEROFF_SEC with
    nobody logged in, install updates and power off.

    Updates are downloaded first and installed by dnf5's offline mode, on the
    way down, where nobody can log in. Installing them under a running session
    would make Firefox refuse to open pages until it's restarted."""
    require_root()
    if user_logged_in():
        NO_USER_SINCE_FILE.unlink(missing_ok=True)
        return
    now = datetime.now(timezone.utc)
    try:
        since = datetime.fromisoformat(NO_USER_SINCE_FILE.read_text().strip())
    except (FileNotFoundError, ValueError):
        write_if_changed(NO_USER_SINCE_FILE, now.isoformat(timespec="seconds") + "\n")
        return
    if (now - since).total_seconds() < IDLE_POWEROFF_SEC:
        return

    log.info("nobody logged in since %s; downloading updates before powering off",
             since.isoformat(timespec="minutes"))
    downloaded = subprocess.run(["dnf", "upgrade", "--offline", "--refresh", "-y", "--quiet"]).returncode == 0
    if user_logged_in():
        # Someone logged in during the download; the stored updates are
        # installed at the next idle power-off.
        log.info("someone logged in; not powering off")
        return
    # Installs the stored updates, then powers off. Fails if there are none.
    if downloaded and subprocess.run(["dnf", "offline", "reboot", "--poweroff", "-y"]).returncode == 0:
        return
    log.info("no updates to install; powering off")
    # Respect anything that blocks shutdown, e.g. an admin's running job; retried next minute.
    run(["systemctl", "poweroff", "--check-inhibitors=yes"])


def cmd_install(_args) -> None:
    require_root()
    require_install_dir()

    station = read_station()
    if station is None:
        legacy = LEGACY_STATION_FILE.read_text().strip() if LEGACY_STATION_FILE.exists() else None
        station = prompt_station(legacy)
        write_if_changed(STATION_FILE, station + "\n")
    log.info("station ID: %s (stored in %s)", station, STATION_FILE)

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if PACKAGES_MARKER.exists():
        log.info("packages already installed; skipping (delete %s to rerun)", PACKAGES_MARKER)
    else:
        log.info("installing and upgrading packages")
        run(["bash", str(SCRIPTS_DIR / "install_upgrade_packages.sh")])
        PACKAGES_MARKER.write_text(datetime.now(timezone.utc).isoformat(timespec="seconds") + "\n")

    log.info("creating guest user and home template")
    run(["bash", str(SCRIPTS_DIR / "create_guest_template.sh")])

    cmd_apply(_args)

    run(["systemctl", "enable", "guest-session-management.service"])  # timers: enabled by apply
    log.info("install complete; reboot to finish applying package and firmware updates")


def cmd_check(args) -> None:
    bookmarks, errors = load_bookmarks()
    print(f"{len(bookmarks)} bookmark files OK")
    for source, error in errors.items():
        print(f"INVALID {source}: {error}")
    for station in args.station or []:
        station = validate_station(station)
        entries, skipped = render_bookmarks(bookmarks, station)
        print(f"\nstation {station}:")
        for e in entries:
            print(f"  {e['name']}: {e['url']}")
        for name in skipped:
            print(f"  {name}: (no URL for this station)")
    if errors:
        raise IcesError(f"{len(errors)} invalid bookmark file(s)")


def cmd_status(_args) -> None:
    print(f"station:     {read_station() or '(not set)'}")
    try:
        print(f"commit:      {git('log', '-1', '--format=%h %cd', '--date=iso')}")
    except (subprocess.CalledProcessError, FileNotFoundError):
        print("commit:      (not a git checkout)")
    last = LAST_UPDATE_FILE.read_text().strip() if LAST_UPDATE_FILE.exists() else "(never)"
    print(f"last update: {last}")
    timer = subprocess.run(["systemctl", "is-active", "iceslab-update.timer"],
                           capture_output=True, text=True).stdout.strip()
    print(f"timer:       {timer or 'unknown'}")
    _, firefox = POLICIES["firefox"]
    try:
        entries = json.loads(firefox.read_text())["policies"].get("ManagedBookmarks", [])
        print("bookmarks:")
        for e in entries:
            print(f"  {e['name']}: {e['url']}")
    except (FileNotFoundError, KeyError, json.JSONDecodeError):
        print(f"bookmarks:   (could not read {firefox})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="iceslab", description=__doc__.split("\n\n")[0])
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("install", help="first-time setup of this station").set_defaults(func=cmd_install)
    sub.add_parser("update", help="pull the latest repo state and apply it").set_defaults(func=cmd_update)
    sub.add_parser("apply", help="render bookmarks and sync systemd units").set_defaults(func=cmd_apply)
    check = sub.add_parser("check", help="validate bookmark files")
    check.add_argument("--station", action="append", help="preview bookmarks for this station (repeatable)")
    check.set_defaults(func=cmd_check)
    sub.add_parser("status", help="show this station's state").set_defaults(func=cmd_status)
    sub.add_parser("idle", help="power off if nobody has logged in for 20 minutes").set_defaults(func=cmd_idle)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s: %(message)s")
    try:
        args.func(args)
    except IcesError as e:
        log.error("%s", e)
        return 1
    except subprocess.CalledProcessError as e:
        log.error("command failed (exit %s): %s", e.returncode, " ".join(map(str, e.cmd)))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
