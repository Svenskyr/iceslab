# iceslab

Sets up and maintains the lab's Fedora KDE stations: installs packages,
creates a guest account that resets after every session, and puts each
station's experiment links into the Firefox and Chromium bookmark bars.

The repository checkout at `/opt/iceslab` is the installation. A systemd
timer pulls `main` every 5 minutes and re-applies it, so pushing a change here
reaches every station without touching them.

## Layout

- `py/`: the current implementation (Python, standard library only)
- `bookmarks/`: one TOML file per bookmark
- `go/`: the previous Go implementation, kept for reference

## Install a station

```bash
sudo dnf install -y git \
&& sudo git clone https://github.com/sstark-mason/iceslab /opt/iceslab \
&& sudo python3 /opt/iceslab/py/iceslab.py install
```

You'll be asked for the station ID once; it's stored in `/etc/iceslab/station`.
Reboot when the install finishes.

## Commands

```bash
sudo python3 /opt/iceslab/py/iceslab.py update   # what the timer runs
sudo python3 /opt/iceslab/py/iceslab.py apply    # re-render bookmarks without pulling
python3 /opt/iceslab/py/iceslab.py status        # station, commit, last update, bookmarks
python3 py/iceslab.py check --station 7          # validate bookmarks and preview a station
```

## Bookmarks

Each file in `bookmarks/` is one bookmark. Bookmarks are applied in file-name order.

Use a single URL. `{station}` is replaced with the station ID:

```toml
name = "My experiment"
url = "https://example.edu/room/lab?participant_label=PC{station}"
```

Use a per-station table only when the URLs can't be generated, e.g. oTree secure
room links whose `hash` differs per participant. Stations without an entry
don't get the bookmark. Keys `1` and `01` refer to the same station.

```toml
name = "martin"

[urls]
1 = "https://example.herokuapp.com/room/lab?participant_label=PC1&hash=1796f9dc"
2 = "https://example.herokuapp.com/room/lab?participant_label=PC2&hash=60ae7269"
```

Each file is checked on its own, so a broken file never affects the others.
Stations keep the last version of a broken file that worked until it's fixed;
a broken file that never worked is left out. CI runs `check` on every push and
fails if any file is invalid.

## Power and OS updates

Idle stations log out, then power off:

1. **During a session**, after 20 minutes without keyboard or mouse input, the
   session is logged out (KDE), which resets the guest home. Only input counts,
   so background jobs like the bookmark refresh, or a playing video, don't keep
   a session open. This applies to admin sessions too.
2. **At the login screen**, after 20 minutes with nobody logged in
   (`iceslab-idle.timer`), the station powers off. Before that, it downloads
   Fedora updates and installs them on the way down, while nobody can log in.
   If there are none, it just powers off. Logs: `journalctl -u iceslab-idle`.

So a station left alone powers off 40 minutes after its last use and updates
on the way. Only a station that's always switched off by hand from inside a
session misses updates.

Each Fedora release is supported for about 13 months, so once a year (after a
new release is out, around May and November) upgrade every station:

```bash
sudo dnf upgrade --refresh -y
sudo dnf system-upgrade download --releasever=<next version> -y
sudo dnf system-upgrade reboot
```

Afterwards, check one guest session before the next experiment.

## Station defaults

What a guest sees, and where it's set. Anything not listed is stock Fedora KDE.

| Default | Set in |
|---|---|
| Passwordless `guest` account (UID 1001); its home is reset to a fresh copy when the session ends | `py/scripts/create_guest_template.sh`, `py/systemd/guest-session-management.service` |
| Guest can't make the few system-wide changes that would outlive the session: lingering, cron jobs, turning networking off, installing updates or Flatpaks, power profile, login-screen name and picture, next-boot target | `py/etc/polkit-1/rules.d/10-iceslab-guest.rules`, `py/etc/cron.deny` |
| Audio muted at login | `py/systemd/guest-session-management.service` |
| Dark theme (Fedora's own dark global theme) | `py/etc/xdg/kdeglobals` |
| Reduced mouse acceleration, flat profile (Dell Universal Receiver mouse) | `py/etc/xdg/kcminputrc` |
| Bookmark bar with this station's experiment links | `bookmarks/`, rendered into both browser policies |
| Firefox: every window is private; no accounts, passwords, form history, telemetry or first-run pages; data cleared on exit; uBlock Origin installed | `py/policies/firefox.json` |
| Chromium: every window is incognito; no sign-in, sync, passwords, autofill or history | `py/policies/chromium.json` |
| Codecs, fonts, drivers and VS Code, installed once at install time | `py/scripts/install_upgrade_packages.sh` |
| Log out after 20 minutes without input | `py/etc/xdg/powerdevilrc` |
| Power off after 20 minutes at the login screen, installing updates first | `py/systemd/iceslab-idle.*`, `iceslab.py idle` |

`apply` copies `py/etc/` into `/etc` and `py/systemd/` into
`/etc/systemd/system`. It only ever adds or overwrites files there. If you
delete one from the repo, delete it on the stations too.

## Why it's built this way

The overall goal is that whoever runs the lab next has as little as possible to
maintain. So the rule is: use what Fedora and KDE already provide, and only
write code where they don't cover something.

- **Regular Fedora KDE, not an atomic spin (Kinoite) or custom bootc image.**
  A custom image would bake in the packages and give identical stations with
  rollback, but it needs a CI image build, a container registry and knowledge
  of bootc. A plain install plus one script is easier to hand over.
- **The git checkout is the installation, updated by a timer.** Changing the
  lab is a push to this repo; no station needs a visit, and `git log` is the
  change history.
- **Python standard library only.** It runs on a stock Fedora install with
  nothing extra to install or keep up to date.
- **Bookmarks and browser settings as policies, not user profiles.** Policies
  live in `/etc`, apply to every user, can't be changed by a guest, and survive
  the home reset. The same bookmark list feeds both browsers.
- **The guest home is restored from a snapshot, not cleaned up selectively.**
  Whatever a participant changes, the next participant starts from the same
  state, without having to know which files an app writes.
- **Guest lockdown is a targeted deny list, not a deny-everything rule.** The
  guest isn't an admin, and its home is reset, so the only lasting changes it
  can make are the few system actions polkit allows any logged-in user, plus
  cron. Those are refused by name. Refusing everything except an allowlist
  would also catch unknown ones, but could silently break audio, USB drives
  or video playback until each was found and allowed.
- **KDE settings as system-wide defaults in `/etc/xdg`, not scripts run at
  login.** KDE reads them by itself, so there's nothing to race with session
  startup, and a fresh guest home picks them up with no extra step. The theme
  is set as a global theme because Plasma writes the theme's defaults into the
  user's config at login, which would override a color scheme set in `/etc/xdg`.
- **Power off when idle, not sleep or hibernate.** Stations were once found
  left on and idle for a month. Hibernation isn't available on stock Fedora
  (it needs on-disk swap at least as large as RAM, and Secure Boot off, which
  these motherboards keep turning back on). Sleep leaves stations rarely
  rebooted, so kernel updates never take effect. Power-off needs no setup.
- **Log out first, then power off from the login screen.** Guests often walk
  away still logged in. Powering off from inside a session would skip the
  update step, which only runs at the login screen. Logging out also resets
  the guest home right away.
- **20 minutes is generous on purpose.** Participants can sit on an oTree wait
  page without touching the mouse; a short limit would log them out
  mid-experiment. If an experiment has longer stretches without input (e.g.
  watching a video), raise `RunScriptIdleTimeoutSec` in
  `py/etc/xdg/powerdevilrc`.
- **Updates install at idle power-off, never under a session.** Unpatched
  stations were the biggest long-term risk. An upgraded Firefox refuses to
  open pages until it's restarted, so updates are installed in dnf's offline
  mode while the station shuts down, where nobody can be logged in. No station
  ever reboots on its own while someone is using it.
- **Idle at the login screen is handled by iceslab, not systemd's
  `IdleAction`.** That setting relies on the desktop reporting idle time to
  systemd, which KDE and the login screen don't do.
- **A broken bookmark file doesn't break the lab.** Each file is validated on
  its own and stations keep the last good version, so a typo affects one link
  at worst. CI catches it on push.
