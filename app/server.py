"""Authenticated Codex device telemetry service. See --help for bootstrap."""
import argparse
import hashlib
import hmac
import math
import os
import re
from pathlib import Path
import secrets
import sqlite3
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Flask, abort, g, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException
from attribution import allocate, history_shares

ROOT = Path(__file__).resolve().parent
app = Flask(__name__, static_folder=str(ROOT / 'static'))
app.config.update(MAX_CONTENT_LENGTH=1024 * 1024, SEND_FILE_MAX_AGE_DEFAULT=0)
COOKIE = 'codex_usage_session'
BROWSER_COOKIE_AGE = 400 * 86400
ONBOARDING_TTL = 20 * 60
LOGIN_CODE_TTL = 120
MANUAL_ALPHABET = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
 id INTEGER PRIMARY KEY, name TEXT UNIQUE COLLATE NOCASE NOT NULL, password TEXT NOT NULL,
 admin INTEGER NOT NULL DEFAULT 0, short_limit REAL, weekly_limit REAL);
CREATE TABLE IF NOT EXISTS sessions (
 hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users, expires INTEGER NOT NULL,
 device_id INTEGER REFERENCES devices);
CREATE TABLE IF NOT EXISTS login_codes (
 hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users, device_id INTEGER REFERENCES devices,
 expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS codes (
 hash TEXT PRIMARY KEY, kind TEXT NOT NULL, user_id INTEGER NOT NULL REFERENCES users, expires INTEGER NOT NULL,
 member_name TEXT, issuer_device_id INTEGER REFERENCES devices);
CREATE TABLE IF NOT EXISTS devices (
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users, name TEXT NOT NULL,
 secret TEXT UNIQUE NOT NULL, last_sync INTEGER, revoked INTEGER NOT NULL DEFAULT 0, enrollment_code TEXT,
 account_status TEXT, account_checked_at INTEGER, kind TEXT NOT NULL DEFAULT 'collector', collector_version INTEGER);
CREATE TABLE IF NOT EXISTS browser_requests (
 ticket TEXT PRIMARY KEY, challenge TEXT UNIQUE NOT NULL, browser TEXT NOT NULL, comparison TEXT NOT NULL,
 expires INTEGER NOT NULL, device_id INTEGER REFERENCES devices);
CREATE INDEX IF NOT EXISTS browser_requests_expires ON browser_requests(expires);
CREATE TABLE IF NOT EXISTS account_binding (slot INTEGER PRIMARY KEY CHECK (slot=1), tag TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS account_binding_tag ON account_binding(tag);
CREATE TABLE IF NOT EXISTS scoped_usage (
 id TEXT PRIMARY KEY, device_id INTEGER NOT NULL REFERENCES devices, ts INTEGER NOT NULL,
 input INTEGER NOT NULL, cached INTEGER NOT NULL, output INTEGER NOT NULL, model TEXT,
 account_tag TEXT NOT NULL REFERENCES account_binding(tag), estimate_minutes INTEGER, estimate_reset INTEGER);
CREATE INDEX IF NOT EXISTS scoped_usage_time ON scoped_usage(ts,device_id);
CREATE TABLE IF NOT EXISTS scoped_snapshots (
 ts INTEGER NOT NULL, minutes INTEGER NOT NULL, used REAL NOT NULL, reset INTEGER NOT NULL,
 source TEXT NOT NULL DEFAULT 'log', account_tag TEXT NOT NULL REFERENCES account_binding(tag),
 PRIMARY KEY(minutes,ts,reset,used));
CREATE INDEX IF NOT EXISTS scoped_live_anchor ON scoped_snapshots(account_tag,reset DESC,minutes) WHERE source='live';
CREATE TABLE IF NOT EXISTS attempts (key TEXT PRIMARY KEY, failures INTEGER NOT NULL, first INTEGER NOT NULL);
"""

def db():
    if 'db' not in g:
        path = Path(os.environ.get('TOKEN_DB', ROOT / 'stats.sqlite'))
        g.db = sqlite3.connect(path, timeout=15)
        g.db.row_factory = sqlite3.Row
        g.db.execute('PRAGMA foreign_keys=ON')
    return g.db

@app.teardown_appcontext
def close(_):
    if 'db' in g:
        g.db.close()

def initialize():
    db().execute('PRAGMA journal_mode=WAL')
    with db():
        # Old usage and snapshots lack per-row account identity, including source='live'.
        # Leave their tables intact. Replays must carry account evidence or a checked estimate.
        db().executescript('BEGIN IMMEDIATE;\n' + SCHEMA)
        session_columns = {row['name'] for row in db().execute('PRAGMA table_info(sessions)')}
        if 'device_id' not in session_columns:
            db().execute('ALTER TABLE sessions ADD COLUMN device_id INTEGER REFERENCES devices')
            # Convert the old password-authenticated sessions to short onboarding sessions.
            db().execute('UPDATE sessions SET expires=min(expires,?)', (now()+ONBOARDING_TTL,))
            db().execute("UPDATE users SET password=''")
        code_columns = {row['name'] for row in db().execute('PRAGMA table_info(codes)')}
        if 'member_name' not in code_columns:
            db().execute('ALTER TABLE codes ADD COLUMN member_name TEXT')
        if 'issuer_device_id' not in code_columns:
            db().execute('ALTER TABLE codes ADD COLUMN issuer_device_id INTEGER REFERENCES devices')
        device_columns = {row['name'] for row in db().execute('PRAGMA table_info(devices)')}
        if 'enrollment_code' not in device_columns:
            db().execute('ALTER TABLE devices ADD COLUMN enrollment_code TEXT')
        if 'account_status' not in device_columns:
            db().execute('ALTER TABLE devices ADD COLUMN account_status TEXT')
        if 'account_checked_at' not in device_columns:
            db().execute('ALTER TABLE devices ADD COLUMN account_checked_at INTEGER')
        if 'kind' not in device_columns:
            db().execute("ALTER TABLE devices ADD COLUMN kind TEXT NOT NULL DEFAULT 'collector'")
        if 'collector_version' not in device_columns:
            db().execute('ALTER TABLE devices ADD COLUMN collector_version INTEGER')
        usage_columns = {row['name'] for row in db().execute('PRAGMA table_info(scoped_usage)')}
        if 'estimate_minutes' not in usage_columns:
            db().execute('ALTER TABLE scoped_usage ADD COLUMN estimate_minutes INTEGER')
        if 'estimate_reset' not in usage_columns:
            db().execute('ALTER TABLE scoped_usage ADD COLUMN estimate_reset INTEGER')
        # A delayed device can deliver an older estimate after an early reset.
        # Keep its original row for audit but exclude it from all aggregates.
        # A small correction to a verified reset is not a new quota period.
        db().execute("""CREATE VIEW IF NOT EXISTS attributable_usage AS
            SELECT u.* FROM scoped_usage u WHERE u.estimate_minutes IS NULL OR NOT EXISTS (
                SELECT 1 FROM scoped_snapshots s WHERE s.account_tag=u.account_tag AND s.source='live'
                    AND s.minutes=u.estimate_minutes AND s.reset>u.estimate_reset+120
                    AND s.reset<=u.ts+u.estimate_minutes*60)""")

def now():
    return int(time.time())

def fail(status, message, error_code=None):
    if error_code:
        response = jsonify(error=message,error_code=error_code)
        response.status_code = status
        abort(response)
    abort(status, description=message)

def body():
    if not request.is_json:
        fail(415, '需要 JSON 请求')
    data = request.get_json()
    if not isinstance(data, dict):
        fail(400, '请求格式错误')
    return data

def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()

def string(data, key, maximum, minimum=1):
    value = data.get(key)
    if (not isinstance(value, str) or not minimum <= len(value) <= maximum
            or any(unicodedata.category(c) in ('Cc','Cs') for c in value)):
        fail(400, '字段无效：' + key)
    return value

def label(data, key='name'):
    val = string(data, key, 64).strip()
    if not val:
        fail(400, '请填写名称')
    return val

def integer(data, key, low, high):
    value = data.get(key)
    if type(value) is not int or not low <= value <= high:
        fail(400, '数值无效：' + key)
    return value

def percentage(data, key):
    value = data.get(key)
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 100:
        fail(400, '百分比必须在 0 到 100 之间')
    return value

def public_user(row):
    if row:
        return {'id': row['id'], 'name': row['name'], 'admin': bool(row['admin'])}
    return None

def viewer():
    secret = request.cookies.get(COOKIE, '')
    if len(secret) != 43:
        return None
    row = db().execute('''SELECT u.*,s.device_id FROM sessions s JOIN users u ON u.id=s.user_id
                       LEFT JOIN devices d ON d.id=s.device_id AND d.user_id=u.id
                       WHERE s.hash=? AND ((s.device_id IS NULL AND s.expires>?)
                           OR (d.id IS NOT NULL AND d.revoked=0))''',(digest(secret),now())).fetchone()
    if row is not None and row['device_id'] is not None:
        g.remembered_session = secret
    return row

def private(admin=False):
    def deco(fn):
        @wraps(fn)
        def checked(*args, **kwargs):
            # Check authorization and act on the same snapshot. A concurrent
            # revocation cannot race a new pairing code or a device edit.
            with db():
                db().execute('BEGIN IMMEDIATE' if request.method == 'POST' else 'BEGIN')
                g.user = viewer()
                if g.user is None:
                    fail(401, '请先登录')
                if admin and not g.user['admin']:
                    fail(403, '需要管理员权限')
                return fn(*args, **kwargs)
        return checked
    return deco

def cookie_opts():
    return dict(secure=os.environ.get('TOKEN_COOKIE_SECURE', '1') == '1', httponly=True,
                samesite='Strict', path=os.environ.get('TOKEN_COOKIE_PATH', '/codex-usage/'))

def retire_session():
    """Each independent browser owns a single session. Collector sessions can be shared."""
    previous = request.cookies.get(COOKIE,'')
    if not previous:
        return
    hashed = digest(previous)
    browser = db().execute("""SELECT d.id FROM sessions s JOIN devices d ON d.id=s.device_id
                              WHERE s.hash=? AND d.kind='browser'""",(hashed,)).fetchone()
    if browser:
        db().execute('UPDATE devices SET revoked=1 WHERE id=?',(browser['id'],))
        db().execute('DELETE FROM codes WHERE issuer_device_id=?',(browser['id'],))
    db().execute('DELETE FROM sessions WHERE hash=?',(hashed,))

def issue_session(uid, device_id=None, **result):
    """Called inside the transaction consuming an invite or single-use login code."""
    secret = secrets.token_urlsafe(32)
    expires = 0 if device_id is not None else now()+ONBOARDING_TTL
    db().execute('DELETE FROM sessions WHERE device_id IS NULL AND expires<=?', (now(),))
    retire_session()
    db().execute('INSERT INTO sessions(hash,user_id,device_id,expires) VALUES (?,?,?,?)',
                 (digest(secret),uid,device_id,expires))
    user = db().execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
    if device_id is not None:
        result['device_id'] = device_id
    response = jsonify(user=public_user(user),**result)
    response.set_cookie(COOKIE, secret, max_age=BROWSER_COOKIE_AGE if device_id is not None else ONBOARDING_TTL,
                        **cookie_opts())
    return response

@app.after_request
def headers(response):
    # Browsers cap persistent cookies at 400 days. Each visit renews that period.
    # The collector can always issue a fresh link while its device remains active.
    if request.path == '/api/me' and getattr(g,'remembered_session',None):
        response.set_cookie(COOKIE,g.remembered_session,max_age=BROWSER_COOKIE_AGE,**cookie_opts())
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'same-origin'
    response.headers['X-Frame-Options'] = 'DENY'
    if request.path.startswith('/api/') or request.path == '/':
        response.headers['Cache-Control'] = 'no-store'
    return response

@app.errorhandler(HTTPException)
def http_error(exc):
    return jsonify(error=exc.description), exc.code

@app.get('/')
def index():
    return send_from_directory(ROOT / 'static', 'index.html')

@app.get('/downloads/<path:filename>')
def download(filename):
    # Avoid re-opening an extracted v1 directory on Windows during upgrades.
    names = {'codex-usage-client.zip':'codex-usage-windows-v6.zip',
             'codex-usage-macos.zip':'codex-usage-macos-v6.zip'}
    return send_from_directory(ROOT / 'downloads', filename, as_attachment=True,download_name=names.get(filename))

@app.get('/api/me')
def me():
    return jsonify(user=public_user(viewer()))

def throttle(bucket):
    # Nginx passes its actual peer as X-Real-IP; the WSGI service is loopback-only.
    ip = request.headers.get('X-Real-IP', request.remote_addr or '') if request.remote_addr in ('127.0.0.1','::1') else request.remote_addr
    key = digest(bucket + '|' + str(ip))
    current = now()
    with db():
        db().execute('DELETE FROM attempts WHERE first<=?', (current-600,))
        db().execute("""INSERT INTO attempts VALUES (?,1,?)
                     ON CONFLICT(key) DO UPDATE SET failures=failures+1""",(key,current))
    count = db().execute('SELECT failures FROM attempts WHERE key=?',(key,)).fetchone()[0]
    if count > 30:
        fail(429, '尝试过多，请稍后重试')

def mint_login_code(uid, device_id=None, manual=False):
    if manual:
        groups = [''.join(secrets.choice(MANUAL_ALPHABET) for _ in range(4)) for _ in range(3)]
        code = '-'.join(groups)
    else:
        code = secrets.token_urlsafe(32)
    ends = now()+LOGIN_CODE_TTL
    db().execute('DELETE FROM login_codes WHERE expires<=?',(now(),))
    db().execute('INSERT INTO login_codes(hash,user_id,device_id,expires) VALUES (?,?,?,?)',
                 (digest(code),uid,device_id,ends))
    return code, ends

def bearer_device():
    auth = request.headers.get('Authorization','')
    if not auth.startswith('Bearer ') or len(auth)>128:
        fail(401,'设备密钥无效')
    device = db().execute('''SELECT d.id,d.user_id,u.admin FROM devices d JOIN users u ON u.id=d.user_id
                          WHERE d.secret=? AND d.revoked=0 AND d.kind='collector' ''',
                          (digest(auth[7:]),)).fetchone()
    if not device:
        fail(401,'设备未绑定或已撤销')
    return device

@app.post('/api/device-login-code')
def device_login_code():
    manual = body().get('manual',False)
    if not isinstance(manual,bool):
        fail(400,'登录码类型无效')
    with db():
        db().execute('BEGIN IMMEDIATE')
        device = bearer_device()
        code, ends = mint_login_code(device['user_id'],device['id'],manual=manual)
    return jsonify(code=code,expires=ends)

@app.post('/api/device-login')
def device_login():
    code = string(body(),'code',128)
    short = re.fullmatch(fr'([{MANUAL_ALPHABET}]{{4}})[ -]?([{MANUAL_ALPHABET}]{{4}})[ -]?([{MANUAL_ALPHABET}]{{4}})',
                         code.strip(),re.IGNORECASE | re.ASCII)
    if short:
        code = '-'.join(short.groups()).upper()
    throttle('device-login')
    with db():
        db().execute('BEGIN IMMEDIATE')
        row = db().execute('''SELECT c.user_id,c.device_id FROM login_codes c
                           LEFT JOIN devices d ON d.id=c.device_id AND d.user_id=c.user_id
                           WHERE c.hash=? AND c.expires>? AND (c.device_id IS NULL OR d.revoked=0)''',
                           (digest(code),now())).fetchone()
        if row is None:
            fail(400,'登录码已失效或有误，请从已绑定的设备重新获取')
        db().execute('DELETE FROM login_codes WHERE hash=?',(digest(code),))
        return issue_session(row['user_id'],row['device_id'])

def request_cookie(ticket):
    # Separate cookies keep independent login attempts in different tabs usable.
    return 'codex_usage_request_' + digest(ticket)[:16]

@app.post('/api/browser-start')
def browser_start():
    body()
    throttle('browser-start')
    ticket = secrets.token_urlsafe(32)
    challenge = secrets.token_urlsafe(32)
    browser = secrets.token_urlsafe(32)
    compare = f'{secrets.randbelow(1000000):06d}'
    expires = now()+LOGIN_CODE_TTL
    with db():
        db().execute('DELETE FROM browser_requests WHERE expires<=?', (now(),))
        db().execute('''INSERT INTO browser_requests(ticket,challenge,browser,comparison,expires)
                        VALUES (?,?,?,?,?)''',
                     (digest(ticket),digest(challenge),digest(browser),compare,expires))
    response = jsonify(ticket=ticket,challenge=challenge,compare=compare,expires=expires)
    response.set_cookie(request_cookie(ticket),browser,max_age=LOGIN_CODE_TTL,**cookie_opts())
    return response

@app.post('/api/browser-approve')
def browser_approve():
    data = body()
    challenge = digest(string(data,'challenge',43,43))
    compare = string(data,'compare',6,6)
    throttle('browser-approve')
    with db():
        db().execute('BEGIN IMMEDIATE')
        device = bearer_device()
        approved = db().execute('''UPDATE browser_requests SET device_id=?
            WHERE challenge=? AND comparison=? AND expires>? AND (device_id IS NULL OR device_id=?)''',
            (device['id'],challenge,compare,now(),device['id'])).rowcount
        if not approved:
            fail(400,'登录请求已失效或与网页不符，请重新发起')
    return jsonify(ok=True)

@app.post('/api/browser-finish')
def browser_finish():
    ticket = string(body(),'ticket',43,43)
    cookie = request_cookie(ticket)
    key = (digest(ticket), digest(request.cookies.get(cookie,'')), now())
    row = db().execute('''SELECT r.device_id,u.id,u.name FROM browser_requests r
                       LEFT JOIN devices d ON d.id=r.device_id AND d.revoked=0
                       LEFT JOIN users u ON u.id=d.user_id WHERE r.ticket=? AND r.browser=? AND r.expires>?''',
                       key).fetchone()
    if row is None or (row['device_id'] is not None and row['id'] is None):
        throttle('invalid-browser-finish')
        fail(400,'登录请求已失效，请在此浏览器重新发起')
    if row['device_id'] is None:
        return jsonify(pending=True)
    with db():
        # A second poll or a device revocation can win between the initial read and this write.
        changed = db().execute('''DELETE FROM browser_requests WHERE ticket=? AND browser=? AND expires>?
                               AND device_id IN (SELECT id FROM devices WHERE id=? AND revoked=0)''',
                               (key[0],key[1],now(),row['device_id'])).rowcount
        if not changed:
            fail(400,'登录请求已失效，请在此浏览器重新发起')
        response = issue_session(row['id'],row['device_id'],ok=True,name=row['name'])
        response.delete_cookie(cookie,**cookie_opts())
        return response

@app.post('/api/logout')
def logout():
    body()
    with db():
        db().execute('BEGIN IMMEDIATE')
        retire_session()
    response = jsonify(ok=True)
    response.delete_cookie(COOKIE, **cookie_opts())
    return response

def store_code(kind, uid, ttl, *, short_pair=False, issuer_device_id=None):
    ends = now()+ttl
    db().execute('DELETE FROM codes WHERE expires<=?', (now(),))
    # Short numeric codes are for interactive pairing only. Deployment and recovery
    # keep the original high-entropy code and are usable by older installers.
    while True:
        code = f'{secrets.randbelow(10**10):010d}' if short_pair else secrets.token_urlsafe(18)
        added = db().execute('''INSERT INTO codes(hash,kind,user_id,expires,issuer_device_id)
                                VALUES (?,?,?,?,?) ON CONFLICT(hash) DO NOTHING''',
                             (digest(code),kind,uid,ends,issuer_device_id))
        if added.rowcount:
            return code, ends

def new_code(kind, ttl):
    body()
    code, ends = store_code(kind,g.user['id'],ttl,short_pair=kind=='pair',
                            issuer_device_id=g.user['device_id'] if kind=='pair' else None)
    return jsonify(code=code,expires=ends)

@app.post('/api/invites')
@private(admin=True)
def invite():
    return new_code('invite',86400)

@app.post('/api/pair-codes')
@private()
def pair_code():
    return new_code('pair',1200)

def enrollment_hash(data):
    code = string(data,'code',128).strip()
    # Accept grouped digits. Legacy URL-safe codes can contain significant hyphens.
    if re.fullmatch(r'[0-9](?:[ -]?[0-9]){9}',code):
        code = code.replace(' ','').replace('-','')
    return digest(code)

def spend_code(hashed, kinds):
    """Read and consume a code inside the caller's write transaction."""
    row = db().execute('SELECT user_id,kind FROM codes WHERE hash=? AND expires>?',
                       (hashed,now())).fetchone()
    if not row or row['kind'] not in kinds:
        fail(400, '代码无效、已使用或已过期')
    db().execute('DELETE FROM codes WHERE hash=?',(hashed,))
    return row

def create_new_member(data):
    """The caller has consumed a valid invite in the same transaction. Errors roll it back."""
    name = data.get('name')
    if isinstance(name,str):
        name = name.strip()
    if name is None or name == '':
        fail(422,'请填写你的昵称','name_required')
    if not isinstance(name,str) or len(name)>64 or any(unicodedata.category(c) in ('Cc','Cs') for c in name):
        fail(422,'昵称可填写 1 至 64 个字符，请勿使用控制字符','name_invalid')
    created = db().execute("INSERT INTO users(name,password) VALUES (?,'') ON CONFLICT(name) DO NOTHING",(name,))
    if not created.rowcount:
        fail(409,'这个昵称已经有人使用，请换一个','name_taken')
    return created.lastrowid, name

def enroll_member(data, code, kinds):
    record = spend_code(code,kinds)
    if record['kind']=='invite':
        return create_new_member(data)
    uid = record['user_id']
    name = db().execute('SELECT name FROM users WHERE id=?',(uid,)).fetchone()['name']
    return uid, name

@app.post('/api/join-browser')
def join_browser():
    data = body()
    throttle('join-browser')
    kind = data.get('kind')
    if kind not in ('invite','pair'):
        fail(400,'请选择邀请码或配对码')
    code = enrollment_hash(data)
    device_name = label(data,'device_name')
    with db():
        db().execute('BEGIN IMMEDIATE')
        uid, _ = enroll_member(data,code,(kind,))
        # Browser-only devices have no collector credential. Their only credential
        # is the HttpOnly cookie issued in the same transaction as code redemption.
        did = db().execute("""INSERT INTO devices(user_id,name,secret,kind)
                              VALUES (?,?,?,'browser')""",
                           (uid,device_name,'browser:'+secrets.token_hex(32))).lastrowid
        return issue_session(uid,did)

@app.post('/api/register')
def register():
    data = body()
    throttle('register')
    code = digest(string(data,'code',128).strip())
    with db():
        db().execute('BEGIN IMMEDIATE')
        spend_code(code,('invite',))
        uid, _ = create_new_member(data)
        return issue_session(uid)

@app.post('/api/pair')
def pair():
    data = body()
    throttle('pair')
    name = label(data)
    token = secrets.token_urlsafe(36)
    with db():
        db().execute('BEGIN IMMEDIATE')
        uid = spend_code(enrollment_hash(data),('pair',))['user_id']
        did = db().execute('INSERT INTO devices(user_id,name,secret) VALUES (?,?,?)',
                           (uid,name,digest(token))).lastrowid
    return jsonify(token=token,device_id=did)

@app.post('/api/enroll-device')
def enroll_device():
    data = body()
    throttle('enroll-device')
    code = enrollment_hash(data)
    device_name = label(data,'device_name')
    token = data.get('enrollment_secret')
    if 'enrollment_secret' in data and (not isinstance(token,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{43}',token)):
        fail(400,'设备绑定密钥无效')
    if token is None:
        token = secrets.token_urlsafe(32)
    hashed = digest(token)
    with db():
        db().execute('BEGIN IMMEDIATE')
        previous = db().execute('''SELECT d.id,u.name FROM devices d JOIN users u ON u.id=d.user_id
                                  WHERE d.secret=? AND d.enrollment_code=? AND d.revoked=0''',
                                (hashed,code)).fetchone()
        if previous is not None:
            return jsonify(token=token,device_id=previous['id'],username=previous['name'])
        uid, name = enroll_member(data,code,('invite','pair'))
        try:
            did = db().execute('INSERT INTO devices(user_id,name,secret,enrollment_code) VALUES (?,?,?,?)',
                               (uid,device_name,hashed,code)).lastrowid
        except sqlite3.IntegrityError:
            fail(409,'设备密钥已使用，请重新开始绑定')
    return jsonify(token=token,device_id=did,username=name)

@app.post('/api/rename-device')
@private()
def rename_device():
    data = body()
    did = integer(data,'device_id',1,2**31-1)
    name = label(data)
    changed = db().execute('''UPDATE devices SET name=?
                              WHERE id=? AND revoked=0 AND (user_id=? OR ?=1)''',
                           (name,did,g.user['id'],g.user['admin'])).rowcount
    if not changed:
        fail(404,'设备不存在、已撤销或不属于当前用户')
    return jsonify(ok=True,device_id=did,name=name)

@app.post('/api/revoke')
@private()
def revoke():
    did = integer(body(),'device_id',1,2**31-1)
    cur = db().execute('UPDATE devices SET revoked=1 WHERE id=? AND (user_id=? OR ?=1)',
                       (did,g.user['id'],g.user['admin']))
    if not cur.rowcount:
        fail(404, '设备不存在或不属于当前用户')
    db().execute('DELETE FROM sessions WHERE device_id=?',(did,))
    db().execute('DELETE FROM login_codes WHERE device_id=?',(did,))
    db().execute('DELETE FROM codes WHERE issuer_device_id=?',(did,))
    return jsonify(ok=True)

@app.post('/api/limits')
@private(admin=True)
def limits():
    fail(409,'约定上限由已加入的成员平分，成员人数变化时会自动调整','limits_read_only')

def account_digest(value):
    if not isinstance(value,str) or not re.fullmatch(r'[0-9a-fA-F]{64}',value):
        fail(400,'账号标识格式无效')
    return value.lower()

def pinned_account():
    row = db().execute('SELECT tag FROM account_binding WHERE slot=1').fetchone()
    return row['tag'] if row is not None else None

@app.route('/api/account-scope',methods=['GET','POST'])
def account_scope():
    with db():
        # Serialize first-time pinning with other pin attempts and device revocation.
        db().execute('BEGIN IMMEDIATE' if request.method=='POST' else 'BEGIN')
        device = bearer_device()
        pin = pinned_account()
        if request.method=='POST':
            if not device['admin']:
                fail(403,'仅管理员的已绑定设备可以确认共享账号')
            tag = account_digest(body().get('account_tag'))
            if pin is None:
                db().execute('INSERT INTO account_binding(slot,tag) VALUES (1,?)',(tag,))
                pin = tag
            elif not hmac.compare_digest(pin,tag):
                fail(409,'看板已经绑定到另一个共享账号','scope_conflict')
        result = dict(account_tag=pin,can_initialize=pin is None and bool(device['admin']))
        if pin:
            anchors = db().execute("""SELECT DISTINCT minutes,reset FROM scoped_snapshots
                        WHERE account_tag=? AND source='live' ORDER BY reset DESC,minutes LIMIT 512""",(pin,))
            pairs = [list(row) for row in anchors]
            if pairs:
                result['quota_anchors'] = pairs
        return jsonify(result)

@app.post('/api/sync')
def sync():
    dev = bearer_device()
    data = body()
    account_tag = account_digest(data['account_tag']) if 'account_tag' in data else None
    version = integer(data,'collector_version',1,2**63-1) if 'collector_version' in data else None
    status = data.get('account_status')
    if 'account_status' in data and status not in ('shared','other','signed_out','unavailable'):
        fail(400,'账号状态无效')
    if status == 'shared' and not account_tag:
        fail(409,'共用账号尚未核实','scope_missing')
    current = now()
    usage = []
    snapshots = []
    required_anchors = set()
    for key in ('usage','snapshots'):
        rows = data.get(key,[])
        if not isinstance(rows,list) or len(rows)>1500 or any(not isinstance(row,dict) for row in rows):
            fail(400,'上报批次无效')
        if rows and (type(data.get('scope_version')) is not int or data['scope_version']!=2 or not account_tag):
            # v1 lacks per-row scope. Report its version to the owner, without
            # accepting any usage or advancing the successful sync timestamp.
            if (not version and 'scope_version' not in data and
                    request.headers.get('User-Agent')=='CodexUsageSync/1'):
                with db():
                    db().execute("""UPDATE devices SET collector_version=1 WHERE id=? AND revoked=0
                                    AND collector_version IS NULL""",(dev['id'],))
            fail(409,'请下载新版采集器并运行安装同步，原绑定会保留','client_outdated')
        for row in rows:
            if 'account_tag' not in row or not hmac.compare_digest(account_tag,account_digest(row['account_tag'])):
                fail(409,'本批记录包含来源不明或其他账号的数据','row_conflict')
            ts = integer(row,'ts',1577836800,current+120)
            if key=='usage':
                rid = string(row,'id',200)
                inp = integer(row,'input',0,10**12)
                cached = integer(row,'cached',0,inp)
                out = integer(row,'output',0,10**12)
                model = row.get('model')
                if model is not None:
                    if not isinstance(model,str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_./:+-]{0,127}',model):
                        fail(400,'模型标识无效')
                    model = model.lower()
                minutes = reset = None
                if 'estimate' in row:
                    hint = row['estimate']
                    if (not isinstance(hint,list) or len(hint)!=2 or any(type(x) is not int for x in hint)
                            or hint[0] not in (300,10080) or not hint[1]-hint[0]*60 <= ts < hint[1]):
                        fail(400,'估算记录的额度周期无效')
                    minutes,reset = hint
                    required_anchors.add((minutes,reset))
                usage.append((rid,dev['id'],ts,inp,cached,out,model,account_tag,minutes,reset))
            else:
                minutes = integer(row,'window_minutes',1,43200)
                if minutes not in (300,10080):
                    continue
                used = percentage(row,'used')
                reset = integer(row,'reset',1577836800,ts+minutes*60+86400)
                if reset < ts:
                    continue
                source = row.get('source','log')
                if source not in ('log','live'):
                    fail(400,'Invalid snapshot source')
                snapshots.append((ts,minutes,used,reset,source,account_tag))
    with db():
        # Acquire the write lock before accepting an upload following device revocation.
        changed = db().execute('''UPDATE devices SET last_sync=?,collector_version=coalesce(?,collector_version)
                                  WHERE id=? AND revoked=0''',(current,version,dev['id'])).rowcount
        if not changed:
            fail(401,'设备已解除绑定')
        if account_tag is not None:
            bound = pinned_account()
            if bound is None:
                fail(409,'请先用管理员设备确认共享账号','scope_missing')
            if not hmac.compare_digest(account_tag,bound):
                fail(409,'采集账号与看板的共享账号不一致','scope_conflict')
        # Only previously committed live readings may authorize estimated replays.
        for minutes,reset in required_anchors:
            if db().execute("""SELECT 1 FROM scoped_snapshots WHERE account_tag=? AND source='live'
                            AND minutes=? AND reset=? LIMIT 1""",(account_tag,minutes,reset)).fetchone() is None:
                fail(409,'缺少与估算记录匹配的共用账号额度快照','anchor_missing')
        if status is not None:
            db().execute('UPDATE devices SET account_status=?,account_checked_at=? WHERE id=?',
                         (status,current,dev['id']))
        # A stronger replay may upgrade an estimate, never the opposite. At equal
        # evidence quality, only fill an absent model without modifying token counts.
        db().executemany('''INSERT INTO scoped_usage AS u(id,device_id,ts,input,cached,output,model,account_tag,
                                                          estimate_minutes,estimate_reset)
            VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                model=coalesce(excluded.model,u.model),
                estimate_minutes=excluded.estimate_minutes,estimate_reset=excluded.estimate_reset
            WHERE u.device_id=excluded.device_id AND u.account_tag=excluded.account_tag
              AND u.ts=excluded.ts AND u.input=excluded.input AND u.cached=excluded.cached
              AND u.output=excluded.output AND (
                (u.estimate_minutes IS NOT NULL AND excluded.estimate_minutes IS NULL)
                OR (u.estimate_minutes IS excluded.estimate_minutes AND u.estimate_reset IS excluded.estimate_reset
                    AND u.model IS NULL AND excluded.model IS NOT NULL))''',usage)
        db().executemany('''INSERT INTO scoped_snapshots AS s(ts,minutes,used,reset,source,account_tag) VALUES (?,?,?,?,?,?)
                         ON CONFLICT(minutes,ts,reset,used) DO UPDATE SET source='live'
                         WHERE excluded.source='live' AND s.source='log' ''',snapshots)
    return jsonify(ok=True)

def periods_for_devices(current):
    here = datetime.fromtimestamp(current, timezone(timedelta(hours=8)))
    day = here.replace(hour=0,minute=0,second=0,microsecond=0)
    boundaries = (int(day.timestamp()), int((day-timedelta(days=day.weekday())).timestamp()),
                  int(day.replace(day=1).timestamp()))
    rows = db().execute("""
        SELECT device_id,
            SUM(CASE WHEN ts>=? THEN input+output ELSE 0 END) today,
            SUM(CASE WHEN ts>=? THEN input+output ELSE 0 END) week,
            SUM(CASE WHEN ts>=? THEN input+output ELSE 0 END) month,
            SUM(input+output) total,
            SUM(CASE WHEN estimate_minutes IS NOT NULL THEN input+output ELSE 0 END) estimated
            FROM attributable_usage GROUP BY device_id""",boundaries)
    return {r['device_id']:r for r in rows}

def distribution(minutes, current):
    # Devices can continue observing the previous window for a few seconds after
    # another device has observed rollover. Select the furthest reset anchor
    # first, then take the latest observation from that window (allow jitter).
    tolerance = 120
    latest_ts = db().execute('SELECT max(ts) FROM scoped_snapshots WHERE minutes=? AND ts<=?',
                             (minutes,current)).fetchone()[0]
    if latest_ts is None:
        return None, {}
    # Sync validates reset <= ts + duration + 1 day and reset >= ts. Thus an
    # earlier sample cannot contain a later anchor beyond this indexed range.
    earliest = latest_ts - minutes * 60 - 86400
    anchor = db().execute("""SELECT max(reset) FROM scoped_snapshots WHERE minutes=? AND ts BETWEEN ? AND ?""",
                          (minutes,earliest,latest_ts)).fetchone()[0]
    latest = db().execute("""SELECT * FROM scoped_snapshots WHERE minutes=? AND ts BETWEEN ? AND ?
                         AND reset BETWEEN ? AND ? ORDER BY ts DESC,(source='live') DESC,reset DESC,used DESC LIMIT 1""",
                         (minutes,earliest,latest_ts,anchor-tolerance,anchor)).fetchone()
    end = latest['reset']
    nominal = end - minutes * 60
    first = db().execute("""SELECT * FROM scoped_snapshots WHERE minutes=? AND ts BETWEEN ? AND ?
                         AND reset BETWEEN ? AND ? ORDER BY ts,(source='live') DESC,reset DESC,used DESC LIMIT 1""",
                         (minutes,nominal-tolerance,latest['ts'],anchor-tolerance,anchor)).fetchone() or latest
    # The last previous-window observation prior to the first new one contains
    # the actual boundary. Percent corrections within the same anchor are valid.
    prior = db().execute("""SELECT reset FROM scoped_snapshots WHERE minutes=? AND ts<?
                         AND reset BETWEEN ? AND ? ORDER BY ts DESC,reset DESC LIMIT 1""",
                         (minutes,first['ts'],nominal-tolerance,nominal+tolerance)).fetchone()
    normal_rollover = prior is not None and prior['reset'] <= first['ts']+tolerance
    start = min(prior['reset'],first['ts']) if normal_rollover else min(nominal,first['ts'])
    # An initial nonzero reading cannot be attributed retroactively. Keep it unassigned.
    baseline = 0 if normal_rollover else min(first['used'],latest['used'])
    # For initial 0% or observed rollover, all usage from start may contribute.
    covered = start if baseline == 0 else first['ts']+1
    observed = latest['ts']
    expired = end <= current
    # For an expired sample show the last measured window; do not manufacture a new one.
    distributable = max(0,latest['used']-baseline)
    stats,total_covered,attribution = allocate(db(),minutes,covered,observed,start,min(end,current+1),distributable)
    window = dict(minutes=minutes,used=latest['used'],remaining=100-latest['used'],reset=end,
                  start=start,observed=observed,stale=expired or current-observed>1800,
                  expired=expired,unattributed=baseline if total_covered else latest['used'],
                  first_observed=first['ts'],source=latest['source'],attribution=attribution)
    return window, stats

def recent_changes(minutes, weights=None, interval=0, bounds=None):
    if minutes is None:
        return []
    # Avoid building a window-function result for a multi-year history on every render.
    query = "SELECT ts,reset,used,source FROM scoped_snapshots WHERE minutes=?"
    order = " ORDER BY ts DESC,(source='live') DESC,reset DESC,used DESC"
    if bounds:
        recent = db().execute(query+" AND ts>=? AND ts<?"+order,(minutes,*bounds))
    else:
        recent = db().execute(query+order+" LIMIT 6000",(minutes,))
    prev = None
    group = []
    # Two devices can report different values for one timestamp; the live
    # reading wins within that timestamp in the audit view as on the card.
    best = {}
    for row in recent:
        best.setdefault(row['ts'],row)
    for row in reversed(list(best.values())):
        if prev is not None and row['reset'] < prev['reset']-120:
            continue
        if interval:
            slot = row['ts']//interval*interval
            point = dict(ts=row['ts'],slot=slot,window_minutes=minutes,used=row['used'],
                         reset=row['reset'],source=row['source'],share_end=slot+interval)
            if group and group[-1]['slot']==slot:
                prior=group.pop()
                point['varied']=prior.get('varied',False) or prior['used']!=row['used']
            group.append(point)
        elif prev is None or abs(row['reset']-prev['reset'])>120 or row['used']!=prev['used']:
            group.append(dict(ts=row['ts'],window_minutes=minutes,used=row['used'],reset=row['reset'],source=row['source']))
        prev=row
    if interval and group:
        group[-1]['share_end']=group[-1]['ts']+1
    return history_shares(db(),group,weights or {})

def selected_cycle(results):
    """Prefer the weekly budget among fresh windows; never mask newer usable data."""
    candidates = [(key,window) for key,(window,_) in results.items() if window]
    if not candidates:
        return None
    fresh = [item for item in candidates if not item[1]['stale']]
    if fresh:
        return next((key for key,_ in fresh if key == 'weekly'),fresh[0][0])
    current = [item for item in candidates if not item[1]['expired']]
    return max(current or candidates,key=lambda item:(item[1]['observed'],item[0]=='weekly'))[0]

@app.get('/api/dashboard')
@private()
def dashboard():
    current = now()
    periods = periods_for_devices(current)
    results = {k:distribution(m,current) for k,m in [('short',300),('weekly',10080)]}
    selected = selected_cycle(results)
    latest_window = results[selected][0] if selected else None
    pending_reset = bool(latest_window and latest_window['expired'])
    if pending_reset:
        selected = None
    users = {}
    member_models = {}
    for u in db().execute('SELECT id,name FROM users ORDER BY name COLLATE NOCASE'):
        item = {'id':u['id'],'name':u['name'],
                'devices':[],'periods':dict.fromkeys(('today','week','month','all'),0)}
        for k in results:
            available = results[k][0] is not None
            item[k] = {'tokens':0 if available else None, 'pct':0.0 if available else None, 'over':False}
        users[u['id']] = item
        member_models[u['id']] = {}
    for dev in db().execute("""SELECT id,user_id,name,last_sync,revoked,account_status,account_checked_at,kind,collector_version
                               FROM devices WHERE kind='collector' OR (revoked=0 AND (user_id=? OR ?=1))
                               ORDER BY id""",(g.user['id'],g.user['admin'])):
        member = users[dev['user_id']]
        item = dict(dev)
        if not g.user['admin'] and dev['user_id'] != g.user['id']:
            del item['account_status'], item['account_checked_at'], item['collector_version']
        item['revoked']=bool(item['revoked'])
        totals = periods.get(dev['id'])
        item['periods'] = (dict(today=totals['today'],week=totals['week'],month=totals['month'],all=totals['total'])
                           if totals else dict.fromkeys(member['periods'],0))
        if totals and totals['estimated']:
            item['estimated_tokens_all'] = totals['estimated']
        for k,num in item['periods'].items():
            member['periods'][k] += num
        for k,(window,stats) in results.items():
            device_usage = stats.get(dev['id'],{})
            value = device_usage.get('tokens',0) if window else None
            item[k+'_tokens']=value
            if window:
                member[k]['tokens']+=value
                member[k]['pct']+=device_usage.get('pct',0)
        selected_stats = results[selected][1].get(dev['id'],{}) if selected else {}
        item['cycle'] = {'tokens':item[selected+'_tokens'] if selected else None,
                         'pct':selected_stats.get('pct',0) if selected else None}
        if selected_stats.get('estimated_tokens'):
            item['cycle']['estimated_tokens'] = selected_stats['estimated_tokens']
        for row in selected_stats.get('models',()):
            group = member_models[dev['user_id']].setdefault(row['model'],
                       {'model':row['model'],'tokens':0,'pct':0.0})
            group['tokens'] += row['tokens']
            group['pct'] += row['pct']
        member['devices'].append(item)
    equal_share = 100 / len(users) if users else None
    for item in users.values():
        item.update(limit=equal_share,short_limit=equal_share,weekly_limit=equal_share)
        for k in results:
            value = item[k]['pct']
            item[k]['over'] = value is not None and value >= equal_share
        item['cycle'] = dict(item[selected]) if selected else {'pct':None,'tokens':None,'over':False}
        estimated = sum(d['cycle'].get('estimated_tokens',0) for d in item['devices'])
        if estimated:
            item['cycle']['estimated_tokens'] = estimated
        models = sorted(member_models[item['id']].values(),
                        key=lambda row:(-row['tokens'],row['model'] or ''))
        for row in models:
            row['token_share'] = row['tokens']/item['cycle']['tokens'] if item['cycle']['tokens'] else 0.0
        item['cycle']['models'] = models
    window = results[selected][0] if selected else None
    history,older,bounds=[],None,None
    interval={'15':900,'30':1800,'60':3600}.get(request.args.get('interval'),0)
    if latest_window:
        minutes=latest_window['minutes']
        if interval and request.args.get('days')=='30':
            # Calendar days in Beijing. Archive pages skip fully empty months.
            midnight=(current+28800)//86400*86400-28800+86400
            before=request.args.get('before',default=midnight,type=int)
            if not 0<before<=midnight:
                fail(400,'记录范围无效')
            bounds=(before-30*86400,before)
            prior=db().execute('SELECT max(ts) FROM scoped_snapshots WHERE minutes=? AND ts<?',
                               (minutes,bounds[0])).fetchone()[0]
            if prior is not None:
                older=min(bounds[0],(prior+28800)//86400*86400-28800+86400)
        history=recent_changes(minutes,latest_window['attribution']['weights'],interval,bounds)
    return jsonify(now=current,user=public_user(g.user),current_device_id=g.user['device_id'],
                   cycle=window,pending_reset=pending_reset,
                   windows={k:v[0] for k,v in results.items()},members=list(users.values()),
                   history=history,history_older=older)


def main():
    parser = argparse.ArgumentParser()
    subs = parser.add_subparsers(dest='action',required=True)
    for action in ('bootstrap','recovery','rename-admin'):
        sub = subs.add_parser(action)
        sub.add_argument('--name',required=True)
        if action=='rename-admin':
            sub.add_argument('--from-name',required=True)
    subs.add_parser('init')
    args = parser.parse_args()
    with app.app_context():
        initialize()
        if args.action == 'init':
            return
        name = args.name.strip()
        if not 1<=len(name)<=64 or any(ord(c)<32 for c in name):
            raise SystemExit('Invalid user name')
        with db():
            db().execute('BEGIN IMMEDIATE')
            if args.action=='rename-admin':
                old = db().execute('SELECT id FROM users WHERE name=? AND admin=1',(args.from_name,)).fetchone()
                target = db().execute('SELECT id,admin FROM users WHERE name=?',(name,)).fetchone()
                if old is None:
                    if target is not None and target['admin']:
                        return
                    raise SystemExit('Source administrator does not exist')
                if target is not None and target['id']!=old['id']:
                    raise SystemExit('Target name is already in use')
                db().execute('UPDATE users SET name=? WHERE id=?',(name,old['id']))
                return
            if args.action=='bootstrap':
                if db().execute('SELECT 1 FROM users WHERE admin=1 LIMIT 1').fetchone():
                    raise SystemExit('An administrator already exists')
                db().execute("INSERT INTO users(name,password,admin) VALUES (?,'',1)",(name,))
            row = db().execute('SELECT id FROM users WHERE name=? AND admin=1',(name,)).fetchone()
            if row is None:
                raise SystemExit('Unknown administrator')
            code,_ = mint_login_code(row['id'])
        # Intended for a trusted local administrator; redeem from the URL fragment.
        print(code)

if __name__=='__main__':
    main()
