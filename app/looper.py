import requests
import time
import logging
import os
import json
import glob
import random
import threading
from datetime import datetime, timedelta

import tenacity
from PIL import Image, ImageDraw, ImageFont
from tenacity import retry, stop_after_attempt, wait_fixed

if __package__:
    from . import web as web_api
else:
    import web as web_api

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(SCRIPT_DIR, 'config.json')
# Host sysfs (where the container can see the real tty devices)
HOST_SYS_PATH = os.environ.get('HOST_SYS_PATH', '/host-sys')

# pixelweb logs every frame it hands to the panel. docker-compose mounts the
# Pixelcade runtime dir read-only so we can confirm a widget actually rendered
# instead of leaving the marquee dark until the widget's display window expires.
PIXELWEB_LOG_PATH = os.environ.get('PIXELWEB_LOG_PATH', '/pixelcade/pixelweb-debug.log')
PIXELWEB_FRAME_MARKERS = (b'[CGO] Image data has', b'Sending Image Bytes', b'Starting new stream')
DEFAULT_CONFIRM_OUTPUT_SECONDS = 10.0
MAX_SPORTS_RENDER_FAILURES = 3
# How long pixelweb may go without drawing before we abandon a display window.
OUTPUT_STALL_SECONDS = 15
# pixelweb's primary weather source fails slowly before falling back to Open-Meteo
# (measured 0-17s), so the weather request needs a longer budget than the usual 5s.
WEATHER_REQUEST_TIMEOUT = 20
# pixelweb has no fog background and shows an error instead, so fog is drawn here
# from art in the runtime's custom_art dir and displayed as an ordinary image.
CUSTOM_ART_DIR = os.environ.get('CUSTOM_ART_DIR', '/pixelcade/custom_art')
FOG_WEATHER_CODES = (45, 48)
OPEN_METEO_GEOCODE_URL = 'https://geocoding-api.open-meteo.com/v1/search'
OPEN_METEO_FORECAST_URL = 'https://api.open-meteo.com/v1/forecast'
_pixelweb_log_offset = None

# Views the 'random' clock type picks from; keep in step with the admin UI's list.
CLOCK_TYPES = (
    'normal', 'word', 'retro', 'pacman', 'mspacman', 'galaga',
    'galaga2', 'arkanoid', 'arkanoid2', 'tron', 'tempest', 'burgertime',
    'dkong', 'dkong2', 'invaders', 'centipede', 'asteroids', 'digdug',
    'digdug2', 'frogger', 'frogger2', 'tetris', 'tetris2', 'puzzlebobble',
    'castlevania', 'metroid', 'sf2',
)
_last_random_clock_type = None

# Shared state read by web.py for the status endpoint
status = {
    'current_module': None,
    'pixelcade_healthy': False,
    'last_cache_refresh': None,
    'running': False,
    'pixelcade_recovery_hold_until': 0,
    'pixelcade_recovery_hold_reason': None,
}
status_lock = threading.Lock()
config_lock = threading.Lock()
pixelcade_display_lock = threading.Lock()
last_pixelcade_display_request_at = 0.0

SUPPORTED_LEAGUES = {
    'nfl':                      'football/nfl',
    'nba':                      'basketball/nba',
    'nhl':                      'hockey/nhl',
    'mlb':                      'baseball/mlb',
    'wnba':                     'basketball/wnba',
    'eng.1':                    'soccer/eng.1',
    'esp.1':                    'soccer/esp.1',
    'ger.1':                    'soccer/ger.1',
    'ita.1':                    'soccer/ita.1',
    'fra.1':                    'soccer/fra.1',
    'por.1':                    'soccer/por.1',
    'ned.1':                    'soccer/ned.1',
    'mex.1':                    'soccer/mex.1',
    'usa.1':                    'soccer/usa.1',
    'uefa.champions':           'soccer/uefa.champions',
    'college-football':         'football/college-football',
    'mens-college-basketball':  'basketball/mens-college-basketball',
    'womens-college-basketball':'basketball/womens-college-basketball',
    'college-baseball':         'baseball/college-baseball',
}

ESPN_BASE_URL = 'https://site.api.espn.com/apis/site/v2/sports'

PIXELCADE_WIDGET_MODULES = {
    'youtube': {'endpoint': 'youtube', 'default_duration': 10},
    'calendar': {'endpoint': 'calendar', 'default_duration': 10},
    'spotify': {'endpoint': 'spotify', 'default_duration': 300},
    'lastfm': {'endpoint': 'lastfm', 'default_duration': 300},
    'plex': {'endpoint': 'plex', 'default_duration': 300},
    'yahoofantasy': {'endpoint': 'yahoofantasy', 'default_duration': 60},
    'netflix': {'endpoint': 'netflix', 'default_duration': 10},
    'worldclock': {'endpoint': 'worldclock', 'default_duration': 10},
    'commute': {'endpoint': 'commute', 'default_duration': 10},
    'horoscope': {'endpoint': 'horoscope', 'default_duration': 10},
    'lastgame': {'endpoint': 'lastgame', 'default_duration': 5},
    'whattowatch': {'endpoint': 'whattowatch', 'default_duration': 60},
    'mediaserver': {'endpoint': 'mediaserver', 'default_duration': 300},
    'trivia': {'endpoint': 'trivia', 'default_duration': 30},
    'twitch': {'endpoint': 'twitch', 'default_duration': 60},
    'countdown': {'endpoint': 'countdown', 'default_duration': 30},
    'dayinretro': {'endpoint': 'dayinretro', 'default_duration': 30},
    'retroachievements': {'endpoint': 'retroachievements', 'default_duration': 30},
    'earthquake': {'endpoint': 'earthquake', 'default_duration': 30},
    'f1': {'endpoint': 'f1', 'default_duration': 30},
    'flighttracker': {'endpoint': 'flighttracker', 'default_duration': 30},
}

game_cache = {}
cache_expiry = datetime.min
_game_cache_date = None
_game_cache_lock = threading.Lock()
_top25_daily_cache = {}
_top25_daily_cache_date = {}
_top25_daily_lock = threading.Lock()


def load_config():
    with config_lock:
        with open(CONFIG_PATH) as f:
            return json.load(f)


@retry(stop=stop_after_attempt(3), wait=wait_fixed(2))
def _pixelcade_health_request(pixelcade_url, timeout):
    resp = requests.get(
        f"{pixelcade_url}/info",
        timeout=timeout,
    )
    resp.raise_for_status()
    info = resp.json()
    if not info.get('ledActive') or not info.get('hardwareID') or not info.get('firmwareVersion'):
        raise requests.RequestException('Pixelcade LED hardware is not initialized')
    if not _serial_device_present():
        raise requests.RequestException('Pixelcade serial device is not present')


def _serial_device_present():
    # sysfs is authoritative. A container's /dev is snapshotted when the container
    # starts, so it can keep a stale node for a device that has since been unplugged
    # - which would leave the watchdog thinking a missing marquee is present.
    for pattern in ('ttyACM*', 'ttyUSB*'):
        if glob.glob(os.path.join(HOST_SYS_PATH, 'class', 'tty', pattern)):
            return True
    if os.path.isdir(HOST_SYS_PATH):
        return False

    for root in ('/host-dev', '/dev'):
        if not os.path.isdir(root):
            continue
        for pattern in ('ttyACM*', 'ttyUSB*'):
            if glob.glob(os.path.join(root, pattern)):
                return True
    return False


def pixelcade_serial_present():
    """Public presence check used by the auto-recovery watchdog in main.py."""
    return _serial_device_present()


def _parse_clock_time(value):
    return datetime.strptime(str(value).strip(), '%H:%M').time()


def in_quiet_window(cfg, now=None):
    """True when the marquee is scheduled to be powered off.

    The marquee sits on a smart plug with a daily schedule, so a missing serial
    device outside its powered window is expected and not worth recovering.
    ``pixelcade.quiet_window`` describes the powered window: ``off`` is when the
    plug cuts power, ``weekday_on``/``weekend_on`` (HH:MM, local time) are when it
    comes back. A missing or malformed setting disables the quiet window.
    """
    window = (cfg.get('pixelcade') or {}).get('quiet_window') or {}
    if not window.get('enabled', False):
        return False
    now = now or datetime.now()
    try:
        off_at = _parse_clock_time(window['off'])
        on_key = 'weekend_on' if now.weekday() >= 5 else 'weekday_on'
        on_at = _parse_clock_time(window.get(on_key) or window['weekday_on'])
    except (KeyError, ValueError):
        logging.warning("Ignoring pixelcade.quiet_window: times must be HH:MM")
        return False
    return not (on_at <= now.time() < off_at)



def _recovery_hold_remaining():
    with status_lock:
        hold_until = float(status.get('pixelcade_recovery_hold_until') or 0)
        reason = status.get('pixelcade_recovery_hold_reason') or 'manual recovery'
    remaining = int(max(0, hold_until - time.time()))
    return remaining, reason


def check_pixelcade_health(pixelcade_url, timeout, retries=True):
    """Returns True if healthy, raises tenacity.RetryError / RequestException if not.

    With retries=False a single attempt is made, for callers that already know the
    marquee is down and just want to learn whether it has come back.
    """
    request = _pixelcade_health_request
    if not retries:
        request = request.retry_with(stop=stop_after_attempt(1))
    request(pixelcade_url, timeout)
    return True


def _health_check_interval(cfg):
    try:
        return max(1, min(int(cfg.get('pixelcade', {}).get('health_check_interval', 30)), 300))
    except (TypeError, ValueError):
        return 30


def _sleep(seconds, stop_event):
    """Sleep in 1-second ticks; returns True if stop was requested."""
    for _ in range(max(1, int(seconds))):
        if stop_event.is_set():
            return True
        time.sleep(1)
    return False



def _pixelcade_request_cooldown(cfg):
    return max(0.0, min(float(cfg.get('pixelcade', {}).get('request_cooldown_seconds', 2)), 30.0))


def _minimum_display_seconds(cfg):
    try:
        return max(0, min(int(cfg.get('pixelcade', {}).get('minimum_display_seconds', 12)), 120))
    except (TypeError, ValueError):
        return 12


def _confirm_output_seconds(cfg):
    try:
        return max(0.0, min(float(cfg.get('pixelcade', {}).get('confirm_output_seconds', DEFAULT_CONFIRM_OUTPUT_SECONDS)), 60.0))
    except (TypeError, ValueError):
        return DEFAULT_CONFIRM_OUTPUT_SECONDS


def _output_stall_seconds(cfg):
    try:
        return max(5.0, min(float(cfg.get('pixelcade', {}).get('output_stall_seconds', OUTPUT_STALL_SECONDS)), 120.0))
    except (TypeError, ValueError):
        return float(OUTPUT_STALL_SECONDS)


def _drain_pixelweb_log():
    """Remember where pixelweb's log ends so later reads only see new output.

    Returns the offset to scan from, or None when the log isn't readable - in that
    case output can't be confirmed and callers must assume the widget rendered.
    """
    global _pixelweb_log_offset
    try:
        size = os.path.getsize(PIXELWEB_LOG_PATH)
    except OSError:
        _pixelweb_log_offset = None
        return None
    if _pixelweb_log_offset is None or size < _pixelweb_log_offset:
        _pixelweb_log_offset = size
    return _pixelweb_log_offset


def _pixelweb_log_since(offset):
    if offset is None:
        return b''
    try:
        with open(PIXELWEB_LOG_PATH, 'rb') as fh:
            fh.seek(offset)
            return fh.read()
    except OSError:
        return b''


def _confirm_pixelweb_output(cfg, stop_event, offset):
    """Wait briefly for pixelweb to write frames for the widget just requested.

    Returns True when frames appear (or when the log can't be read, so a working
    setup is never penalized), False when nothing was rendered in the window.
    """
    window = _confirm_output_seconds(cfg)
    if window <= 0 or offset is None:
        return True

    deadline = time.monotonic() + window
    while time.monotonic() < deadline:
        if stop_event and stop_event.is_set():
            return True
        chunk = _pixelweb_log_since(offset)
        if any(marker in chunk for marker in PIXELWEB_FRAME_MARKERS):
            return True
        time.sleep(0.5)
    return False


def _sleep_watching_output(seconds, stop_event, offset, stall_seconds=OUTPUT_STALL_SECONDS):
    """Sleep out a display window, bailing early if pixelweb stops drawing.

    Returns True when the window ran its course (or stop was requested), False when
    the panel went quiet mid-window. pixelweb's tickers stop themselves at their
    refresh boundary, which otherwise leaves the marquee black for the remainder of
    a long window.
    """
    if offset is None:
        return not _sleep(seconds, stop_event)

    deadline = time.monotonic() + max(1, int(seconds))
    last_output = time.monotonic()
    position = offset

    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return True
        time.sleep(1)
        chunk = _pixelweb_log_since(position)
        if chunk:
            position += len(chunk)
            if any(marker in chunk for marker in PIXELWEB_FRAME_MARKERS):
                last_output = time.monotonic()
        if time.monotonic() - last_output > stall_seconds:
            return False
    return True


def _pixelcade_display_get(cfg, url, params=None, timeout=5, stop_event=None, confirm=False):
    """Send a display request to pixelweb.

    Returns True when the widget is confirmed to be rendering, or when confirmation
    is disabled/unavailable. With confirm=True it returns False if pixelweb produced
    no frames within the confirm window, which means the widget had nothing to draw.
    """
    global last_pixelcade_display_request_at
    cooldown = _pixelcade_request_cooldown(cfg)

    with pixelcade_display_lock:
        elapsed = time.monotonic() - last_pixelcade_display_request_at
        wait_seconds = cooldown - elapsed
        if wait_seconds > 0:
            logging.info(f"Waiting {wait_seconds:.1f}s before next Pixelcade display request")
            if stop_event and _sleep(wait_seconds, stop_event):
                raise requests.RequestException('Stop requested during Pixelcade display cooldown')

        try:
            offset = _drain_pixelweb_log() if confirm else None
            resp = requests.get(url, params=params, timeout=timeout)
            resp.raise_for_status()
            if not confirm:
                return True
            return _confirm_pixelweb_output(cfg, stop_event, offset)
        finally:
            last_pixelcade_display_request_at = time.monotonic()


def _event_is_near(event, date, days=1):
    """True when the event's local date is within ``days`` of ``date`` (YYYYMMDD).

    ESPN's default scoreboard falls back to the nearest slate for an off-season league
    (MLB's is spring training months away), which would put stale or distant games on
    the marquee. Games that can't be dated are kept.
    """
    try:
        raw = str(event.get('date') or '').replace('Z', '+00:00')
        local_day = datetime.fromisoformat(raw).astimezone().date()
        today = datetime.strptime(date, '%Y%m%d').date()
    except (ValueError, TypeError):
        return True
    return abs((local_day - today).days) <= days


def _fetch_espn_games(league, date):
    # Deliberately no ``dates`` parameter: pixelweb fetches ESPN's default
    # scoreboard, which still shows the previous day's slate for part of the
    # morning. Filtering a different day's games than pixelweb draws sends it team
    # names it cannot find, and it shows "no games". ``date`` keys the cache and
    # bounds which of those games count as current.
    try:
        url = f"{ESPN_BASE_URL}/{SUPPORTED_LEAGUES[league]}/scoreboard"
        resp = requests.get(url, timeout=5)
        resp.raise_for_status()
        events = resp.json().get('events', [])
        return [event for event in events if _event_is_near(event, date)]
    except requests.RequestException as e:
        logging.error(f"ESPN API error for {league}: {e}")
        return game_cache.get(league, [])


def _update_game_cache(cfg, date):
    global game_cache, cache_expiry, _game_cache_date
    with _game_cache_lock:
        if _game_cache_date == date and datetime.now() < cache_expiry:
            return
        if _game_cache_date != date:
            # Never fall back to a previous day's games when a fetch fails.
            game_cache = {}
        leagues_cfg = cfg.get('sports', {}).get('leagues', {})
        enabled = [l for l in SUPPORTED_LEAGUES if leagues_cfg.get(l, {}).get('enabled', False)]
        game_cache = {l: _fetch_espn_games(l, date) for l in enabled}
        _game_cache_date = date
        cache_expiry = datetime.now() + timedelta(minutes=30)
        with status_lock:
            status['last_cache_refresh'] = datetime.now().isoformat()
        logging.info(f"ESPN cache updated: {len(game_cache)} leagues")


def _manual_filter_teams(league_cfg):
    return [
        team.strip()
        for team in str(league_cfg.get('teams', '')).split(',')
        if team.strip()
    ]


def _daily_top25_teams(league):
    today = datetime.now().date()
    with _top25_daily_lock:
        if _top25_daily_cache_date.get(league) == today:
            return list(_top25_daily_cache.get(league, []))

    try:
        ranking_name, teams = web_api.fetch_top25(league)
        teams = list(teams)
        logging.info(
            "Top 25 auto-filter refreshed for %s from %s (%s teams)",
            league,
            ranking_name,
            len(teams),
        )
    except Exception as e:
        teams = []
        logging.warning("Top 25 auto-filter refresh failed for %s: %s", league, e)

    with _top25_daily_lock:
        _top25_daily_cache_date[league] = today
        if teams:
            _top25_daily_cache[league] = teams
        return list(_top25_daily_cache.get(league, []))


def _league_filter_teams(league, league_cfg, use_filter):
    manual_teams = _manual_filter_teams(league_cfg)
    if not use_filter or not league_cfg.get('top25_auto', False):
        return manual_teams

    top25_teams = _daily_top25_teams(league)
    if top25_teams:
        return top25_teams
    if manual_teams:
        logging.warning(
            "Top 25 auto-filter unavailable for %s; using the saved manual team list",
            league,
        )
    return manual_teams


def _filter_games_by_teams(games, teams):
    selected = set(teams)
    filtered_games = []
    active_teams = []
    for game in games:
        competitions = game.get('competitions') or []
        competitors = competitions[0].get('competitors', []) if competitions else []
        game_teams = [
            (comp.get('team') or {}).get('abbreviation')
            for comp in competitors
        ]
        matched = [team for team in game_teams if team in selected]
        if not matched:
            continue
        filtered_games.append(game)
        for team in matched:
            if team not in active_teams:
                active_teams.append(team)
    return filtered_games, active_teams


def _current_conditions(zip_code):
    resp = requests.get(
        OPEN_METEO_GEOCODE_URL,
        params={'name': zip_code, 'count': 1, 'countryCode': 'US'},
        timeout=5,
    )
    resp.raise_for_status()
    place = resp.json()['results'][0]
    resp = requests.get(
        OPEN_METEO_FORECAST_URL,
        params={
            'latitude': place['latitude'],
            'longitude': place['longitude'],
            'current': 'temperature_2m,weather_code,is_day',
            'temperature_unit': 'fahrenheit',
        },
        timeout=5,
    )
    resp.raise_for_status()
    return resp.json()['current']


def _render_fog_image(temperature, is_day):
    """Write custom_art/fognow.png: the fog background with the temperature on it."""
    background = os.path.join(CUSTOM_ART_DIR, 'fog.png' if is_day else 'fog_n.png')
    with Image.open(background) as source:
        image = source.convert('RGB')
    draw = ImageDraw.Draw(image)
    draw.fontmode = '1'  # no anti-aliasing: it smears on an LED matrix
    for text, y, size in ((f'{round(temperature)}\u00b0F', 0, 18), ('FOG', 19, 12)):
        draw.text(
            (126, y), text, anchor='ra', font=ImageFont.load_default(size=size),
            fill='white', stroke_width=1, stroke_fill='black',
        )
    path = os.path.join(CUSTOM_ART_DIR, 'fognow.png')
    image.save(path + '.tmp', format='PNG')
    os.replace(path + '.tmp', path)


def _prepare_fog_image(zip_code):
    """Return True when it is foggy and the replacement image is ready to show.

    Any failure returns False so the normal pixelweb weather widget still runs.
    """
    try:
        current = _current_conditions(zip_code)
        if current['weather_code'] not in FOG_WEATHER_CODES:
            return False
        _render_fog_image(current['temperature_2m'], current['is_day'])
        return True
    except (requests.RequestException, OSError, LookupError, TypeError, ValueError) as e:
        logging.warning("Fog check failed, using the Pixelcade weather widget: %s", e)
        return False


def _display_weather(cfg, pixelcade_url, stop_event):
    mod = cfg.get('weather', {})
    zip_code = mod.get('zip_code', '').strip()
    if not zip_code:
        logging.warning("Weather module: zip_code not configured")
        return
    duration = max(mod.get('duration', 13), _minimum_display_seconds(cfg))
    if _prepare_fog_image(zip_code):
        # Sent twice: when the first request interrupts a scrolling ticker, pixelweb's
        # cancel can also kill the new still image and leave the panel blank.
        for attempt in range(2):
            if attempt and _sleep(2, stop_event):
                return
            _pixelcade_display_get(
                cfg,
                f"{pixelcade_url}/arcade/stream/custom_art/fognow",
                params={'ledonly': 'true'},
                timeout=WEATHER_REQUEST_TIMEOUT,
                stop_event=stop_event,
            )
        _sleep(duration, stop_event)
        return
    try:
        _pixelcade_display_get(
            cfg,
            f"{pixelcade_url}/weather",
            params={'location': zip_code, 'ledonly': 'true'},
            timeout=WEATHER_REQUEST_TIMEOUT,
            stop_event=stop_event,
        )
    except requests.exceptions.ReadTimeout:
        # pixelweb holds the request while it cancels the previous widget, so a slow
        # reply still means the weather payload was queued. Keep the display window
        # instead of moving on and cancelling the widget we just asked for.
        logging.warning(
            "Weather request not acknowledged within %ss (pixelweb still cancelling the "
            "previous widget); showing it for the normal window anyway",
            WEATHER_REQUEST_TIMEOUT,
        )
    _sleep(duration, stop_event)


def _random_clock_type():
    """Pick a clock view, never the same one twice in a row."""
    global _last_random_clock_type
    _last_random_clock_type = random.choice(
        [t for t in CLOCK_TYPES if t != _last_random_clock_type]
    )
    return _last_random_clock_type


def _display_clock(cfg, pixelcade_url, stop_event):
    mod = cfg.get('clock', {})
    params = {
        'ledonly': 'true',
        '12h': str(mod.get('twelve_hour', True)).lower(),
        'showSeconds': str(mod.get('show_seconds', True)).lower(),
        'showMilliseconds': str(mod.get('show_milliseconds', False)).lower(),
    }

    color = str(mod.get('color', 'green')).strip()
    if color:
        params['color'] = color

    clock_type = str(mod.get('type', '')).strip()
    is_random = clock_type.lower() == 'random'
    if is_random:
        clock_type = _random_clock_type()
        logging.info("Random clock view: %s", clock_type)
    if clock_type:
        params['clockType'] = clock_type

    # Auto-cycle would have pixelweb switch away from the view picked here.
    if mod.get('auto_cycle', False) and not is_random:
        params['autoCycle'] = 'true'
        cycle_frequency = str(mod.get('cycle_frequency', '60s')).strip()
        if cycle_frequency:
            params['cycleFrequency'] = cycle_frequency

    extra_params = mod.get('params', {})
    if isinstance(extra_params, dict):
        params.update({k: v for k, v in extra_params.items() if v not in (None, '')})

    _pixelcade_display_get(
        cfg,
        f"{pixelcade_url}/clock",
        params=params,
        timeout=5,
        stop_event=stop_event,
    )
    _sleep(max(mod.get('duration', 10), _minimum_display_seconds(cfg)), stop_event)


def _display_sports(cfg, pixelcade_url, date, stop_event):
    mod = cfg.get('sports', {})
    _update_game_cache(cfg, date)
    seconds_per_game = mod.get('seconds_per_game', 4)
    use_filter = mod.get('use_team_filter', True)
    leagues_cfg = mod.get('leagues', {})
    render_failures = 0

    for league in SUPPORTED_LEAGUES:
        if stop_event.is_set():
            return
        league_cfg = leagues_cfg.get(league, {})
        if not league_cfg.get('enabled', False):
            continue

        games = game_cache.get(league, [])
        teams = _league_filter_teams(league, league_cfg, use_filter)

        params = {'ledonly': 'true'}
        if teams:
            games, active_teams = _filter_games_by_teams(games, teams)
            if active_teams:
                params['teams'] = ','.join(active_teams)

        if not games:
            logging.debug(f"No games for {league} on {date}")
            continue

        rendered = _pixelcade_display_get(
            cfg,
            f"{pixelcade_url}/sports/{league}",
            params=params,
            timeout=5,
            stop_event=stop_event,
            confirm=True,
        )
        display_seconds = max(max(len(games), 1) * seconds_per_game, _minimum_display_seconds(cfg))
        if not rendered:
            render_failures += 1
            logging.warning(
                f"Sports ticker for {league} rendered nothing (pixelweb could not fetch its data); "
                f"skipping its {display_seconds}s display window"
            )
            if render_failures >= MAX_SPORTS_RENDER_FAILURES:
                logging.warning(
                    "Sports tickers are not rendering; moving on to the next module instead of "
                    "holding a blank marquee"
                )
                return
            continue
        render_failures = 0
        if not _sleep_watching_output(
            display_seconds, stop_event, _drain_pixelweb_log(), _output_stall_seconds(cfg)
        ):
            render_failures += 1
            logging.warning(
                f"Pixelweb stopped drawing during the {display_seconds}s {league} window; "
                "moving on to the next league"
            )
            if render_failures >= MAX_SPORTS_RENDER_FAILURES:
                logging.warning(
                    "Sports tickers keep going quiet; moving on to the next module"
                )
                return
            continue
        if stop_event.is_set():
            return


def _display_stocks(cfg, pixelcade_url, stop_event):
    mod = cfg.get('stocks', {})
    tickers = mod.get('tickers', '').strip()
    if not tickers:
        logging.warning("Stocks module: no tickers configured")
        return
    _pixelcade_display_get(
        cfg,
        f"{pixelcade_url}/stocks",
        params={'tickers': tickers, 'c': 'blue', 's': '9', 'ledonly': 'true'},
        timeout=5,
        stop_event=stop_event,
    )
    _sleep(max(mod.get('duration', 10), _minimum_display_seconds(cfg)), stop_event)


def _display_pixelcade_widget(module, cfg, pixelcade_url, stop_event):
    widget = PIXELCADE_WIDGET_MODULES[module]
    mod = cfg.get(module, {})
    params = {'ledonly': 'true'}
    if mod.get('nointerrupt', False):
        params['nointerrupt'] = 'true'
    extra_params = mod.get('params', {})
    if isinstance(extra_params, dict):
        params.update({k: v for k, v in extra_params.items() if v not in (None, '')})

    _pixelcade_display_get(
        cfg,
        f"{pixelcade_url}/{widget['endpoint']}",
        params=params,
        timeout=5,
        stop_event=stop_event,
    )
    _sleep(max(mod.get('duration', widget['default_duration']), _minimum_display_seconds(cfg)), stop_event)


def _display_news(cfg, pixelcade_url, stop_event):
    mod = cfg.get('news', {})
    raw = mod.get('rss_feeds', [])
    feeds = [u.strip() for u in (raw.split(',') if isinstance(raw, str) else raw) if u.strip()]
    if not feeds:
        logging.warning("News module: no RSS feeds configured")
        return

    duration_per_feed = mod.get('duration_per_feed', 60)
    max_runtime = mod.get('max_total_runtime', 0)
    elapsed = 0

    for feed_url in feeds:
        if stop_event.is_set():
            return
        if max_runtime and elapsed >= max_runtime:
            break
        try:
            _pixelcade_display_get(
                cfg,
                f"{pixelcade_url}/ticker",
                params={'start': '', 'feed': feed_url, 'c': 'yellow', 's': '8',
                        'newsTickerRefresh': duration_per_feed, 'ledonly': 'true'},
                timeout=5,
                stop_event=stop_event,
            )
        except requests.RequestException as e:
            logging.error(f"News feed error {feed_url}: {e}")
            continue
        if _sleep(duration_per_feed, stop_event):
            return
        elapsed += duration_per_feed


_MODULE_HANDLERS = {
    'weather': _display_weather,
    'clock':   _display_clock,
    'stocks':  _display_stocks,
    'news':    _display_news,
}


def display_module(module, cfg, date, stop_event):
    if stop_event.is_set():
        return

    pixelcade_url = cfg['pixelcade']['url'].rstrip('/')
    timeout = cfg['pixelcade'].get('health_check_timeout', 10)

    with status_lock:
        status['current_module'] = module

    hold_remaining, hold_reason = _recovery_hold_remaining()
    if hold_remaining:
        with status_lock:
            status['pixelcade_healthy'] = False
        logging.info(f"Skipping {module}: Pixelcade recovery hold active for {hold_remaining}s ({hold_reason})")
        # Pace the module loop so a hold doesn't turn it into a busy spin.
        _sleep(min(hold_remaining, _health_check_interval(cfg)), stop_event)
        return

    with status_lock:
        was_healthy = status.get('pixelcade_healthy', False)

    try:
        # Ride out a brief blip when the marquee was just working; once it is known
        # to be down, a single attempt per cycle is enough (the retries only added
        # ~6s of dead time to every module).
        check_pixelcade_health(pixelcade_url, timeout, retries=was_healthy)
        startup_grace_period = cfg.get('pixelcade', {}).get('startup_grace_period', 15)
        if not was_healthy and startup_grace_period:
            logging.info(f"Waiting {startup_grace_period}s for Pixelcade hardware to settle after reconnect")
            if _sleep(startup_grace_period, stop_event):
                return
            check_pixelcade_health(pixelcade_url, timeout, retries=False)
        with status_lock:
            status['pixelcade_healthy'] = True
        if not was_healthy:
            logging.info("Pixelcade recovered and ready")
    except (requests.RequestException, tenacity.RetryError) as e:
        if was_healthy:
            logging.warning(f"Skipping {module}: Pixelcade offline ({e})")
        else:
            logging.debug(f"Skipping {module}: Pixelcade still offline ({e})")
        with status_lock:
            status['pixelcade_healthy'] = False
        # Wait before the next check so an outage doesn't spin through the module list.
        _sleep(_health_check_interval(cfg), stop_event)
        return

    mod_cfg = cfg.get(module, {})
    if not mod_cfg.get('enabled', True):
        return

    try:
        if module == 'sports':
            _display_sports(cfg, pixelcade_url, date, stop_event)
        elif module in _MODULE_HANDLERS:
            _MODULE_HANDLERS[module](cfg, pixelcade_url, stop_event)
        elif module in PIXELCADE_WIDGET_MODULES:
            _display_pixelcade_widget(module, cfg, pixelcade_url, stop_event)
        else:
            logging.warning(f"Unknown module: {module}")
    except requests.RequestException as e:
        logging.error(f"Module {module} request error: {e}")
    except KeyError as e:
        logging.error(f"Module {module} config key missing: {e}")


def main_loop(stop_event):
    logging.info("SportsLooper starting")
    with status_lock:
        status['running'] = True

    cfg = load_config()
    pixelcade_url = cfg['pixelcade']['url'].rstrip('/')
    timeout = cfg['pixelcade'].get('health_check_timeout', 10)
    interval = cfg['pixelcade'].get('health_check_interval', 30)
    startup_grace_period = cfg['pixelcade'].get('startup_grace_period', 15)

    # Wait for Pixelcade to come up
    while not stop_event.is_set():
        try:
            check_pixelcade_health(pixelcade_url, timeout)
            with status_lock:
                status['pixelcade_healthy'] = True
            logging.info("Pixelcade server is up")
            break
        except (requests.RequestException, tenacity.RetryError):
            logging.warning(f"Pixelcade not responding, retrying in {interval}s")
            with status_lock:
                status['pixelcade_healthy'] = False
            stop_event.wait(interval)

    if stop_event.is_set():
        return

    if startup_grace_period:
        logging.info(f"Waiting {startup_grace_period}s for Pixelcade hardware to settle")
        if _sleep(startup_grace_period, stop_event):
            return
        logging.info("Pixelcade startup grace period complete")

    try:
        check_pixelcade_health(pixelcade_url, timeout)
    except (requests.RequestException, tenacity.RetryError) as e:
        logging.warning(f"Startup banner skipped: Pixelcade offline ({e})")
        with status_lock:
            status['pixelcade_healthy'] = False
    else:
        try:
            banner = cfg.get('startup', {}).get('banner', 'SportsLooper')
            _pixelcade_display_get(
                cfg,
                f"{pixelcade_url}/text",
                params={'t': banner, 'l': '10', 'ledonly': 'true'},
                timeout=5,
                stop_event=stop_event,
            )
            _sleep(10, stop_event)
        except Exception as e:
            logging.warning(f"Startup banner failed: {e}")

    current_date = None
    last_good_cfg = cfg
    while not stop_event.is_set():
        try:
            cfg = load_config()
            last_good_cfg = cfg
        except (OSError, ValueError) as e:
            logging.error(f"Unable to load config ({e}); continuing with the last good config")
            cfg = last_good_cfg
        date = datetime.now().strftime('%Y%m%d')
        if date != current_date:
            current_date = date
            logging.info(f"Date: {current_date}")

        modules = cfg.get('order', {}).get('sequence', ['weather', 'clock', 'sports', 'stocks', 'news'])
        for module in modules:
            if stop_event.is_set():
                break
            try:
                display_module(module, cfg, date, stop_event)
            except Exception:
                logging.exception(f"Module {module} failed unexpectedly")
                # Avoid a hot loop if the failure repeats immediately.
                _sleep(5, stop_event)

    with status_lock:
        status['running'] = False
        status['current_module'] = None
    logging.info("SportsLooper stopped")
