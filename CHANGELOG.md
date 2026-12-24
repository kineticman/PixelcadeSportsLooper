# Changelog

## [Unreleased]
### Added
- **Random clock view**: set the clock type to `random` to show a different clock view each time the clock comes up, never the same one twice in a row. Color and the other clock options still apply; auto-cycle is ignored while it is on.
- **Fog weather screen**: pixelweb has no fog background and shows an error, so when Open-Meteo reports fog the looper shows its own image with the temperature. Needs `fog.png` and `fog_n.png` (128x32) in `pixelcade-runtime/custom_art/`; without them the normal weather widget runs.
- **Log rotation for the Pixelcade listener**: `deploy/logrotate-pixelcade.conf` caps `pixelweb-debug.log` at 100 MB with three compressed rotations, since the file otherwise grows unbounded.
- **Auto-recovery for a missing marquee**: after a failed USB power-on the kernel stops retrying enumeration and the panel stays dark until the cable is reseated. A watchdog thread now power-cycles the port the marquee was last seen on (the software equivalent of replugging it), with backoff. It never resets the whole USB root hub automatically, since that drops every other device on the bus; the root reset stays a manual action. Toggle and timings are in the Pixelcade tab of the admin UI.

- **Quiet window for a scheduled marquee**: `pixelcade.quiet_window` describes when a smart plug powers the marquee (weekday/weekend on-times and an off-time). Outside it, the auto-recovery watchdog pauses instead of power-cycling the USB port of a marquee that is switched off. Off by default; set it in the Pixelcade tab of the admin UI.

- **Ticker logo builder and mount**: `tools/fetch_ticker_logos.py` builds bundled-style team logos from ESPN for leagues pixelweb has no art for (college football and basketball, newer MLS/NHL teams). Pixelweb reads custom logos relative to its working directory (`/app`), so `docker-compose.yml` now mounts `pixelcade-runtime/sports` at `/app/sports`; before, logos placed in the runtime folder were silently ignored.

### Changed
- **Pixelcade USB root auto-detection**: recovery root resets now target the USB root hub the detected device is attached to, falling back to the configured `pixelcade.usb_root` only when no device is present, so recovery survives moving the marquee to a different port.
- **Configuration is local state**: `app/config.json` is no longer tracked. New installations copy `app/config.example.json` and configure the app through the admin UI.
- **Repository cleanup**: removed the superseded standalone Windows/Raspberry Pi runtime, INI configuration, and vendored RetroPie installer.

### Fixed
- **Blank marquee on a filtered ticker in the morning**: the looper filtered today's ESPN games, but pixelweb draws ESPN's default scoreboard, which still shows yesterday's slate for part of the morning. A team filter built from today's games then matched nothing in pixelweb and showed "no games". The looper now reads the same default scoreboard so both agree, and ignores games more than a day from today so an off-season league's nearest slate (MLB spring training, a stale MLS final) isn't shown.
- **Blank marquee during sports tickers**: the looper now confirms pixelweb actually drew each sports ticker before waiting out that league's display window, and moves on after repeated failures instead of leaving the panel dark for a full minute when a scoreboard fetch fails. Configurable from the Pixelcade tab in the admin UI, or via `pixelcade.confirm_output_seconds` (`0` disables).
- **Weather widget never appearing**: pixelweb holds a new request while it cancels the previous widget (34% of weather requests took over 5s to be accepted, up to 21s), so the looper's 5s timeout fired almost every cycle. It then moved on immediately, cancelling the weather widget before it could draw. The weather request now allows 20s, and a read timeout is treated as a queued payload rather than a failure, so the widget keeps its display window either way.
- **Stale serial handle after a port move**: when the marquee re-enumerated under a new device name, pixelweb kept running while writing to the deleted old node, leaving the panel stuck on its startup logo. The container supervisor now restarts pixelweb when the device name changes, not just when no device is present. The auto-recovery watchdog also refreshes which port the marquee was last seen on, so its port reset follows a move.
- **Black screen during long sports windows**: pixelweb's sports ticker stops itself at its 60s refresh boundary, and if it does not resume, the panel stayed black for the rest of that league's display window (minutes, on a full college football slate). The looper now watches for output during the window and moves on after `pixelcade.output_stall_seconds` (default `15`, adjustable in the admin UI) of silence instead of waiting it out.

---

## [1.3] - 2025-08-17
### Fixed
- **ESPN date rollover**: now recalculates the YYYYMMDD date each loop and logs changes, preventing stale schedules past midnight.

### Added
- Version constants `__version__ = "1.3"` and `__version_date__ = "2025-08-17"` inside `sportslooper.py`.

---

## [1.1] - 2025-08-15
### Added
- **News module**: new INI section and code path to fetch/display news items (toggleable like other modules).

### Changed
- Updated logging to use rotating file handler (`sportslooper.log`, 1 MB, 5 backups).
- Cleaned up service install/uninstall steps to be more reliable on Windows.
- Improved error handling around Pixelcade API health check.

### Fixed
- Resolved occasional crash during startup banner display.

---

## [1.0] - 2025-08-13
### Added
- Initial release of **SportsLooper**.
- Support for live sports (MLB, NBA, NHL, NFL, WNBA, NCAA, soccer leagues).
- Weather module (ZIP code–based).
- Stock ticker module.
- Windows service wrapper (`SportsLooperService`) with install/remove/start hooks.
- Basic README and INI configuration.
