"""随传的本地传输与存储；不依赖桌面 GUI，可独立测试。"""
import base64
import hashlib
import hmac
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PORT = 18765
DISCOVERY_PORT = 18766
MAX_FILE = 512 * 1024 * 1024
MAX_JSON = 128 * 1024
MAX_TEXT = 64 * 1024
MAX_DEVICE_NAME = 80
# JSON 转义可能把一个正文字符扩展为六个字节。
MAX_TEXT_JSON = 12 * MAX_TEXT + 1024
log = logging.getLogger('deskbridge')


def data_dir():
    if sys.platform == 'win32':
        return Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'DeskBridge'
    if sys.platform == 'darwin':
        return Path.home() / 'Library/Application Support/DeskBridge'
    return Path.home() / '.local/share/DeskBridge'


def addresses():
    found = set()
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            if not item[4][0].startswith('127.'):
                found.add(item[4][0])
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('192.0.2.1', 80))  # 仅查询路由选用的本地地址，不发送网络数据。
            found.add(s.getsockname()[0])
    except OSError:
        pass
    return sorted(found)


DEVICE_ONLINE_SECONDS = 12


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.files = self.root / '接收文件'
        self.files.mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.root / 'history.sqlite3', check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY, name TEXT NOT NULL,
                    token TEXT UNIQUE NOT NULL, seen REAL DEFAULT 0, route TEXT DEFAULT '',
                    alias TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS messages(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT UNIQUE NOT NULL, device TEXT NOT NULL, direction TEXT NOT NULL,
                    kind TEXT NOT NULL, text TEXT DEFAULT '', html TEXT NOT NULL DEFAULT '', name TEXT DEFAULT '',
                    mime TEXT DEFAULT '', size INTEGER DEFAULT 0, path TEXT DEFAULT '',
                    sha256 TEXT DEFAULT '', time REAL NOT NULL);
            ''')
            self.db.execute('BEGIN IMMEDIATE')
            columns = {column['name'] for column in self.db.execute('PRAGMA table_info(messages)')}
            if 'html' not in columns:
                self.db.execute("ALTER TABLE messages ADD COLUMN html TEXT NOT NULL DEFAULT ''")
            columns = {column['name'] for column in self.db.execute('PRAGMA table_info(devices)')}
            if 'alias' not in columns:
                self.db.execute("ALTER TABLE devices ADD COLUMN alias TEXT NOT NULL DEFAULT ''")
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key='id'").fetchone()
            self.id = row[0] if row else str(uuid.uuid4())
            if not row:
                with self.db:
                    self.db.execute("INSERT INTO settings VALUES('id',?)", (self.id,))
        self.code = f'{secrets.randbelow(1000000):06d}'
        self.attempts = {}
        self.connections = {}

    def pair(self, ip, body):
        now = time.monotonic()
        with self.lock:
            attempts = [t for t in self.attempts.get(ip, []) if now-t < 60]
            self.attempts[ip] = attempts
            if len(attempts) >= 5:
                raise ValueError('尝试过多，请一分钟后重试')
            attempts.append(now)
            if not hmac.compare_digest(str(body.get('code', '')), self.code):
                raise PermissionError('配对码不正确')
            device = str(uuid.UUID(body['device']))
            # 重复配对保留原令牌，避免网络响应丢失后重试使旧连接失效。
            row = self.db.execute('SELECT token FROM devices WHERE id=?', (device,)).fetchone()
            token = row[0] if row else secrets.token_urlsafe(32)
            with self.db:
                self.db.execute('INSERT INTO devices(id,name,token) VALUES(?,?,?) '
                                'ON CONFLICT(id) DO UPDATE SET name=excluded.name',
                                (device, str(body.get('name', '手机'))[:MAX_DEVICE_NAME], token))
                self.db.execute("UPDATE messages SET device=(SELECT id FROM devices ORDER BY rowid LIMIT 1) "
                                "WHERE device='' AND direction='out'")
            paired_at = time.monotonic()
            self.connections[device] = (paired_at, paired_at, paired_at)
            return {'token': token, 'server': self.id, 'name': socket.gethostname()}

    def authenticate(self, token, route):
        with self.lock:
            row = self.db.execute('SELECT id FROM devices WHERE token=?', (token,)).fetchone()
            if not row:
                raise PermissionError('请重新配对')
            device = row[0]
            with self.db:
                self.db.execute('UPDATE devices SET seen=?,route=? WHERE id=?', (time.time(), route, device))
            now = time.monotonic()
            last_activity, connected_at, paired_at = self.connections.get(device, (0, 0, 0))
            if not connected_at or now - last_activity >= DEVICE_ONLINE_SECONDS:
                connected_at = now
            self.connections[device] = (now, connected_at, paired_at)
            return device

    def devices(self):
        with self.lock:
            rows = self.db.execute(
                "SELECT id, COALESCE(NULLIF(alias, ''), name) AS name, seen, route FROM devices ORDER BY name, id"
            )
            devices = []
            for row in rows:
                _, connected_at, paired_at = self.connections.get(row['id'], (0, 0, 0))
                devices.append(dict(row, connected_at=connected_at, paired_at=paired_at))
            return devices

    def set_device_alias(self, device, alias):
        alias = alias.strip()
        if len(alias) > MAX_DEVICE_NAME:
            raise ValueError(f'名称不能超过 {MAX_DEVICE_NAME} 个字符')
        with self.lock, self.db:
            cursor = self.db.execute('UPDATE devices SET alias=? WHERE id=?', (alias, device))
            if not cursor.rowcount:
                raise ValueError('找不到这台已配对的手机')

    def messages(self, device, after=0, limit=100):
        with self.lock:
            return [dict(r) for r in self.db.execute('SELECT * FROM messages WHERE device=? AND seq>? ORDER BY seq LIMIT ?',
                                                    (device, after, limit))]

    def message(self, mid, device):
        with self.lock:
            row = self.db.execute('SELECT * FROM messages WHERE id=? AND device=?', (mid, device)).fetchone()
            return dict(row) if row else None

    def recent_messages(self, device):
        with self.lock:
            rows = self.db.execute('SELECT * FROM messages WHERE device=? ORDER BY seq DESC LIMIT 300', (device,))
            return [dict(row) for row in reversed(rows.fetchall())]

    def insert(self, device, direction, mid, kind, **fields):
        mid = str(uuid.UUID(mid))
        with self.lock, self.db:
            if direction == 'out' and not device:
                # 文件入队时复制可能刚完成，期间第一台手机可能已经配对。
                self.db.execute('BEGIN IMMEDIATE')
                first = self.db.execute('SELECT id FROM devices ORDER BY rowid LIMIT 1').fetchone()
                device = first['id'] if first else ''
            prior = self.db.execute('SELECT * FROM messages WHERE id=?', (mid,)).fetchone()
            if prior:
                if prior['device'] != device or prior['direction'] != direction:
                    raise PermissionError('消息归属不匹配')
                return dict(prior)
            fields.update(id=mid, device=device, direction=direction, kind=kind, time=time.time())
            names = list(fields)
            self.db.execute('INSERT INTO messages (' + ','.join(names) + ') VALUES (' + ','.join('?' for _ in names) + ')',
                            tuple(fields[n] for n in names))
            return self.message(mid, device)

    def send_text(self, device, text, html=''):
        validate_text(text, html)
        return self.insert(device, 'out', str(uuid.uuid4()), 'text', text=text, html=html)

    def send_file(self, device, source):
        source = Path(source)
        if not source.is_file() or source.stat().st_size > MAX_FILE:
            raise ValueError('文件不存在或超过 512 MB')
        mid = str(uuid.uuid4())
        folder = self.files / mid
        folder.mkdir()
        target = folder / safe_name(source.name)
        try:
            shutil.copyfile(source, target)
            return self.insert(device, 'out', mid, 'file', name=target.name, path=str(target),
                               mime=mimetypes.guess_type(source.name)[0] or 'application/octet-stream',
                               size=target.stat().st_size, sha256=digest(target))
        except Exception:
            shutil.rmtree(folder, ignore_errors=True)
            raise


def safe_name(name):
    # 跨平台处理两种路径分隔符、保留名和控制字符，最终路径始终位于 UUID 子目录。
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(name)).strip(' .')[:160]
    if not name or name.split('.')[0].upper() in {'CON','PRN','AUX','NUL',*(f'COM{i}' for i in range(10)),*(f'LPT{i}' for i in range(10))}:
        name = '_' + (name or '文件')
    return name


def digest(path):
    sha = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            sha.update(block)
    return sha.hexdigest()


def public_message(row):
    return {k: v for k, v in row.items() if k not in ('path', 'device') and (k != 'html' or v)}


def validate_text(text, html):
    if not isinstance(text, str) or not text.strip() or len(text.encode('utf-8')) > MAX_TEXT:
        raise ValueError('文字为空或超过 64 KB')
    if not isinstance(html, str) or len(html.encode('utf-8')) > MAX_TEXT:
        raise ValueError('富文本格式无效或超过 64 KB')


class Handler(BaseHTTPRequestHandler):
    server_version = 'DeskBridge/1'

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, *_):
        pass

    def reply(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def json_body(self, limit=MAX_JSON):
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= limit:
            raise ValueError('请求体过大或为空')
        body = json.loads(self.rfile.read(length))
        if not isinstance(body, dict):
            raise ValueError('请求格式错误')
        return body

    def do_GET(self):
        self.handle_request('GET')

    def do_POST(self):
        self.handle_request('POST')

    def handle_request(self, method):
        try:
            self.dispatch(method)
        except PermissionError as error:
            self.reply(401, {'error': str(error)})
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
            self.reply(400, {'error': str(error)[:160]})
        except (OSError, TimeoutError):
            log.info('连接中断：%s %s', method, urlparse(self.path).path)
        except Exception:
            log.exception('传输失败：%s %s', method, urlparse(self.path).path)
            self.reply(500, {'error': '电脑端处理失败，请查看诊断日志'})

    def dispatch(self, method):
        store = self.server.store
        url = urlparse(self.path)
        if method == 'GET' and url.path == '/info':
            self.reply(200, {'server': store.id, 'name': socket.gethostname(), 'protocol': 1, 'richText': True})
            return
        if method == 'POST' and url.path == '/pair':
            self.reply(200, store.pair(self.client_address[0], self.json_body()))
            return
        token = self.headers.get('Authorization', '').removeprefix('Bearer ')
        route = self.headers.get('X-Transport')
        if route not in ('ADB', 'Wi-Fi'):
            route = 'ADB' if self.client_address[0] == '127.0.0.1' else 'Wi-Fi'
        device = store.authenticate(token, route)
        if method == 'GET' and url.path == '/messages':
            after = max(0, int(parse_qs(url.query).get('after', ['0'])[0]))
            page, total = [], 0
            for row in store.messages(device, after):
                entry = public_message(row)
                amount = len(json.dumps(entry, ensure_ascii=False).encode())
                if page and total + amount > 512 * 1024:
                    break
                page.append(entry)
                total += amount
            self.reply(200, {'messages': page})
        elif method == 'POST' and url.path == '/text':
            body = self.json_body(MAX_TEXT_JSON)
            text, html = body['text'], body.get('html', '')
            validate_text(text, html)
            row = store.insert(device, 'in', body['id'], 'text', text=text, html=html)
            self.reply(200, public_message(row))
        elif method == 'POST' and url.path == '/file':
            mid = str(uuid.UUID(self.headers['X-Message-Id']))
            with store.lock:
                prior = store.db.execute('SELECT device,direction FROM messages WHERE id=?', (mid,)).fetchone()
                if prior and (prior['device'] != device or prior['direction'] != 'in'):
                    raise PermissionError('消息归属不匹配')
            length = int(self.headers.get('Content-Length', '-1'))
            if not 0 <= length <= MAX_FILE:
                raise ValueError('单个文件不能超过 512 MB')
            name = safe_name(base64.b64decode(self.headers['X-Filename'], validate=True).decode('utf-8'))
            expected = self.headers.get('X-SHA256', '')
            if not re.fullmatch('[0-9a-f]{64}', expected):
                raise ValueError('缺少文件校验值')
            folder = store.files / mid
            folder.mkdir(exist_ok=True)
            temp = folder / (str(uuid.uuid4()) + '.part')
            target = folder / name
            sha = hashlib.sha256()
            try:
                remaining = length
                with temp.open('wb') as stream:
                    while remaining:
                        block = self.rfile.read(min(1024 * 1024, remaining))
                        if not block:
                            raise ValueError('文件传输未完成')
                        stream.write(block)
                        sha.update(block)
                        remaining -= len(block)
                if not hmac.compare_digest(sha.hexdigest(), expected):
                    raise ValueError('文件校验失败，请重新发送')
                # 同一消息的并发重试也只能产生一个完整文件和一条记录。
                with store.lock:
                    existing = store.db.execute('SELECT * FROM messages WHERE id=?', (mid,)).fetchone()
                    if existing:
                        if existing['device'] != device or existing['direction'] != 'in':
                            raise PermissionError('消息归属不匹配')
                        self.reply(200, public_message(dict(existing)))
                        return
                    temp.replace(target)
                    row = store.insert(device, 'in', mid, 'file', name=name, path=str(target), size=length,
                                       mime=self.headers.get('X-Mime', 'application/octet-stream')[:160], sha256=expected)
                self.reply(200, public_message(row))
            finally:
                temp.unlink(missing_ok=True)
        elif method == 'GET' and url.path.startswith('/file/'):
            row = store.message(url.path.split('/')[-1], device)
            if not row or row['kind'] != 'file' or not Path(row['path']).is_file():
                self.reply(404, {'error': '文件不存在'})
                return
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Length', str(Path(row['path']).stat().st_size))
            self.send_header('X-SHA256', row['sha256'])
            self.end_headers()
            with open(row['path'], 'rb') as stream:
                shutil.copyfileobj(stream, self.wfile, 1024 * 1024)
        else:
            self.reply(404, {'error': '接口不存在'})


class Service:
    def __init__(self, root=None, host='0.0.0.0', port=PORT, discover=True):
        self.store = Store(root or data_dir())
        self.http = ThreadingHTTPServer((host, port), Handler)
        self.http.daemon_threads = True
        self.http.store = self.store
        self.port = self.http.server_port
        self.stop = threading.Event()
        self.discover = discover
        self.adb_status = 'ADB 未连接'

    def start(self):
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        if self.discover:
            threading.Thread(target=self.discovery_loop, daemon=True).start()
            threading.Thread(target=self.adb_loop, daemon=True).start()

    def close(self):
        self.stop.set()
        self.http.shutdown()
        self.http.server_close()

    def discovery_loop(self):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.bind(('', DISCOVERY_PORT))
                sock.settimeout(1)
                while not self.stop.is_set():
                    try:
                        body, addr = sock.recvfrom(1024)
                        if body == b'DESKBRIDGE_DISCOVER_V1':
                            sock.sendto(json.dumps({'server': self.store.id, 'name': socket.gethostname(), 'port': self.port}).encode(), addr)
                    except socket.timeout:
                        pass
        except OSError:
            log.exception('局域网自动发现不可用，仍可输入电脑地址连接')

    def adb_loop(self):
        adb = find_adb()
        if not adb:
            self.adb_status = '未找到 ADB，Wi-Fi 可用'
            return
        flags = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
        while not self.stop.is_set():
            try:
                result = subprocess.run([adb, 'devices'], capture_output=True, text=True, timeout=5, **flags)
                count = 0
                for line in result.stdout.splitlines()[1:]:
                    parts = line.split()
                    if len(parts) >= 2 and parts[1] == 'device':
                        out = subprocess.run([adb, '-s', parts[0], 'reverse', f'tcp:{PORT}', f'tcp:{self.port}'],
                                             capture_output=True, timeout=5, **flags)
                        count += out.returncode == 0
                self.adb_status = f'ADB 已就绪 · {count} 台' if count else 'ADB 未连接或未授权'
            except (OSError, subprocess.TimeoutExpired):
                self.adb_status = 'ADB 暂不可用，Wi-Fi 可用'
            self.stop.wait(4)


def find_adb():
    roots = [Path(sys.executable).parent, Path(__file__).resolve().parent.parent]
    if getattr(sys, 'frozen', False):
        roots.insert(0, Path(sys._MEIPASS))
    roots += [Path.home() / 'Library/Android/sdk', Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'Android/Sdk']
    for env in ('ANDROID_HOME', 'ANDROID_SDK_ROOT'):
        if os.environ.get(env):
            roots.append(Path(os.environ[env]))
    filename = 'adb.exe' if sys.platform == 'win32' else 'adb'
    for root in roots:
        for path in (root / 'platform-tools' / filename, root / filename):
            if path.is_file():
                return str(path)
    return shutil.which('adb')
