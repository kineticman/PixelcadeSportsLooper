import json
import glob
import logging
import os
import tempfile
import time
import threading
from urllib.parse import urljoin, urlparse

import requests as http_requests
from flask import Flask, jsonify, render_template, request

app = Flask(__name__)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(SCRIPT_DIR, 'config.json')
HOST_DEV_PATH = os.environ.get('HOST_DEV_PATH', '/host-dev')
HOST_SYS_PATH = os.environ.get('HOST_SYS_PATH', '/host-sys')
PIXELCADE_USB_IDS = {('1b4f', '0008')}
DEFAULT_RECOVERY_HOLD_SECONDS = int(os.environ.get('PIXELCADE_RECOVERY_HOLD_SECONDS', '90'))
PIXELCADE_USB_ROOT = os.environ.get('PIXELCADE_USB_ROOT', '')
TOP25_RANKING_SOURCES = {
    'college-football': {
        'url': 'https://site.api.espn.com/apis/site/v2/sports/football/college-football/rankings',
        'preferred': ('Playoff Committee Rankings', 'AP Top 25'),
    },
    'mens-college-basketball': {
        'url': 'https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/rankings',
        'preferred': ('AP Top 25',),
    },
    'womens-college-basketball': {
        'url': 'https://site.api.espn.com/apis/site/v2/sports/basketball/womens-college-basketball/rankings',
        'preferred': ('AP Top 25',),
    },
}

# Injected by main.py before the server starts
_config_lock: threading.Lock = None
_status: dict = None
_status_lock: threading.Lock = None
_recovery_lock = threading.Lock()


def init(config_lock, status, status_lock):
    global _config_lock, _status, _status_lock
    _config_lock = config_lock
    _status = status
    _status_lock = status_lock


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/config', methods=['GET'])
def get_config():
    with _config_lock:
        with open(CONFIG_PATH) as f:
            return jsonify(json.load(f))


def validate_config(data):
    """Return an error string if data can't be a usable config, else None.

    Deliberately shallow: it guards the shapes the looper indexes unconditionally
    so a bad save can't take the display loop down, without second-guessing
    module-specific values.
    """
    if not isinstance(data, dict):
        return 'Config must be a JSON object'
    pixelcade = data.get('pixelcade')
    if not isinstance(pixelcade, dict):
        return 'Config is missing the "pixelcade" section'
    url = pixelcade.get('url')
    parsed = urlparse(url) if isinstance(url, str) else None
    if not parsed or parsed.scheme not in ('http', 'https') or not parsed.netloc:
        return 'pixelcade.url must be an http(s) URL'
    for key, value in data.items():
        if not isinstance(value, dict):
            return f'Config section "{key}" must be an object'
    sequence = (data.get('order') or {}).get('sequence', [])
    if not isinstance(sequence, list) or not all(isinstance(item, str) for item in sequence):
        return 'order.sequence must be a list of module names'
    return None


def _write_config_atomic(data):
    """Write config via temp file + rename so a crash can't leave it truncated.

    config.json is a single-file bind mount in docker-compose, and rename() over a
    mount point fails with EBUSY, so fall back to an in-place write in that case.
    """
    directory = os.path.dirname(CONFIG_PATH)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix='.config.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.replace(tmp_path, CONFIG_PATH)
        except OSError:
            with open(tmp_path) as src, open(CONFIG_PATH, 'w') as dst:
                dst.write(src.read())
                dst.flush()
                os.fsync(dst.fileno())
            os.unlink(tmp_path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def _saved_pixelcade_url():
    try:
        with _config_lock:
            with open(CONFIG_PATH) as f:
                return (json.load(f).get('pixelcade', {}).get('url') or '').rstrip('/')
    except (OSError, ValueError):
        logging.exception("Unable to read configured Pixelcade URL")
        return ''


@app.route('/api/config', methods=['POST'])
def save_config():
    data = request.get_json(force=True, silent=True)
    error = validate_config(data)
    if error:
        return jsonify({'ok': False, 'error': error}), 400
    with _config_lock:
        _write_config_atomic(data)
    return jsonify({'ok': True})


@app.route('/api/status')
def get_status():
    with _status_lock:
        return jsonify(dict(_status))


def _top25_from_rankings(payload, preferred_names):
    if not isinstance(payload, dict):
        raise RuntimeError('ESPN returned invalid rankings')
    rankings = payload.get('rankings') or []
    ranking = next(
        (
            candidate
            for name in preferred_names
            for candidate in rankings
            if candidate.get('name') == name
        ),
        rankings[0] if rankings else None,
    )
    if ranking is None:
        raise RuntimeError('ESPN did not return any rankings')

    teams = []
    for rank in sorted(ranking.get('ranks') or [], key=lambda item: int(item.get('current') or 999)):
        abbreviation = ((rank.get('team') or {}).get('abbreviation') or '').strip()
        if abbreviation and abbreviation not in teams:
            teams.append(abbreviation)
        if len(teams) == 25:
            break

    if not teams:
        raise RuntimeError(f"ESPN returned an empty {ranking.get('name') or 'Top 25'}")
    return ranking.get('name') or 'Top 25', teams


def fetch_top25(league, timeout=10):
    source = TOP25_RANKING_SOURCES.get(league)
    if source is None:
        raise ValueError(f'No Top 25 source for {league}')
    resp = http_requests.get(source['url'], timeout=timeout)
    resp.raise_for_status()
    return _top25_from_rankings(resp.json(), source['preferred'])


@app.route('/api/rankings/top25/<league>')
def get_top25(league):
    source = TOP25_RANKING_SOURCES.get(league)
    if source is None:
        return jsonify({'ok': False, 'error': f'No Top 25 source for {league}'}), 404

    try:
        ranking_name, teams = fetch_top25(league)
        return jsonify({
            'ok': True,
            'league': league,
            'ranking': ranking_name,
            'team_count': len(teams),
            'teams': ','.join(teams),
        })
    except http_requests.exceptions.Timeout:
        return jsonify({'ok': False, 'error': 'ESPN rankings request timed out'}), 504
    except http_requests.RequestException as e:
        logging.warning("ESPN Top 25 lookup failed for %s: %s", league, e)
        return jsonify({'ok': False, 'error': 'Unable to load rankings from ESPN'}), 502
    except (TypeError, ValueError) as e:
        logging.warning("Invalid ESPN Top 25 payload for %s: %s", league, e)
        return jsonify({'ok': False, 'error': 'ESPN returned invalid rankings'}), 502
    except RuntimeError as e:
        logging.warning("ESPN Top 25 lookup failed for %s: %s", league, e)
        return jsonify({'ok': False, 'error': str(e)}), 502




def _set_recovery_hold(seconds, reason):
    hold_seconds = max(0, min(int(seconds), 300))
    hold_until = time.time() + hold_seconds
    with _status_lock:
        _status['pixelcade_healthy'] = False
        _status['pixelcade_recovery_hold_until'] = hold_until
        _status['pixelcade_recovery_hold_reason'] = reason
    return hold_seconds


def _read_text(path):
    with open(path) as f:
        return f.read().strip()


def _write_text(path, value):
    with open(path, 'w') as f:
        f.write(value)


def _usb_root_from_sysfs_name(sysfs_name):
    bus = (sysfs_name or '').split('-', 1)[0]
    return f'usb{bus}' if bus.isdigit() else ''


def _available_usb_roots():
    roots = []
    pattern = os.path.join(HOST_SYS_PATH, 'bus', 'usb', 'devices', 'usb*')
    for root_path in glob.glob(pattern):
        name = os.path.basename(root_path)
        if name.startswith('usb') and name[3:].isdigit():
            roots.append(name)
    return sorted(set(roots), key=lambda name: int(name[3:]))


def _configured_usb_root():
    configured = ''
    try:
        with _config_lock:
            with open(CONFIG_PATH) as f:
                configured = json.load(f).get('pixelcade', {}).get('usb_root', '')
    except Exception:
        logging.exception("Unable to read configured Pixelcade USB root")
    return (configured or PIXELCADE_USB_ROOT or '').strip()


def _discover_pixelcade_usb_devices():
    devices = []
    sys_root = os.path.realpath(HOST_SYS_PATH)
    tty_patterns = (
        os.path.join(HOST_SYS_PATH, 'class', 'tty', 'ttyACM*'),
        os.path.join(HOST_SYS_PATH, 'class', 'tty', 'ttyUSB*'),
    )

    for pattern in tty_patterns:
        for tty_path in glob.glob(pattern):
            tty = os.path.basename(tty_path)
            device_path = os.path.realpath(os.path.join(tty_path, 'device'))
            path = device_path

            while path.startswith(sys_root):
                vendor_path = os.path.join(path, 'idVendor')
                product_path = os.path.join(path, 'idProduct')
                if os.path.exists(vendor_path) and os.path.exists(product_path):
                    vendor = _read_text(vendor_path).lower()
                    product = _read_text(product_path).lower()
                    if (vendor, product) in PIXELCADE_USB_IDS:
                        devices.append({
                            'tty': tty,
                            'dev_path': os.path.join(HOST_DEV_PATH, tty),
                            'usb_id': f'{vendor}:{product}',
                            'sysfs_name': os.path.basename(path),
                            'usb_root': _usb_root_from_sysfs_name(os.path.basename(path)),
                            'authorized_path': os.path.join(path, 'authorized'),
                            'manufacturer': _read_text(os.path.join(path, 'manufacturer')) if os.path.exists(os.path.join(path, 'manufacturer')) else '',
                            'product_name': _read_text(os.path.join(path, 'product')) if os.path.exists(os.path.join(path, 'product')) else '',
                            'serial': _read_text(os.path.join(path, 'serial')) if os.path.exists(os.path.join(path, 'serial')) else '',
                        })
                    break

                parent = os.path.dirname(path)
                if parent == path:
                    break
                path = parent

    if devices and _status is not None and _status_lock is not None:
        # Remember where the marquee lives so recovery can still target its port
        # after the device stops answering enumeration and disappears from sysfs.
        with _status_lock:
            _status['pixelcade_last_sysfs'] = devices[0]['sysfs_name']

    return devices


def _get_recovery_device():
    devices = _discover_pixelcade_usb_devices()
    if not devices:
        raise RuntimeError('No supported Pixelcade/BitPixel USB device found')
    return devices[0]



def _resolve_usb_root():
    """Return (root_name, source) for the root hub the recovery reset should target.

    Prefers the root hub the detected Pixelcade device is currently attached to, so
    the reset follows the cable when it moves between USB ports, and falls back to
    the configured value only when no device is present.
    """
    for device in _discover_pixelcade_usb_devices():
        detected = (device.get('usb_root') or '').strip()
        if detected:
            return detected, 'detected'
    configured = _configured_usb_root()
    return (configured, 'configured') if configured else ('', '')


def _find_driver_bound_parent(path):
    sys_root = os.path.realpath(HOST_SYS_PATH)
    current = os.path.realpath(path)
    while current.startswith(sys_root):
        driver_path = os.path.join(current, 'driver')
        if os.path.exists(os.path.join(driver_path, 'unbind')) and os.path.exists(os.path.join(driver_path, 'bind')):
            return current, os.path.realpath(driver_path)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    raise RuntimeError(f'No bindable driver parent found for {path}')


def _run_root_reset():
    root_name, root_source = _resolve_usb_root()
    if not root_name:
        raise RuntimeError('No Pixelcade USB device detected and no USB root is configured')
    if '/' in root_name or root_name in ('.', '..'):
        raise RuntimeError('Invalid Pixelcade USB root value')

    root_path = os.path.join(HOST_SYS_PATH, 'bus', 'usb', 'devices', root_name)
    if not os.path.exists(root_path):
        raise RuntimeError(f'USB root {root_name} ({root_source or "unknown"}) is not available')

    device_path, driver_path = _find_driver_bound_parent(root_path)
    device_name = os.path.basename(device_path)
    _write_text(os.path.join(driver_path, 'unbind'), device_name)
    time.sleep(3)
    _write_text(os.path.join(driver_path, 'bind'), device_name)
    return {
        'tty': '',
        'dev_path': '',
        'usb_id': 'usb-root',
        'sysfs_name': root_name,
        'authorized_path': '',
        'manufacturer': '',
        'product_name': f'USB root {root_name}',
        'serial': '',
        'driver_device': device_name,
        'driver_path': driver_path,
        'usb_root': root_name,
        'usb_root_source': root_source,
    }


def _device_port_dir(sysfs_name):
    """Return the sysfs port directory a device is (or was last) plugged into.

    Handles both a device on a hub port ("3-1.2") and one on a root hub port
    ("1-3"), so recovery can power-cycle the exact port after the device has
    disappeared and can no longer be discovered.
    """
    name = (sysfs_name or '').strip()
    if not name:
        return ''

    if '.' in name:
        parent, _, port = name.rpartition('.')
        patterns = [
            os.path.join(HOST_SYS_PATH, 'bus', 'usb', 'devices', f'{parent}:*', f'{parent}-port{port}'),
        ]
    else:
        bus, _, port = name.partition('-')
        if not bus.isdigit() or not port:
            return ''
        patterns = [
            os.path.join(HOST_SYS_PATH, 'bus', 'usb', 'devices', f'usb{bus}', f'{bus}-0:1.0', f'usb{bus}-port{port}'),
        ]

    for pattern in patterns:
        for candidate in sorted(glob.glob(pattern)):
            if os.path.exists(os.path.join(candidate, 'disable')):
                return candidate
    return ''


def _run_port_reset():
    """Power-cycle the USB port the marquee was last seen on.

    This is the software equivalent of unplugging the cable at the port: it forces
    the kernel to re-run enumeration instead of leaving the device stuck at
    "unable to enumerate USB device" until someone intervenes.
    """
    sysfs_name = ''
    devices = _discover_pixelcade_usb_devices()
    if devices:
        sysfs_name = devices[0].get('sysfs_name', '')
    if not sysfs_name and _status is not None:
        with _status_lock:
            sysfs_name = _status.get('pixelcade_last_sysfs') or ''

    port_dir = _device_port_dir(sysfs_name)
    if not port_dir:
        raise RuntimeError('No known Pixelcade USB port to power-cycle')

    disable_path = os.path.join(port_dir, 'disable')
    _write_text(disable_path, '1')
    time.sleep(3)
    _write_text(disable_path, '0')
    return {
        'tty': '',
        'dev_path': '',
        'usb_id': 'usb-port',
        'sysfs_name': os.path.basename(port_dir),
        'authorized_path': '',
        'manufacturer': '',
        'product_name': f'USB port {os.path.basename(port_dir)}',
        'serial': '',
        'port_path': port_dir,
        'port_device': sysfs_name,
    }


def _run_authorize_reset():
    device = _get_recovery_device()
    authorized_path = device['authorized_path']
    if not os.path.exists(authorized_path):
        raise RuntimeError(f'USB authorized control not found for {device["sysfs_name"]}')

    _write_text(authorized_path, '0')
    time.sleep(2)
    _write_text(authorized_path, '1')
    return device


def _run_driver_reset():
    device = _get_recovery_device()
    unbind_path = os.path.join(HOST_SYS_PATH, 'bus', 'usb', 'drivers', 'usb', 'unbind')
    bind_path = os.path.join(HOST_SYS_PATH, 'bus', 'usb', 'drivers', 'usb', 'bind')
    if not os.path.exists(unbind_path) or not os.path.exists(bind_path):
        raise RuntimeError('USB driver bind controls are not available')

    _write_text(unbind_path, device['sysfs_name'])
    time.sleep(2)
    _write_text(bind_path, device['sysfs_name'])
    return device


@app.route('/api/pixelcade-recovery/status')
def pixelcade_recovery_status():
    with _status_lock:
        hold_until = float(_status.get('pixelcade_recovery_hold_until') or 0)
        hold_reason = _status.get('pixelcade_recovery_hold_reason')
    devices = _discover_pixelcade_usb_devices()
    usb_root = _configured_usb_root()
    detected_usb_root = next((dev.get('usb_root') for dev in devices if dev.get('usb_root')), '')
    effective_usb_root, usb_root_source = _resolve_usb_root()
    return jsonify({
        'ok': True,
        'host_sys_available': os.path.isdir(HOST_SYS_PATH),
        'host_dev_available': os.path.isdir(HOST_DEV_PATH),
        'devices': devices,
        'usb_root': usb_root,
        'detected_usb_root': detected_usb_root,
        'effective_usb_root': effective_usb_root,
        'usb_root_source': usb_root_source,
        'available_usb_roots': _available_usb_roots(),
        'usb_root_available': bool(usb_root and os.path.exists(os.path.join(HOST_SYS_PATH, 'bus', 'usb', 'devices', usb_root))),
        'effective_usb_root_available': bool(
            effective_usb_root
            and os.path.exists(os.path.join(HOST_SYS_PATH, 'bus', 'usb', 'devices', effective_usb_root))
        ),
        'recovery_hold_remaining': int(max(0, hold_until - time.time())),
        'recovery_hold_reason': hold_reason,
        'default_recovery_hold_seconds': DEFAULT_RECOVERY_HOLD_SECONDS,
    })


def refresh_device_location():
    """Refresh the remembered USB port for the marquee.

    The watchdog calls this while the device is healthy, so that a recovery after
    a port move power-cycles the port the marquee was actually last seen on.
    """
    _discover_pixelcade_usb_devices()


def run_auto_recovery(action):
    """Run a recovery action from the auto-recovery watchdog in main.py.

    Returns (device, hold_seconds). Raises if another recovery is already running,
    so the watchdog never stacks resets on top of a manual one.
    """
    actions = {
        'port-reset': _run_port_reset,
        'root-reset': _run_root_reset,
    }
    handler = actions.get(action)
    if handler is None:
        raise RuntimeError(f'Unsupported auto-recovery action: {action}')

    if not _recovery_lock.acquire(blocking=False):
        raise RuntimeError('A recovery action is already running')
    try:
        device = handler()
        applied_hold = _set_recovery_hold(DEFAULT_RECOVERY_HOLD_SECONDS, f'auto {action}')
        return device, applied_hold
    finally:
        _recovery_lock.release()


@app.route('/api/pixelcade-recovery', methods=['POST'])
def pixelcade_recovery():
    data = request.get_json(force=True)
    action = (data.get('action') or '').strip()
    hold_seconds = data.get('hold_seconds', DEFAULT_RECOVERY_HOLD_SECONDS)
    actions = {
        'authorize-reset': _run_authorize_reset,
        'driver-reset': _run_driver_reset,
        'port-reset': _run_port_reset,
        'root-reset': _run_root_reset,
    }

    if action not in actions:
        return jsonify({'ok': False, 'error': 'Unsupported recovery action'}), 400

    if not _recovery_lock.acquire(blocking=False):
        return jsonify({'ok': False, 'error': 'A recovery action is already running'}), 409

    try:
        device = actions[action]()
        applied_hold = _set_recovery_hold(hold_seconds, action)
        logging.warning(
            "Pixelcade recovery action %s completed for %s on %s; holding looper for %ss",
            action,
            device['usb_id'],
            device['sysfs_name'],
            applied_hold,
        )
        return jsonify({
            'ok': True,
            'action': action,
            'device': device,
            'recovery_hold_seconds': applied_hold,
            'message': f'Recovery command completed. SportsLooper will pause Pixelcade module output for {applied_hold}s.',
        })
    except PermissionError as e:
        return jsonify({'ok': False, 'error': f'Permission denied: {e}'}), 500
    except Exception as e:
        logging.exception("Pixelcade recovery action %s failed", action)
        return jsonify({'ok': False, 'error': str(e)}), 500
    finally:
        _recovery_lock.release()




@app.route('/api/pixelcade-command', methods=['POST'])
def send_pixelcade_command():
    data = request.get_json(force=True)
    # Only ever talk to the saved Pixelcade URL, never a client-supplied host.
    base_url = _saved_pixelcade_url()
    path = (data.get('path') or '').strip()
    if not base_url:
        return jsonify({'ok': False, 'error': 'No Pixelcade URL is saved in the config'}), 400
    if not path.startswith('/') or path.startswith('//') or '..' in path:
        return jsonify({'ok': False, 'error': 'Command path must start with / and stay relative'}), 400
    try:
        resp = http_requests.get(urljoin(f'{base_url}/', path.lstrip('/')), timeout=10)
        body = resp.text[:2000]
        return jsonify({
            'ok': resp.ok,
            'status': resp.status_code,
            'body': body,
        }), (200 if resp.ok else 502)
    except http_requests.exceptions.ConnectionError:
        return jsonify({'ok': False, 'error': f'Connection refused at {base_url}'})
    except http_requests.exceptions.Timeout:
        return jsonify({'ok': False, 'error': 'Timed out after 10s'})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/test-pixelcade', methods=['POST'])
def test_pixelcade():
    data = request.get_json(force=True)
    url = (data.get('url') or '').rstrip('/')
    if not url:
        return jsonify({'ok': False, 'error': 'No URL provided'})
    if url != _saved_pixelcade_url():
        return jsonify({'ok': False, 'error': 'Save the config first; only the saved Pixelcade URL can be tested'})
    try:
        resp = http_requests.get(
            f"{url}/info",
            timeout=5,
        )
        resp.raise_for_status()
        return jsonify({'ok': True, 'status': resp.status_code})
    except http_requests.exceptions.ConnectionError:
        return jsonify({'ok': False, 'error': f'Connection refused at {url}'})
    except http_requests.exceptions.Timeout:
        return jsonify({'ok': False, 'error': 'Timed out after 5s'})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})
