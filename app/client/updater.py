"""Launch the collector and check the paired board for updates during sync."""
import contextlib
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


BUNDLED_VERSION = 2
FILES = ('collector.py', 'updater.py')
MAX_SCRIPT = 2 * 1024 * 1024
MAX_MANIFEST = 4096
INTERVAL = 6 * 3600
now = time.time


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def download(url, cap):
    req = Request(url, headers={'User-Agent': 'CodexUsageBoard-Updater'})
    with build_opener(NoRedirect()).open(req, timeout=8) as response:
        if response.status != 200 or response.geturl() != url:
            raise ValueError('unexpected update response')
        data = response.read(cap + 1)
        if len(data) > cap:
            raise ValueError('oversize update')
        return data


def board_address(data):
    url = json.loads((data / 'device.json').read_text(encoding='utf-8-sig'))['server']
    if not isinstance(url, str) or not url.isascii() or re.search(r'[\x00-\x20\x7f\\?#]', url):
        raise ValueError('invalid update address')
    parts = urlsplit(url)
    if parts.scheme != 'https' or not parts.hostname or '@' in parts.netloc:
        raise ValueError('expected paired HTTPS board')
    # Accept the same ordinary URL prefixes as the deployment installer.
    if '%' in parts.netloc or not re.fullmatch(r'[/a-zA-Z0-9._~-]*', parts.path):
        raise ValueError('invalid update path')
    if any(p in ('.', '..') for p in unquote(parts.path).split('/')):
        raise ValueError('invalid update path')
    _ = parts.port  # rejects malformed ports
    return url.rstrip('/') + '/'


def read_json(path):
    try:
        with path.open('rb') as handle:
            data = handle.read(MAX_MANIFEST + 1)
        if len(data) <= MAX_MANIFEST:
            obj = json.loads(data)
            if isinstance(obj, dict):
                return obj
    except (OSError, ValueError, TypeError):
        pass
    return {}


def write_json(path, obj):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode='w', encoding='utf-8') as handle:
        tmp = Path(handle.name)
        try:
            json.dump(obj, handle, separators=(',', ':'))
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextlib.contextmanager
def update_lock(cache):
    with (cache / 'update.lock').open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def positive_version(value):
    return type(value) is int and 0 < value <= 2**31 - 1


def check_manifest(manifest):
    if not isinstance(manifest, dict) or not positive_version(manifest.get('version')):
        raise ValueError('invalid collector version')
    files = manifest.get('files')
    if not isinstance(files, dict) or set(files) != set(FILES):
        raise ValueError('unexpected release files')
    for item in files.values():
        if (not isinstance(item, dict) or type(item.get('size')) is not int
                or not 0 < item['size'] <= MAX_SCRIPT or not isinstance(item.get('sha256'), str)
                or not re.fullmatch(r'[0-9a-f]{64}', item['sha256'])):
            raise ValueError('invalid release digest or size')


def matches(content, entry):
    return len(content) == entry['size'] and hashlib.sha256(content).hexdigest() == entry['sha256']


def valid_install(path, version):
    manifest = read_json(path / 'release.json')
    try:
        check_manifest(manifest)
        if manifest['version'] != version:
            return False
        for name in FILES:
            spec = manifest['files'][name]
            with (path / name).open('rb') as handle:
                if not matches(handle.read(spec['size'] + 1), spec):
                    return False
        return True
    except (OSError, ValueError):
        return False


def install_release(cache, base, manifest):
    version = manifest['version']
    dest = cache / str(version)
    if dest.exists():
        if read_json(dest / 'release.json') == manifest and valid_install(dest, version):
            return
        raise ValueError('cached release differs from published version')
    with tempfile.TemporaryDirectory(dir=cache) as temp:
        stage = Path(temp) / 'release'
        stage.mkdir(mode=0o700)
        for name, entry in manifest['files'].items():
            data = download(f'{base}downloads/releases/{version}/{name}', entry['size'])
            if not matches(data, entry):
                raise ValueError('release checksum mismatch')
            (stage / name).write_bytes(data)
        write_json(stage / 'release.json', manifest)
        for name, args in [('collector.py', ['--help']), ('updater.py', ['--check-release'])]:
            result = subprocess.run([sys.executable, '-I', '-B', str(stage / name), *args],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=10, check=True)
            if name == 'updater.py' and result.stdout.strip() != f'collector-release-{version}'.encode():
                raise ValueError('updater self-check failed')
        if not valid_install(stage, version):
            raise ValueError('installed files failed verification')
        stage.rename(dest)


def select_cached(cache, state, based):
    for version in (state.get('active'), state.get('previous')):
        if positive_version(version) and version >= BUNDLED_VERSION:
            directory = cache / str(version)
            if valid_install(directory, version):
                return directory / ('collector.py' if directory == based else 'updater.py')
    return based / 'collector.py'


def choose_program(args, based, data):
    """Resolve the checked program; keep the installed collector usable offline."""
    try:
        base = board_address(data)
        key = hashlib.sha256(base.encode()).hexdigest()
        cache = data / 'collector-updates' / key
        pointer = cache / 'state.json'
        if args[:1] == ['sync']:
            cache.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                with update_lock(cache):
                    state = read_json(pointer)
                    stamp = now()
                    checked = state.get('checked')
                    if type(checked) not in (float, int) or not 0 <= stamp - checked < INTERVAL:
                        state['checked'] = stamp
                        write_json(pointer, state)
                        manifest = json.loads(download(base + 'downloads/collector-release.json', MAX_MANIFEST))
                        check_manifest(manifest)
                        active = state.get('active')
                        if manifest['version'] > max(active if positive_version(active) else 0, BUNDLED_VERSION):
                            install_release(cache, base, manifest)
                            state.update(previous=active, active=manifest['version'])
                            write_json(pointer, state)
            except (OSError, HTTPException, ValueError, TypeError, subprocess.SubprocessError):
                # Offline, another launch checking, or an incomplete release.
                pass
        return select_cached(cache, read_json(pointer), based)
    except (OSError, KeyError, ValueError, TypeError):
        return based / 'collector.py'


def main():
    args = sys.argv[1:]
    if args == ['--check-release']:
        print(f'collector-release-{BUNDLED_VERSION}')
        return 0
    based = Path(__file__).resolve().parent
    data = (Path(os.environ['LOCALAPPDATA']) if os.name == 'nt' and os.getenv('LOCALAPPDATA')
            else Path.home() / '.local/share') / 'CodexUsageSync'
    # Hand control to a verified active updater before it checks for the next
    # release, so changes to update logic take effect after their first install.
    program = choose_program([], based, data)
    if program.name == 'collector.py':
        program = choose_program(args, based, data)
    return subprocess.call([sys.executable, '-I', str(program), *args])


if __name__ == '__main__':
    raise SystemExit(main())
