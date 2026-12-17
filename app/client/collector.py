"""Codex quota dashboard collector. Uploads allowlisted usage metadata only."""
import argparse
import base64
import ctypes
import contextlib
import signal
import shutil
import queue as queue_module
import subprocess
import threading
import getpass
import hashlib
import io
import json
import logging
import os
import re
import secrets
import socket
import ssl
import sys
import sqlite3
import time
import webbrowser
from contextlib import contextmanager
from ctypes import wintypes
from datetime import datetime, timezone
from functools import lru_cache
from http.client import IncompleteRead
from pathlib import Path
from urllib import error, parse, request

DATA_DIR = (Path(os.environ["LOCALAPPDATA"]) if os.name == "nt" and os.getenv("LOCALAPPDATA")
            else Path.home() / ".local/share") / "CodexUsageSync"
SETTINGS = DATA_DIR / "device.json"
DEFAULT_HOME = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
WINDOWS = (300, 10080)
COLLECTOR_VERSION = 6
LOG = logging.getLogger("sync")
KEYCHAIN_MARKER = "macos-keychain:v1"
MODEL_SLUG = re.compile(
    r"(?:gpt-(?:[0-9]+(?:\.[0-9]+)*o?|oss)|o[0-9]+|codex)"
    r"(?:-(?:astra|sol|luna|terra|mini|nano|codex|max|spark|pro|preview|turbo|chat|latest|auto|review))*"
    r"(?:-[0-9]{4}(?:-[0-9]{2}-[0-9]{2})?)?"
)


def public_model(value):
    if not isinstance(value, str) or len(value) > 96:
        return None
    slug = value.lower().removeprefix("openai/")
    return slug if MODEL_SLUG.fullmatch(slug) else None


def timestamp(value):
    if isinstance(value, (int, float)):
        return int(value)
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def dpapi(value, decrypt=False):
    class Blob(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("data", ctypes.c_void_p)]
    buf = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.cast(buf, ctypes.c_void_p))
    result = Blob()
    transform = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not transform(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(result.data, result.length)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


@lru_cache(maxsize=1)
def mac_frameworks():
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    sec = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
    ptr, index = ctypes.c_void_p, ctypes.c_long
    status = ctypes.c_int32
    functions = (
        (cf.CFRelease, None, [ptr]),
        (cf.CFDictionaryCreateMutable, ptr, [ptr, index, ptr, ptr]),
        (cf.CFDictionarySetValue, None, [ptr, ptr, ptr]),
        (cf.CFStringCreateWithCString, ptr, [ptr, ctypes.c_char_p, ctypes.c_uint32]),
        (cf.CFDataCreate, ptr, [ptr, ctypes.c_char_p, index]),
        (cf.CFDataGetLength, index, [ptr]),
        (cf.CFDataGetBytePtr, ptr, [ptr]),
        (sec.SecItemAdd, status, [ptr, ctypes.POINTER(ptr)]),
        (sec.SecItemUpdate, status, [ptr, ptr]),
        (sec.SecItemCopyMatching, status, [ptr, ctypes.POINTER(ptr)]),
        (sec.SecItemDelete, status, [ptr]),
    )
    for function, result, arguments in functions:
        function.restype, function.argtypes = result, arguments
    return cf, sec


def mac_keychain(purpose, action, value=None):
    """Read or write our two generic-password items using Apple's Security framework."""
    cf, sec = mac_frameworks()
    ptr = ctypes.c_void_p
    service = b"CodexUsageSync"
    account = (digest(str(DATA_DIR.resolve())) + ":" + purpose).encode("ascii")
    with contextlib.ExitStack() as refs:
        def own(ref):
            if not ref:
                raise MemoryError("无法读取钥匙串。")
            refs.callback(cf.CFRelease, ref)
            return ref

        def field(dictionary, name, item):
            cf.CFDictionarySetValue(dictionary, ptr.in_dll(sec, name), item)

        def dictionary():
            keys = ctypes.byref(ctypes.c_byte.in_dll(cf, "kCFTypeDictionaryKeyCallBacks"))
            values = ctypes.byref(ctypes.c_byte.in_dll(cf, "kCFTypeDictionaryValueCallBacks"))
            return own(cf.CFDictionaryCreateMutable(None, 0, keys, values))

        query = dictionary()
        field(query, "kSecClass", ptr.in_dll(sec, "kSecClassGenericPassword"))
        for key, text in (("kSecAttrService", service), ("kSecAttrAccount", account)):
            field(query, key, own(cf.CFStringCreateWithCString(None, text, 0x08000100)))  # UTF-8
        if action == "read":
            field(query, "kSecReturnData", ptr.in_dll(cf, "kCFBooleanTrue"))
            result = ptr()
            status = sec.SecItemCopyMatching(query, ctypes.byref(result))
            if status == 0:
                own(result)
                return ctypes.string_at(cf.CFDataGetBytePtr(result), cf.CFDataGetLength(result)).decode("utf-8")
        elif action == "write":
            data = value.encode("utf-8")
            secret = own(cf.CFDataCreate(None, data, len(data)))
            update = dictionary()
            field(update, "kSecValueData", secret)
            status = sec.SecItemUpdate(query, update)
            if status == -25300:  # errSecItemNotFound
                field(query, "kSecValueData", secret)
                status = sec.SecItemAdd(query, None)
        elif action == "delete":
            status = sec.SecItemDelete(query)
            if status == -25300:
                return
        else:
            raise ValueError("未知钥匙串操作。")
        if status == -25300:
            raise RuntimeError("找不到这台 Mac 的钥匙串凭据，请重新绑定设备。")
        if status:
            raise RuntimeError(f"无法访问 macOS 登录钥匙串（{status}），请解锁后重试。")


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ServerError(RuntimeError):
    def __init__(self, status, route, error_code=None):
        self.status = status
        self.error_code = error_code
        if route == "api/enroll-device" and status in (400, 403, 404, 409, 410, 422):
            message = "无法使用这个邀请码或配对码，请核对后重试。"
        elif route == "api/browser-approve" and status in (400, 403, 404, 409, 410, 422):
            message = "登录请求无效或已过期，请回网页重新复制登录请求。"
        else:
            message = f"Server returned HTTP {status} at {route}"
        super().__init__(message)


def request_json(url, payload, headers, *, replay_safe):
    for attempt in range(2):
        req = request.Request(url, payload, headers)
        try:
            with request.build_opener(NoRedirect()).open(req, timeout=10 if attempt else 35) as response:
                return json.load(response)
        except (OSError, IncompleteRead) as exc:
            reason = exc.reason if isinstance(exc, error.URLError) else exc
            if attempt or not replay_safe or not isinstance(
                    reason, (ssl.SSLEOFError, ConnectionError, TimeoutError, IncompleteRead)):
                raise
            LOG.info("Retrying interrupted board connection (%s)", type(reason).__name__)
            time.sleep(1)


def post(settings, route, body):
    headers = {"Content-Type": "application/json", "User-Agent": f"CodexUsageSync/{COLLECTOR_VERSION}"}
    if "credential" in settings:
        headers["Authorization"] = "Bearer " + read_protected(settings["credential"], server=settings["server"])
    payload = None if body is None else json.dumps(body, separators=(",", ":")).encode()
    # The board deduplicates sync rows. Account pinning, enrollment and login
    # are writes that must not be replayed when an HTTP response is lost.
    replay_safe = route == "api/sync" or (route == "api/account-scope" and body is None)
    try:
        return request_json(settings["server"] + route, payload, headers, replay_safe=replay_safe)
    except error.HTTPError as exc:
        with exc:
            if exc.code == 401 and route in ("api/device-login-code", "api/browser-approve"):
                raise RuntimeError("设备绑定已失效。请在看板中确认设备状态后重新配对。") from None
            reason = None
            if exc.code in (409, 422):
                try:
                    details = json.loads(exc.read(4096))
                    if isinstance(details, dict) and isinstance(details.get("error_code"), str):
                        reason = details["error_code"]
                except ValueError:
                    pass
            if exc.code == 409 and route in ("api/sync", "api/account-scope"):
                messages = {
                    "client_outdated": "采集器版本过旧。请从看板重新下载安装同步，原有绑定会保留。",
                    "scope_missing": "管理员还没有确认看板的共用账号。",
                    "scope_conflict": "当前账号与看板的共用账号不符，请检查 Codex 登录的工作区。",
                    "row_conflict": "本批记录包含其他账号或无法确认来源的记录，未上传。",
                    "anchor_missing": "尚未收到匹配的共用账号额度快照，稍后会自动重试。",
                }
                raise RuntimeError(messages.get(reason, "服务器暂未接受这批记录，请检查采集器和看板的版本。")) from None
            raise ServerError(exc.code, route, reason) from None


def mac_script(source):
    # The URL/confirmation details go over stdin, never in the process list.
    result = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-"],
                            input=source, encoding="utf-8", stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=125)
    if result.returncode:
        raise RuntimeError("macOS 无法打开看板操作窗口，请在当前登录的桌面重试。")
    return result.stdout.strip() == "true"


def launch_dashboard_url(url):
    if sys.platform == "darwin":
        return mac_script("ObjC.import('AppKit');\n"
                          f"const url = $.NSURL.URLWithString({json.dumps(url)});\n"
                          "Boolean($.NSWorkspace.sharedWorkspace.openURL(url));")
    if os.name == "nt":
        # Ask Windows which executable owns HTTPS. ShellExecute can hang on the
        # registered Edge DDE/activation path even when an Edge window is open.
        query = ctypes.windll.shlwapi.AssocQueryStringW
        query.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
                          wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        capacity = wintypes.DWORD(32768)
        out = ctypes.create_unicode_buffer(capacity.value)
        result = query(0x1000, 2, "https", "open", out, ctypes.byref(capacity))
        executable = Path(out.value)
        if (result == 0 and executable.is_absolute() and executable.is_file()
                and executable.name.lower() in {"msedge.exe","chrome.exe","firefox.exe","brave.exe","vivaldi.exe"}):
            subprocess.Popen([str(executable),url], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
            return True
    return webbrowser.open_new_tab(url)


def bound_device():
    if not SETTINGS.is_file():
        raise RuntimeError("请先运行安装程序，将此设备绑定到看板。")
    settings = json.loads(SETTINGS.read_text("utf-8"))
    target = parse.urlsplit(settings["server"])
    if target.scheme != "https" or not target.hostname or target.username is not None or target.query or target.fragment:
        raise ValueError("绑定的看板地址无效，请检查设备配置。")
    return settings, target


def device_login_code(*, manual=False):
    settings, target = bound_device()
    code = post(settings, "api/device-login-code", {"manual":True} if manual else {}).get("code")
    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", code):
        raise RuntimeError("看板没有返回登录码，请重试。")
    return target, code


def show_device_login_code():
    if sys.stdout is None or not sys.stdout.isatty():
        raise RuntimeError("请在本机终端打开「安装同步」，选择 4 显示登录码。")
    target, code = device_login_code(manual=True)
    print(f"请在 {target.geturl()} 的「设备登录码」栏填入下面一行，再点击「在此浏览器登录」：\n")
    print(code)
    print("\n两分钟内有效，只能使用一次。")


def open_dashboard():
    target, code = device_login_code()
    fragment = parse.urlencode({"device-login": code})
    # Only the configured HTTPS origin receives the handoff. Fragments stay out
    # of HTTP request targets, reverse-proxy logs and Referer headers.
    try:
        started = launch_dashboard_url(target._replace(fragment=fragment).geturl())
    except Exception:
        started = False
    if not started:
        raise RuntimeError("无法打开默认浏览器。请设置默认浏览器后，再次打开看板。")


def clipboard_text():
    if sys.platform == "darwin":
        with subprocess.Popen(["/usr/bin/pbpaste", "-Prefer", "txt"], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=dict(os.environ, LC_ALL="en_US.UTF-8")) as proc:
            timer = threading.Timer(5, proc.kill)
            timer.start()
            try:
                data = proc.stdout.read(16385)
                if len(data) > 16384:
                    proc.kill()
                    return ""
                return data.decode("utf-8", errors="replace") if proc.wait() == 0 else ""
            finally:
                timer.cancel()
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user.GetClipboardData.argtypes = [wintypes.UINT]
    user.GetClipboardData.restype = wintypes.HANDLE
    kernel.GlobalSize.argtypes = [wintypes.HANDLE]
    kernel.GlobalSize.restype = ctypes.c_size_t
    kernel.GlobalLock.argtypes = [wintypes.HANDLE]
    kernel.GlobalLock.restype = ctypes.c_void_p
    kernel.GlobalUnlock.argtypes = [wintypes.HANDLE]
    if not user.OpenClipboard(None):
        raise RuntimeError("剪贴板正被占用，请稍后再试。")
    try:
        handle = user.GetClipboardData(13)  # CF_UNICODETEXT
        size = kernel.GlobalSize(handle) if handle else 0
        if not 2 <= size <= 16384:
            return ""
        address = kernel.GlobalLock(handle)
        if not address:
            return ""
        try:
            return ctypes.string_at(address, size).decode("utf-16-le", errors="replace").split("\0", 1)[0]
        finally:
            kernel.GlobalUnlock(handle)
    finally:
        user.CloseClipboard()


def confirm_login(message):
    if sys.platform == "darwin":
        return mac_script("const app = Application.currentApplication(); app.includeStandardAdditions = true;\n"
                          "function approve() { try {\n"
                          f"const reply = app.displayDialog({json.dumps(message)}, "
                          "{withTitle:'确认看板登录',buttons:['取消','确认登录'],defaultButton:'取消',"
                          "cancelButton:'取消',givingUpAfter:120});\n"
                          "return !reply.gaveUp && reply.buttonReturned === '确认登录';\n"
                          "} catch(e) { if(e.errorNumber === -128) return false; throw e; } }\napprove();")
    # MB_YESNO | MB_ICONQUESTION | MB_DEFBUTTON2. Enter defaults to cancel.
    return ctypes.windll.user32.MessageBoxW(None, message, "确认看板登录", 0x124) == 6


def approve_browser():
    settings, target = bound_device()
    if os.name != "nt" and sys.platform != "darwin":
        raise RuntimeError("当前系统请使用 open 或 login-code 登录看板。")
    try:
        payload = json.loads(clipboard_text())
    except ValueError:
        payload = None
    if (not isinstance(payload, dict) or payload.get("type") != "codex-usage-login"
            or payload.get("server") != target.geturl()
            or not isinstance(payload.get("challenge"), str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", payload["challenge"])
            or not isinstance(payload.get("compare"), str)
            or not re.fullmatch(r"[0-9]{6}", payload["compare"])):
        raise ValueError("请先到已绑定的看板点击「复制登录请求」，再打开此快捷方式。")
    comparison = payload["compare"]
    if not confirm_login(f"{target.geturl()}\n\n网页也显示 {comparison} 吗？\n"
                         "数字一致时再确认，让这个浏览器以本机成员身份登录。"):
        return
    approval = {"challenge": payload["challenge"], "compare": comparison}
    if not post(settings, "api/browser-approve", approval).get("ok"):
        raise RuntimeError("未能确认请求，请回网页重试。")


def open_log(path):
    if path.suffix != ".zst":
        return path.open("rb")
    try:
        from compression import zstd
        return zstd.open(path, "rb")
    except ImportError:
        import zstandard
        return io.BufferedReader(zstandard.open(path, "rb"))


def files(home, since):
    for folder in ("sessions", "archived_sessions"):
        for path in (home / folder).rglob("*.jsonl*"):
            if path.suffix in (".jsonl", ".zst") and path.is_file() and path.stat().st_mtime >= since:
                yield path


def protect(value, purpose="credential", server=None):
    if sys.platform == "darwin":
        if not server:
            raise ValueError("钥匙串绑定需要看板地址。")
        mac_keychain(purpose, "write", json.dumps({"server":server,"value":value}, separators=(",",":")))
        return KEYCHAIN_MARKER
    data = value.encode("utf-8")
    return base64.b64encode(dpapi(data) if os.name == "nt" else data).decode("ascii")


def read_protected(value, purpose="credential", server=None):
    if value == KEYCHAIN_MARKER:
        if sys.platform != "darwin":
            raise RuntimeError("请在原来的 Mac 上读取此设备配置。")
        saved = json.loads(mac_keychain(purpose, "read"))
        if not server or saved["server"] != server:
            raise RuntimeError("看板地址与钥匙串中的绑定不一致，请核对原看板地址。")
        return saved["value"]
    data = base64.b64decode(value)
    # Older macOS versions kept the base64-encoded value in a mode-0600 file.
    return (dpapi(data, decrypt=True) if os.name == "nt" and sys.platform != "darwin" else data).decode("utf-8")


def clear_pending(path):
    if sys.platform == "darwin":
        mac_keychain("pending", "delete")
    path.unlink(missing_ok=True)


def forget_local():
    clear_pending(SETTINGS.with_name("enrollment.pending"))
    mac_keychain("credential", "delete")
    SETTINGS.unlink(missing_ok=True)


def save_json(path, data):
    tmp = path.with_suffix(".new")
    with os.fdopen(os.open(tmp, os.O_TRUNC | os.O_CREAT | os.O_WRONLY, 0o600), "w", encoding="utf-8") as stream:
        json.dump(data, stream)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)


def ask_member_name():
    while True:
        name = input("你希望大家在看板上怎么称呼你？ ").strip()
        if 1 <= len(name) <= 64 and all(ord(char) >= 32 for char in name):
            return name
        print("请填写 1 到 64 个字的昵称。")


def setup(args):
    if SETTINGS.exists():
        raise ValueError("这台电脑已经绑定。")
    supplied = args.server
    if not supplied:
        packaged = Path(__file__).with_name("server-url.txt")
        if not packaged.is_file():
            raise ValueError("请用 --server 指定看板的 HTTPS 地址。")
        supplied = packaged.read_text("utf-8-sig").strip()
    url = supplied.rstrip("/") + "/"
    target = parse.urlsplit(url)
    if target.scheme != "https" or not target.hostname or target.username is not None or target.query or target.fragment:
        raise ValueError("Server URL must be HTTPS and have no credentials/query/fragment.")
    if not 0 <= args.history_days <= 90:
        raise ValueError("history-days must be between 0 and 90.")
    home = Path(args.codex_home).expanduser().resolve()
    pending_file = SETTINGS.with_name("enrollment.pending")
    if pending_file.exists():
        # If the server already committed but the response was lost, retry with
        # exactly the same code and secret to recover the same device.
        pending = json.loads(pending_file.read_text("utf-8"))
        saved = json.loads(read_protected(pending, "pending", url))
        settings, body = saved["settings"], saved["body"]
        if settings["server"] != url:
            raise ValueError("上次安装尚未完成，请先用原看板地址重试。")
        if sys.platform == "darwin" and pending != KEYCHAIN_MARKER:
            save_json(pending_file, protect(json.dumps(saved), "pending", url))
    else:
        code = (os.getenv("CODEX_USAGE_PAIR_CODE") or getpass.getpass("邀请码（已有成员可用配对码）: ")).strip()
        if not code:
            raise ValueError("请填写邀请码或配对码。")
        device = (os.getenv("CODEX_USAGE_DEVICE_NAME") or socket.gethostname() or "我的电脑").strip()[:48]
        since = int(time.time()) - args.history_days * 86400
        settings = {"server": url, "home": str(home), "since": since}
        body = {"code": code, "device_name": device, "enrollment_secret": secrets.token_urlsafe(32)}
        save_json(pending_file, protect(json.dumps({"settings": settings, "body": body}), "pending", url))
    while True:
        try:
            result = post(settings, "api/enroll-device", body)
            break
        except ServerError as exc:
            if exc.error_code in ("name_required", "name_taken", "name_invalid"):
                if exc.error_code == "name_taken":
                    print("这个昵称已经有人用了，换一个试试。")
                elif exc.error_code == "name_invalid":
                    print("请换一个 1 到 64 个字的昵称。")
                body["name"] = ask_member_name()
                # Keep the selected name, invite and secret together across a lost reply.
                save_json(pending_file, protect(json.dumps({"settings": settings, "body": body}), "pending", url))
                continue
            if exc.status in (400, 401, 403, 409, 410, 422):
                clear_pending(pending_file)
            raise
    if not secrets.compare_digest(result["token"], body["enrollment_secret"]):
        raise RuntimeError("服务器返回的绑定信息与本机请求不符。")
    settings["credential"] = protect(result["token"], server=url)
    settings["device_id"] = result["device_id"]
    save_json(SETTINGS, settings)
    clear_pending(pending_file)
    print(f"已绑定到 {result['username']}。")


def valid_tag(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def database(account):
    if not valid_tag(account):
        raise ValueError("必须先确认看板绑定的共享账号。")
    # Older checkpoints and queued rows never recorded their own account.
    # Leave that database untouched. Per-account v2 queues start with a full replay.
    db = sqlite3.connect(DATA_DIR / f"queue-v2-{account}.sqlite3")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS checkpoints(path TEXT PRIMARY KEY, size INTEGER, modified INTEGER,
        offset INTEGER, state TEXT);
    CREATE TABLE IF NOT EXISTS outbox(kind TEXT, id TEXT, data TEXT, PRIMARY KEY(kind,id));
    """)
    db.execute("PRAGMA user_version=2")
    return db


def queue(db, kind, key, item):
    db.execute("""INSERT INTO outbox VALUES(?,?,?) ON CONFLICT(kind,id) DO UPDATE SET
        data=CASE WHEN json_type(outbox.data,'$.estimate') IS NOT NULL
                      AND json_type(excluded.data,'$.estimate') IS NULL THEN excluded.data
                  ELSE json_set(outbox.data,'$.model',json_extract(excluded.data,'$.model')) END
        WHERE outbox.kind='usage' AND (
            (json_type(outbox.data,'$.estimate') IS NOT NULL AND json_type(excluded.data,'$.estimate') IS NULL)
            OR (json_extract(outbox.data,'$.model') IS NULL AND json_extract(excluded.data,'$.model') IS NOT NULL
                AND json_type(outbox.data,'$.estimate') IS json_type(excluded.data,'$.estimate')))""",
        (kind,key,json.dumps(item,separators=(",",":"))))


def usage_item(key, ts, data, account, model):
    numbers = {k: int(data.get(k) or 0) for k in ("input_tokens", "cached_input_tokens", "output_tokens")}
    if min(numbers.values()) < 0 or numbers["cached_input_tokens"] > numbers["input_tokens"]:
        return
    ident = digest(key)
    if numbers["input_tokens"] or numbers["output_tokens"]:
        item = {"account_tag":account, "id":ident, "ts":ts, "input":numbers["input_tokens"],
                "cached":numbers["cached_input_tokens"], "output":numbers["output_tokens"]}
        if model:
            item["model"] = model
        return item


def record_usage(db, key, ts, data, account, model=None):
    item = usage_item(key, ts, data, account, model)
    if item:
        queue(db, "usage", item["id"], item)


def record_snapshot(db, ts, limits, account):
    if not limits or limits.get("limit_id") not in (None, "codex"):
        return
    for key in ("primary", "secondary"):
        window = limits.get(key) or {}
        minutes = window.get("window_minutes")
        used = window.get("used_percent")
        if minutes not in WINDOWS or not isinstance(used,(float,int)) or not 0 <= used <= 100 or not window.get("resets_at"):
            continue
        reset = timestamp(window["resets_at"])
        if reset <= ts or reset > ts + minutes*60 + 86400:
            continue
        queue(db, "snapshots", f"{ts}:{minutes}:{reset}:{used}",
              {"account_tag":account, "ts":ts, "window_minutes":minutes, "used":used, "reset":reset, "source":"log"})


def account_evidence(data, account):
    if not isinstance(data, dict):
        return None
    if any(data[key] not in ("chatgpt", "chatgptAuthTokens") for key in ("auth_mode","authMode") if key in data):
        return False
    # A creator, user, session or thread identifier is not request billing evidence.
    ids = [data[key] for key in ("chatgpt_account_id","account_id","chatgptAccountId","accountId") if key in data]
    if ids:
        return all(isinstance(raw, str) and raw and digest(raw) == account for raw in ids)
    return None


def provider_evidence(data):
    if not isinstance(data, dict):
        return None
    if any(data.get(key) for key in ("gateway","usage_url","usageUrl","base_url","baseUrl")):
        return False
    names = [data[key] for key in ("model_provider","modelProvider","model_provider_id","modelProviderId",
                                   "provider_id","providerId","provider")
             if key in data]
    return all(name == "openai" for name in names) if names else None


def first_party_event(header_provider, *payloads):
    details = [provider_evidence(payload) for payload in payloads]
    if header_provider is False or False in details:
        return False
    return True in details or header_provider is True


def quota_anchors(info):
    """Only the paired board supplies resets observed on a verified live account."""
    entries = info.get("quota_anchors")
    if not isinstance(entries, list):
        return set()
    return {tuple(pair) for pair in entries
            if isinstance(pair, list) and len(pair) == 2 and all(type(v) is int for v in pair)
            and pair[0] in WINDOWS and pair[1] > 0}


def usage_counts(data):
    if isinstance(data, dict):
        counts = [data.get(k) for k in ("input_tokens", "cached_input_tokens", "output_tokens")]
        if all(type(n) is int and n >= 0 for n in counts) and counts[1] <= counts[0]:
            return counts


def event_time(stamp):
    return stamp if type(stamp) in (float, int) else datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def match_estimate(db, pending, stamp, data, account, provider, anchors, waiting):
    """Consume only the very next usage event. A delayed/duplicate quota update is insufficient."""
    item = pending["item"]
    ts = item["ts"]
    if not 0 <= event_time(stamp) - pending["time"] <= 15:
        return
    info, limits = data.get("info"), data.get("rate_limits")
    if not isinstance(info, dict) or not isinstance(limits, dict) or limits.get("limit_id") != "codex":
        return
    last = info.get("last_token_usage")
    if usage_counts(last) != [item["input"], item["cached"], item["output"]]:
        return
    for source in (data, info, last, limits):
        if account_evidence(source, account) is False:
            return
        for field in ("thread_id", "session_id", "turn_id", "response_id"):
            if field in source and (not isinstance(source[field], str)
                                    or digest(source[field]) != pending["ids"].get(field)):
                return
    if not first_party_event(provider, data, info, last, limits):
        return

    # The entire set of reported Codex windows must agree. Never infer ownership
    # from a shared thread creator, login, plan, or a rounded reset alone.
    observed = {}
    for side in ("primary", "secondary"):
        window = limits.get(side)
        if window is None:
            continue
        if not isinstance(window, dict) or account_evidence(window, account) is False:
            return
        minutes, reset = window.get("window_minutes"), window.get("resets_at")
        if (type(minutes) is not int or minutes not in WINDOWS or minutes in observed
                or type(reset) is not int or not reset - minutes * 60 <= ts < reset):
            return
        observed[minutes] = reset
    if not observed:
        return
    missing = set(observed.items()) - anchors
    if missing:
        # Keep only a local digest of the missing window, never its account or usage.
        waiting.update(digest(f"{m}:{r}") for m, r in missing)
        return
    for minutes, reset in observed.items():
        # Ignore an old window retained by an open conversation after an early reset.
        if any(m == minutes and r > reset + 120 and r - m * 60 <= ts for m, r in anchors):
            return
    longest = max(observed)
    item["estimate"] = [longest, observed[longest]]
    queue(db, "usage", item["id"], item)


def scan_file(db, path, settings):
    account = settings.get("account")
    if not valid_tag(account):
        return
    stat = path.stat()
    key = str(path)
    row = db.execute("SELECT size,modified,offset,state FROM checkpoints WHERE path=?", (key,)).fetchone()
    anchors = settings.get("quota_anchors", set())
    if row:
        state = json.loads(row[3])
        # Replay v2 files once, then only revisit a closed file when a previously
        # missing trusted reset becomes available (including from another device).
        if "waiting" not in state or (state["waiting"] and
                set(state["waiting"]).intersection(digest(f"{m}:{r}") for m,r in anchors)):
            row = None
    if row and row[:2] == (stat.st_size, stat.st_mtime_ns):
        return
    with open_log(path) as stream:
        header = stream.readline()
        if not header.endswith(b"\n"):
            return
        first = json.loads(header)
        if not isinstance(first,dict):
            return
        meta = first.get("payload") if first.get("type") == "session_meta" else {}
        if not isinstance(meta,dict):
            return
        header_provider = provider_evidence(meta)
        creator = meta.get("creator_account_id")
        expected_creator = (isinstance(creator, str) and digest(creator) == account
                            and account_evidence(meta, account) is not False)
        first_line = None if meta else header
        if row and path.suffix == ".jsonl" and stat.st_size > row[0]:
            first_line = None
            stream.seek(row[2])
        else:
            state = {"modern": False, "last_total": 0}
        turns = state.setdefault("turns", {})
        waiting = set(state.get("waiting", []))
        session_id = meta.get("id") or meta.get("session_id") or path.name.split(".jsonl")[0]
        legacy = []
        # Legacy forks replay their parent's counts and may rewrite timestamps. Ignore their
        # inherited opening batch, taking the prior cumulative value as the starting baseline.
        header_ts = timestamp(meta["timestamp"]) if meta.get("timestamp") else 0
        while True:
            position = stream.tell()
            line = first_line or stream.readline()
            first_line = None
            if not line or not line.endswith(b"\n"):
                break
            if not any(tag in line for tag in (b'"token_usage_record"', b'"token_count"', b'"turn_context"', b'"task_started"')):
                continue
            try:
                msg = json.loads(line)
                if not isinstance(msg,dict):
                    continue
                data = msg.get("payload") or {}
                if not isinstance(data,dict):
                    continue
                kind = msg.get("type")
                turn = data.get("turn_id")
                is_count = kind == "event_msg" and data.get("type") == "token_count"
                if (kind in ("turn_context", "token_usage_record") or is_count
                        or (kind == "event_msg" and data.get("type") == "task_started")):
                    pending = state.pop("pending", None)
                if kind == "turn_context":
                    context = [public_model(data.get("model")), provider_evidence(data)]
                    if account_evidence(data, account) is False:
                        context[1] = False
                    state["active_context"] = context
                    if turn:
                        turns[turn] = context
                        if len(turns)>64:
                            del turns[next(iter(turns))]
                    continue
                if kind == "event_msg" and data.get("type") == "task_started":
                    state["active_context"] = turns.get(turn)
                    continue
                stamp = msg.get("timestamp")
                ts = timestamp(stamp)
                # An explicit request model wins, including an unrecognized
                # model: never mislabel it as the active turn's default.
                context_model, turn_provider = (turns.get(turn) if turn else state.get("active_context")) or (None, None)
                if turn_provider is False or header_provider is False:
                    continue
                provider = turn_provider if turn_provider is not None else header_provider
                model = public_model(data["model"]) if data.get("model") else context_model
                if kind == "token_usage_record" and data.get("response_id"):
                    state["modern"] = True
                    usage = data.get("usage") or {}
                    evidence = (account_evidence(data, account), account_evidence(usage, account))
                    if (ts >= settings["since"] and data.get("thread_id", session_id) == session_id
                            and True in evidence and False not in evidence
                            and isinstance(usage, dict) and first_party_event(provider, data, usage)):
                        record_usage(db, "req:" + data["response_id"], ts, usage, account, model)
                    elif (ts >= settings["since"] and expected_creator and evidence == (None, None)
                          and meta.get("id") and data.get("thread_id") == meta["id"]
                          and ("session_id" not in meta or data.get("session_id") == meta["session_id"])
                          and usage_counts(usage) and first_party_event(provider, data, usage)):
                        item = usage_item("req:" + data["response_id"], ts, usage, account, model)
                        if item:
                            ids = {k: digest(data[k]) for k in ("thread_id", "session_id", "turn_id", "response_id")
                                   if isinstance(data.get(k), str)}
                            state["pending"] = {"item": item, "ids": ids, "time": event_time(stamp)}
                    continue
                if not is_count:
                    continue
                if pending and expected_creator:
                    match_estimate(db, pending, stamp, data, account, provider, anchors, waiting)
                limits = data.get("rate_limits")
                event_account = account_evidence(data, account)
                if (ts >= settings["since"] and event_account is not False and account_evidence(limits, account) is True
                        and first_party_event(provider, data, limits)):
                    record_snapshot(db, ts, limits, account)
                info = data.get("info") or {}
                if state["modern"] or not isinstance(info,dict):
                    continue
                last = info.get("last_token_usage")
                # token_count events may repeat the last response when only quota changes.
                # The account on that response, rather than the current quota event, owns its tokens.
                if (event_account is False or account_evidence(info,account) is False
                        or account_evidence(last,account) is not True
                        or not first_party_event(provider, data, info, last)):
                    continue
                cumulative = info.get("total_token_usage") or {}
                if not isinstance(cumulative,dict):
                    continue
                total = int(cumulative.get("total_tokens") or 0)
                if total <= 0 or total == state["last_total"]:
                    continue
                state["last_total"] = total
                if meta.get("forked_from_id"):
                    # Replayed events generally share a timestamp; a client lacking a reliable
                    # fork boundary must not attribute inherited history to this device.
                    if not state.get("fork_stamp"):
                        state["fork_stamp"] = stamp
                    if stamp == state["fork_stamp"] or ts < header_ts:
                        continue
                if ts >= settings["since"] and last:
                    legacy.append((f"legacy:{session_id}:{total}:{stamp}", ts, last, account, model))
            except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
                state.pop("pending", None)
                continue
        if not state["modern"]:
            for item in legacy:
                record_usage(db, *item)
        # Persist only complete lines. If the writer finishes a partial row later,
        # resume from the beginning of that row.
        state["waiting"] = sorted(waiting)
        db.execute("INSERT OR REPLACE INTO checkpoints VALUES(?,?,?,?,?)",
                   (key, stat.st_size, stat.st_mtime_ns, position, json.dumps(state)))


def codex_executable():
    native = shutil.which("codex.exe" if os.name == "nt" else "codex")
    if native:
        return native
    if os.name == "nt":
        # The Store package directory changes with every Codex Desktop update.
        # Task Scheduler does not necessarily inherit the interactive terminal's PATH.
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command",
             "(Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation"],
            capture_output=True, text=True, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode == 0 and result.stdout.strip():
            bundled = Path(result.stdout.strip()) / "app/resources/codex.exe"
            if bundled.is_file():
                return str(bundled)
    else:
        for candidate in (Path("/Applications/Codex.app/Contents/Resources/codex"),
                          Path.home() / "Applications/Codex.app/Contents/Resources/codex",
                          Path.home() / ".local/bin/codex", Path("/opt/homebrew/bin/codex"),
                          Path("/usr/local/bin/codex")):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


def windows_job(proc):
    """Own the app-server and its children; closing this handle terminates the entire job."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = wintypes.HANDLE
    ptr = ctypes.c_void_p
    size = ctypes.c_size_t

    class Limits(ctypes.Structure):
        _fields_ = [("process_time",ctypes.c_int64), ("job_time",ctypes.c_int64),
                    ("flags",wintypes.DWORD), ("min_working_set",size), ("max_working_set",size),
                    ("process_limit",wintypes.DWORD), ("affinity",size),
                    ("priority",wintypes.DWORD), ("scheduling",wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("basic",Limits), ("io",ctypes.c_uint64 * 6),
                    ("memory_limits",size * 4)]

    kernel.CreateJobObjectW.argtypes = [ptr,wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = handle
    kernel.SetInformationJobObject.argtypes = [handle,ctypes.c_int,ptr,wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [handle,handle]
    kernel.CloseHandle.argtypes = [handle]
    job = kernel.CreateJobObjectW(None,None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = Extended()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            or not kernel.AssignProcessToJobObject(job, int(proc._handle))):
        failure = ctypes.get_last_error()
        kernel.CloseHandle(job)
        raise ctypes.WinError(failure)
    return lambda: kernel.CloseHandle(job)


@contextmanager
def app_server(exe, home):
    env = dict(os.environ, CODEX_HOME=str(home))
    env.pop("CODEX_USAGE_PAIR_CODE",None)
    options = ({"creationflags":subprocess.CREATE_NO_WINDOW} if os.name == "nt"
               else {"start_new_session":True})
    proc = subprocess.Popen([exe,"app-server"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL,cwd=str(DATA_DIR),env=env,**options)
    close_job = None
    try:
        if os.name == "nt":
            close_job = windows_job(proc)
        replies = queue_module.Queue()
        def read_replies():
            try:
                for line in proc.stdout:
                    msg = json.loads(line)
                    if type(msg.get("id")) is int and ("result" in msg or "error" in msg):
                        replies.put(msg)
            except (OSError, ValueError):
                pass
            finally:
                replies.put(None)
        reader = threading.Thread(target=read_replies, daemon=True)
        reader.start()
        deadline = time.monotonic()+15
        def send(msg):
            proc.stdin.write((json.dumps(msg)+"\n").encode())
            proc.stdin.flush()
        def rpc(number, method, params):
            send({"method":method, "id":number, "params":params})
            while True:
                reply = replies.get(timeout=max(0, deadline-time.monotonic()))
                if reply is None:
                    raise RuntimeError("Codex app-server closed its output.")
                if reply["id"]==number:
                    if not isinstance(reply.get("result"),dict):
                        raise RuntimeError("Codex did not provide requested account information.")
                    return reply["result"]
        rpc(1,"initialize",{"clientInfo":{"name":"codex-usage-monitor","version":"1"},
                            "capabilities":{"experimentalApi":True}})
        send({"method":"initialized"})
        yield rpc
    finally:
        with contextlib.suppress(OSError):
            proc.stdin.close()
        if close_job:
            close_job()
        elif os.name == "nt":
            # A restrictive external Windows job may disallow nested assignment.
            # No RPC ran in this case; tear down all children from process startup.
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(["taskkill","/PID",str(proc.pid),"/T","/F"],capture_output=True,
                               timeout=3,creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid,signal.SIGKILL)
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=3)
        proc.stdout.close()


def masked_email(value):
    if not isinstance(value, str) or not re.fullmatch(r"[^@\s\x00-\x1f]+@[^@\s\x00-\x1f]+", value):
        return None
    local, domain = value.split("@")
    if not value.isprintable() or len(value) > 254:
        return None
    # Keep only one initial on each side. The domain can identify an employer.
    return f"{local[0] if len(local)>1 else ''}***@{domain[0] if len(domain)>1 else ''}***"


def read_identity(rpc):
    reply = rpc(2, "account/read", {"refreshToken":False})
    if "account" in reply and reply["account"] is None:
        return "signed_out", None, None
    auth, route = reply.get("account"), reply.get("workspaceRouting")
    if isinstance(auth, dict) and auth.get("type") in ("apiKey", "amazonBedrock", "gcp"):
        return "other", None, None
    if isinstance(auth, dict) and auth.get("type") == "chatgpt":
        identity = route.get("chatgptAccountId") if isinstance(route, dict) else None
        if isinstance(identity, str) and identity.strip():
            return "chatgpt", identity, masked_email(auth.get("email"))
    return "unavailable", None, None


def identity_status(kind, identity, expected):
    if kind == "chatgpt":
        if not expected:
            return "unavailable"
        return "shared" if digest(identity) == expected else "other"
    return kind


def local_identity(home):
    exe = codex_executable()
    if not exe:
        raise RuntimeError("请先在这台电脑登录要统计的 Codex 账号。")
    with app_server(exe, home) as rpc:
        _, identity, email = read_identity(rpc)
    if identity is None:
        raise RuntimeError("Codex 尚未提供已登录的 ChatGPT 工作区身份，暂时无法绑定。")
    return identity, email


def shared_scope(settings):
    info = post(settings, "api/account-scope", None)
    settings["quota_anchors"] = quota_anchors(info)
    if "account_tag" not in info:
        raise RuntimeError("服务器未提供共享账号信息，请检查服务端版本。")
    if info["account_tag"] is not None:
        if not valid_tag(info["account_tag"]):
            raise RuntimeError("服务器返回了无效的共享账号信息。")
        return info["account_tag"]
    if info.get("can_initialize") is not True:
        return None
    if not (sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    home = Path(settings["home"])
    try:
        identity, _ = local_identity(home)
    except PROBE_ERRORS:
        print("暂时无法确认本机的 ChatGPT 工作区，请先在 Codex 登录共享账号。")
        return None
    tag = digest(identity)
    print(f"要将当前 Codex 登录的 ChatGPT 账号设为共享账号吗？（工作区指纹 {tag[:12]}）")
    if input("核对后输入「确认」，直接回车可稍后再办：").strip() != "确认":
        return None
    if local_identity(home)[0] != identity:
        raise RuntimeError("确认期间 Codex 账号已切换，请重新确认。")
    response = post(settings, "api/account-scope", {"account_tag":tag})
    if response.get("account_tag") != tag:
        raise RuntimeError("服务器未确认此次账号绑定。")
    return tag


def quota_rows(rpc, account_id, expected, now):
    config = rpc(3, "config/read", {"includeLayers":False}).get("config")
    if (not isinstance(config, dict) or "model_provider" not in config
            or config["model_provider"] not in (None, "openai") or config.get("gateway")
            or "openai" in (config.get("model_providers") or {})
            or config.get("chatgpt_base_url") not in (None, "https://chatgpt.com/backend-api", "https://chatgpt.com/backend-api/")
            or config.get("openai_base_url") not in (None, "https://api.openai.com/v1", "https://api.openai.com/v1/")):
        return []
    result = rpc(4,"account/rateLimits/read",{})
    # Only the account identity from the usage response proves which account
    # supplied its quota. The local login can change while the RPC is in flight.
    if result.get("accountId") != account_id:
        return []
    buckets = result.get("rateLimitsByLimitId")
    general = buckets.get("codex") if buckets else result.get("rateLimits")
    if not general or (general.get("limitId") != "codex" and not (buckets and general.get("limitId") is None)):
        return []
    ts = int(now())
    rows = []
    for side in ("primary","secondary"):
        w = general.get(side) or {}
        minutes, used, reset = w.get("windowDurationMins"), w.get("usedPercent"), w.get("resetsAt")
        if (minutes in WINDOWS and isinstance(used,(int,float)) and 0 <= used <= 100
                and type(reset) is int and ts < reset <= ts+minutes*60+86400):
            rows.append({"account_tag":expected,"ts":ts,"window_minutes":minutes,"used":used,"reset":reset,"source":"live"})
    return rows


PROBE_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError, queue_module.Empty)
PROBE_TIMEOUTS = (queue_module.Empty, subprocess.TimeoutExpired, TimeoutError)


def live_data(rpc, expected, now, *, raise_timeout=False):
    kind, identity, _ = read_identity(rpc)
    status = identity_status(kind, identity, expected)
    if status == "shared":
        try:
            return status, quota_rows(rpc, identity, expected, now)
        except PROBE_ERRORS as exc:
            if raise_timeout and isinstance(exc, PROBE_TIMEOUTS):
                raise
            LOG.info("Live quota unavailable (%s)", type(exc).__name__)
    return status, []


def fetch_live(settings):
    home = Path(settings["home"])
    if not home.is_dir():
        return "unavailable", []
    for attempt in range(2):
        try:
            exe = codex_executable()
            if not exe:
                break
            # The deadline belongs to the whole RPC session. Start fresh and
            # check the identity again in case the user switched accounts.
            with app_server(exe, home) as rpc:
                return live_data(rpc, settings.get("account"), time.time, raise_timeout=not attempt)
        except PROBE_ERRORS as exc:
            # Never log protocol replies (account/read can contain an email) or environment data.
            if not attempt and isinstance(exc, PROBE_TIMEOUTS):
                LOG.info("Retrying timed out Codex probe (%s)", type(exc).__name__)
                time.sleep(1)
                continue
            LOG.info("Live quota unavailable (%s); syncing retained snapshots", type(exc).__name__)
            break
    return "unavailable", []


def show_account():
    home, expected, board = DEFAULT_HOME, None, "本机尚未绑定看板。"
    if SETTINGS.is_file():
        settings, _ = bound_device()
        home = Path(settings["home"])
        try:
            expected = post(settings, "api/account-scope", None).get("account_tag")
            if not valid_tag(expected):
                expected = None
            board = "看板尚未确认共享账号。"
        except PROBE_ERRORS:
            board = "暂时无法连接看板。"
    try:
        exe = codex_executable()
        if not exe or not home.is_dir():
            raise RuntimeError("missing local client")
        with app_server(exe, home) as rpc:
            kind, identity, email = read_identity(rpc)
    except PROBE_ERRORS:
        kind, identity, email = "unavailable", None, None
    if kind == "chatgpt":
        print("本机 Codex 已登录 ChatGPT" + (f"（{email}）" if email else "") + "。")
        if expected is not None:
            board = "当前是看板的共享账号。" if digest(identity) == expected else "当前使用的是其他账号。"
        print(board)
    else:
        print({"other":"本机 Codex 正在使用其他登录方式。",
               "signed_out":"本机 Codex 尚未登录。", "unavailable":"暂时无法确认本机 Codex 账号。"}[kind])



def run_sync():
    settings, _ = bound_device()
    if sys.platform == "darwin":
        if settings["credential"] != KEYCHAIN_MARKER:
            settings["credential"] = protect(read_protected(settings["credential"]), server=settings["server"])
            save_json(SETTINGS, settings)
        pending_file = SETTINGS.with_name("enrollment.pending")
        if pending_file.exists():
            clear_pending(pending_file)
    home = Path(settings["home"])
    account = shared_scope(settings)
    settings["account"] = account
    if not account:
        status, _ = fetch_live(settings)
        if not post(settings, "api/sync", {"usage":[], "snapshots":[], "account_status":status,
                                            "collector_version":COLLECTOR_VERSION}).get("ok"):
            raise RuntimeError("服务器未确认设备状态。")
        LOG.info("等待管理员确认共享账号，本次仅更新了设备状态。")
        return
    # Never take the upload scope from settings created by an older collector.
    with contextlib.closing(database(account)) as db:
        status, snapshots = fetch_live(settings)
        envelope = {"collector_version":COLLECTOR_VERSION, "scope_version":2, "account_tag":account,
                    "account_status":status}
        with db:
            for item in snapshots:
                key = f"live:{item['ts']}:{item['window_minutes']}"
                queue(db, "snapshots", key, item)
        # Commit a newly observed window first. The board independently checks
        # estimates against earlier live readings, even during the first sync.
        if any((s["window_minutes"], s["reset"]) not in settings["quota_anchors"] for s in snapshots):
            if not post(settings, "api/sync", dict(envelope, usage=[], snapshots=snapshots)).get("ok"):
                raise RuntimeError("服务器未确认额度快照。")
            with db:
                db.executemany("DELETE FROM outbox WHERE kind='snapshots' AND id=?",
                               [(f"live:{s['ts']}:{s['window_minutes']}",) for s in snapshots])
            if shared_scope(settings) != account:
                raise RuntimeError("看板的共享账号已变化，请重新同步。")
        for path in files(home, settings["since"]):
            try:
                with db:
                    scan_file(db, path, settings)
            except (OSError, EOFError, ValueError) as exc:
                LOG.warning("Skipped unreadable session (%s)", type(exc).__name__)
        first = True
        while True:
            rows = db.execute("""SELECT rowid,kind,data FROM outbox WHERE
                    CASE WHEN json_valid(data) THEN json_extract(data,'$.account_tag') END=?
                    AND kind IN ('usage','snapshots')
                    AND (? OR json_type(data,'$.estimate') IS NULL)
                    ORDER BY rowid LIMIT 750""", (account, bool(settings["quota_anchors"]))).fetchall()
            if not first and not rows:
                break
            body = dict(envelope, usage=[], snapshots=[])
            for _, kind, data in rows:
                body[kind].append(json.loads(data))
            if not post(settings, "api/sync", body).get("ok"):
                raise RuntimeError("Server did not acknowledge the sync.")
            with db:
                db.executemany("DELETE FROM outbox WHERE rowid=?", [(r[0],) for r in rows])
            first = False
    LOG.info("Synchronization completed")


@contextmanager
def single_instance():
    lock = open(DATA_DIR / "sync.lock", "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        lock.close()


def main():
    import logging.handlers
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    pair = sub.add_parser("pair")
    pair.add_argument("--server")
    pair.add_argument("--codex-home", default=DEFAULT_HOME)
    pair.add_argument("--history-days", type=int, default=7)
    pair.add_argument("--include-unscoped", action="store_true", help=argparse.SUPPRESS)  # old installer compatibility
    sub.add_parser("sync")
    sub.add_parser("account", help="Show this computer's Codex sign-in and shared-account match.")
    sub.add_parser("bind-account", help="Confirm the shared Codex account from the administrator's terminal.")
    sub.add_parser("open", help="Open the dashboard using this paired device.")
    sub.add_parser("approve", help="Confirm a browser sign-in copied on this computer.")
    if sys.platform == "darwin":
        sub.add_parser("forget-local", help="Remove this Mac's local binding and keychain credentials.")
    sub.add_parser("login-code", help="Show a one-time sign-in code in this terminal.")
    args = parser.parse_args()
    DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    h = logging.handlers.RotatingFileHandler(DATA_DIR / "sync.log", maxBytes=512000, backupCount=1, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=([h, logging.StreamHandler()] if sys.stderr else [h]),
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.action == "account":
            show_account()
            return 0
        if args.action == "open":
            # Reading the atomic device configuration can run alongside a sync.
            open_dashboard()
            return 0
        if args.action == "approve":
            approve_browser()
            return 0
        if args.action == "login-code":
            show_device_login_code()
            return 0
        with single_instance():
            if args.action == "pair":
                setup(args)
            elif args.action == "bind-account":
                if shared_scope(bound_device()[0]) is None:
                    print("等待管理员在本机确认共享账号。")
            elif args.action == "forget-local":
                forget_local()
            else:
                run_sync()
    except Exception as exc:
        LOG.error("%s", exc)
        if args.action in ("open", "approve") and os.name == "nt" and not sys.stderr:
            ctypes.windll.user32.MessageBoxW(None, str(exc), "Codex 额度看板", 0x10)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
