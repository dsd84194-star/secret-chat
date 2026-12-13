import socketio
import sqlite3
from datetime import datetime, timezone, timedelta
import jwt
from werkzeug.security import check_password_hash, generate_password_hash
import json
import os

# --- CONFIGURATION ---
SECRET_KEY = "super-secret-key-change-this-in-production"

USERS = {}
USER_PROFILES = {}

sio = socketio.Server(cors_allowed_origins="*", async_mode='threading')
app = socketio.WSGIApp(sio)


# --- HTTP ROUTING (Serving HTML, Login & Register) ---
def api_app(environ, start_response):
    path = environ['PATH_INFO']

    # CORS Preflight
    if environ['REQUEST_METHOD'] == 'OPTIONS':
        start_response('200 OK', [
            ('Access-Control-Allow-Origin', '*'),
            ('Access-Control-Allow-Methods', 'POST, OPTIONS'),
            ('Access-Control-Allow-Headers', 'Content-Type')
        ])
        return [b'']

    # 1. Serve the HTML frontend
    if environ['REQUEST_METHOD'] == 'GET' and (path == '/' or path == '/index.html'):
        try:
            with open('index.html', 'rb') as f:
                content = f.read()
            start_response('200 OK', [('Content-Type', 'text/html')])
            return [content]
        except FileNotFoundError:
            start_response('404 Not Found', [('Content-Type', 'text/plain')])
            return [b'index.html not found. Please upload it to GitHub.']

    # 2. Handle API endpoints
    if environ['REQUEST_METHOD'] == 'POST' and path in ['/login', '/register']:
        try:
            request_body_size = int(environ.get('CONTENT_LENGTH', 0))
            request_body = environ['wsgi.input'].read(request_body_size)
            data = json.loads(request_body)

            username = data.get('username', '').strip()
            password = data.get('password', '')

            if not username or not password:
                start_response('400 Bad Request', [('Content-Type', 'application/json')])
                return [json.dumps({'error': 'Username and password required'}).encode('utf-8')]

            if path == '/register':
                if username in USERS:
                    start_response('400 Bad Request', [('Content-Type', 'application/json')])
                    return [json.dumps({'error': 'Username already taken'}).encode('utf-8')]

                USERS[username] = generate_password_hash(password)
                USER_PROFILES[username] = {"bio": "New here!", "avatar": ""}

                start_response('200 OK', [('Content-Type', 'application/json')])
                return [json.dumps({'message': 'Registered successfully'}).encode('utf-8')]

            if path == '/login':
                if username in USERS and check_password_hash(USERS[username], password):
                    token = jwt.encode({
                        'username': username,
                        'exp': datetime.now(timezone.utc) + timedelta(hours=12)
                    }, SECRET_KEY, algorithm='HS256')

                    start_response('200 OK', [('Content-Type', 'application/json')])
                    return [json.dumps({'token': token}).encode('utf-8')]
                else:
                    start_response('401 Unauthorized', [('Content-Type', 'application/json')])
                    return [json.dumps({'error': 'Invalid credentials'}).encode('utf-8')]

        except Exception as e:
            start_response('400 Bad Request', [('Content-Type', 'text/plain')])
            return [str(e).encode('utf-8')]

    # 3. Pass Socket.IO traffic to the engine
    return app(environ, start_response)


# ========== Database Initialization ==========
conn = sqlite3.connect('offline_messages.db', check_same_thread=False)
conn.execute('''CREATE TABLE IF NOT EXISTS pending_msgs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient TEXT NOT NULL,
    sender TEXT NOT NULL,
    content TEXT NOT NULL,
    timestamp TEXT
)''')
conn.commit()

# ========== Online User Tracking ==========
online_users = {}


def broadcast_status():
    sio.emit('status_update', list(online_users.keys()))


def add_online(username, sid):
    if username not in online_users: online_users[username] = set()
    online_users[username].add(sid)
    broadcast_status()


def remove_online(username, sid):
    if username in online_users:
        online_users[username].discard(sid)
        if not online_users[username]:
            del online_users[username]
            broadcast_status()


def is_online(username):
    return username in online_users and len(online_users[username]) > 0


# ========== SECURITY MIDDLEWARE ==========
@sio.event
def connect(sid, environ, auth):
    token = auth.get('token') if auth else None
    if not token: return False

    try:
        decoded = jwt.decode(token, SECRET_KEY, algorithms=['HS256'])
        username = decoded['username']
    except:
        return False

    add_online(username, sid)
    print(f'[CONNECT] {username} connected')

    cursor = conn.execute('SELECT id, sender, content, timestamp FROM pending_msgs WHERE recipient = ? ORDER BY id',
                          (username,))
    rows = cursor.fetchall()
    for row in rows:
        sio.emit('offline_message', {'sender': row[1], 'content': row[2], 'timestamp': row[3]}, to=sid)
        conn.execute('DELETE FROM pending_msgs WHERE id = ?', (row[0],))
    conn.commit()


# ========== Message Events ==========
@sio.event
def send_message(sid, data):
    sender = next((user for user, sids in online_users.items() if sid in sids), None)
    if not sender: return

    recipient = data.get('to')
    content = data.get('content')
    if not recipient or not content: return

    if is_online(recipient):
        for target_sid in online_users[recipient]:
            sio.emit('new_message', {'from': sender, 'content': content, 'timestamp': datetime.now().isoformat()},
                     to=target_sid)
    else:
        conn.execute('INSERT INTO pending_msgs (recipient, sender, content, timestamp) VALUES (?, ?, ?, ?)',
                     (recipient, sender, content, datetime.now().isoformat()))
        conn.commit()
        sio.emit('message_queued', {'to': recipient}, to=sid)


# ========== Profile Events ==========
@sio.event
def get_profiles(sid):
    sio.emit('all_profiles', USER_PROFILES, to=sid)
    sio.emit('status_update', list(online_users.keys()), to=sid)


@sio.event
def update_profile(sid, data):
    sender = next((user for user, sids in online_users.items() if sid in sids), None)
    if sender and sender in USER_PROFILES:
        USER_PROFILES[sender]['bio'] = data.get('bio', '')
        USER_PROFILES[sender]['avatar'] = data.get('avatar', '')
        sio.emit('all_profiles', USER_PROFILES)


@sio.event
def disconnect(sid):
    for username, sids in list(online_users.items()):
        if sid in sids:
            remove_online(username, sid)
            print(f'[DISCONNECT] {username}')
            break


# ========== Startup ==========
if __name__ == '__main__':
    from werkzeug.serving import run_simple

    port = int(os.environ.get('PORT', 5000))
    print(f'Server running on port {port}')
    run_simple('0.0.0.0', port, api_app, threaded=True)