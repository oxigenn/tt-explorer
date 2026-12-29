#!/usr/bin/env python3
"""
server.py — веб-интерфейс для TikTok unofficial client.

Авторизация, SQLite, кэширование, настройки из UI.

Запуск:
  python3 server.py [порт]          # порт по умолчанию 8080
  или через Docker / docker-compose
"""
import hashlib, json, os, secrets, shutil, sqlite3, subprocess, sys, time, traceback, uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from snippet import TT

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.db"))
ADMIN_USER = "admin"
ADMIN_PASS = "OXIgenn123!"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
LIST_SCRIPT = os.path.join(APP_DIR, "tt_list_fetch.js")
NODE_BIN = os.environ.get("NODE_BIN") or shutil.which("node") or "node"
TT_MAX_PAGES = int(os.environ.get("TT_MAX_PAGES", "220"))

# ---------------------------------------------------------------- DB
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def init_db():
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS config (
            key TEXT PRIMARY KEY, value TEXT
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            created_at REAL
        );
        CREATE TABLE IF NOT EXISTS cached_users (
            username TEXT PRIMARY KEY,
            data TEXT, cached_at REAL
        );
        CREATE TABLE IF NOT EXISTS cached_lists (
            key TEXT PRIMARY KEY,
            data TEXT, count INTEGER, cached_at REAL
        );
    """)
    conn.commit()
    conn.close()

def ensure_admin():
    conn = get_db()
    pw_hash = hashlib.sha256(ADMIN_PASS.encode()).hexdigest()
    conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES ('admin_pw', ?)", (pw_hash,))
    conn.commit()
    conn.close()

# ---------------------------------------------------------------- helpers
def check_auth(token):
    if not token:
        return False
    conn = get_db()
    row = conn.execute("SELECT 1 FROM sessions WHERE token = ?", (token,)).fetchone()
    conn.close()
    return row is not None

def create_session():
    token = secrets.token_hex(32)
    conn = get_db()
    conn.execute("INSERT INTO sessions (token, created_at) VALUES (?, ?)", (token, time.time()))
    conn.commit()
    conn.close()
    return token

def get_config(key):
    conn = get_db()
    row = conn.execute("SELECT value FROM config WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else None

def set_config(key, value):
    conn = get_db()
    conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)", (key, value))
    conn.commit()
    conn.close()

def get_cached_user(username):
    conn = get_db()
    row = conn.execute("SELECT data, cached_at FROM cached_users WHERE username = ?", (username,)).fetchone()
    conn.close()
    if row and time.time() - row["cached_at"] < 3600:
        return json.loads(row["data"])
    return None

def cache_user(username, data):
    conn = get_db()
    conn.execute("INSERT OR REPLACE INTO cached_users (username, data, cached_at) VALUES (?, ?, ?)",
                 (username, json.dumps(data, ensure_ascii=False), time.time()))
    conn.commit()
    conn.close()

def get_cached_list(key):
    conn = get_db()
    row = conn.execute("SELECT data, count, cached_at FROM cached_lists WHERE key = ?", (key,)).fetchone()
    conn.close()
    if row and time.time() - row["cached_at"] < 7200:
        return {"count": row["count"], "users": json.loads(row["data"])}
    return None

def cache_list(key, users):
    conn = get_db()
    conn.execute("INSERT OR REPLACE INTO cached_lists (key, data, count, cached_at) VALUES (?, ?, ?, ?)",
                 (key, json.dumps(users, ensure_ascii=False), len(users), time.time()))
    conn.commit()
    conn.close()

def get_tt():
    sid = get_config("tt_sessionid")
    if not sid:
        return None, "TikTok sessionid не задан. Откройте Настройки."
    ttwid = get_config("tt_ttwid") or ""
    return TT(sid, ttwid, pause=1.2), None

def run_browser_list(username, list_type):
    """Fetch Following/Followers through a logged-in headless browser.

    TikTok signs /api/user/list/ in JS (X-Dynosaur/X-Gnarly), so a plain HTTP
    request returns an empty body. tt_list_fetch.js drives a browser that is
    logged in with the stored session cookie and pages the modal.
    """
    sid = get_config("tt_sessionid")
    if not sid:
        raise RuntimeError("TikTok sessionid не задан. Откройте Настройки.")
    ttwid = get_config("tt_ttwid") or ""
    env = dict(os.environ)
    env.update({
        "HANDLE": username.lstrip("@"),
        "TYPE": "followers" if list_type == "followers" else "following",
        "MAX_PAGES": str(TT_MAX_PAGES),
        "TT_SESSIONID": sid,
        "TT_TTWID": ttwid,
        "PATH": (os.environ.get("PATH", "") + ":/home/user/.local/bin"),
    })
    proc = subprocess.run([NODE_BIN, LIST_SCRIPT], env=env,
                          capture_output=True, text=True, timeout=900)
    out = (proc.stdout or "").strip().splitlines()
    if not out:
        raise RuntimeError(f"Фетчер не вернул данных: {(proc.stderr or '')[-300:]}")
    try:
        data = json.loads(out[-1])
    except Exception:
        raise RuntimeError(f"Некорректный ответ фетчера: {out[-1][:300]}")
    if data.get("error"):
        raise RuntimeError(data["error"])
    return data

def fmt_user(u):
    return {
        "id": u.get("id", ""),
        "nickname": u.get("nickname", ""),
        "uniqueId": u.get("uniqueId", ""),
        "signature": u.get("signature", ""),
        "avatarUrl": u.get("avatarUrl") or u.get("avatarLarger", "") or u.get("avatarMedium", ""),
        "verified": u.get("verified", False),
    }

# ---------------------------------------------------------------- Handler
class Handler(BaseHTTPRequestHandler):
    def _json(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, path):
        here = os.path.dirname(os.path.abspath(__file__))
        fpath = os.path.join(here, path)
        try:
            with open(fpath, "rb") as f:
                data = f.read()
            ct = "text/html; charset=utf-8" if path.endswith(".html") else "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except FileNotFoundError:
            self.send_error(404)

    def _cookie(self, name):
        for c in self.headers.get("Cookie", "").split(";"):
            c = c.strip()
            if c.startswith(name + "="):
                return c[len(name) + 1:]
        return None

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length)) if length else {}

    def _authed(self):
        return check_auth(self._cookie("session"))

    # --- GET ---
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)

        # публичные маршруты
        if path == "/login" or path == "/":
            if path == "/" and not self._authed():
                return self._html("login.html")
            return self._html("index.html")
        if path == "/api/health":
            return self._json(200, {"ok": True})

        # всё остальное — только для авторизованных
        if path.startswith("/api/") and path != "/api/login":
            if not self._authed():
                return self._json(401, {"error": "Не авторизован"})

        try:
            self._route_api(path, qs)
        except Exception as e:
            traceback.print_exc()
            self._json(500, {"error": str(e)})

    def _route_api(self, path, qs):
        # --- auth ---
        if path == "/api/login/check":
            return self._json(200, {"ok": True})

        if path == "/api/logout":
            token = self._cookie("session")
            if token:
                conn = get_db()
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                conn.commit()
                conn.close()
            return self._json(200, {"ok": True})

        # --- user search ---
        if path == "/api/user":
            username = qs.get("username", [""])[0].lstrip("@").strip()
            if not username:
                return self._json(400, {"error": "Укажите username"})
            cached = get_cached_user(username)
            if cached:
                return self._json(200, {**cached, "_cached": True})
            tt, err = get_tt()
            if err:
                return self._json(500, {"error": err})
            ud = tt.user_by_name(username)
            u, st = ud["user"], ud["stats"]
            data = {
                "nickname": u.get("nickname", ""),
                "uniqueId": u.get("uniqueId", ""),
                "id": u.get("id", ""),
                "signature": u.get("signature", ""),
                "avatarUrl": u.get("avatarLarger", "") or u.get("avatarMedium", ""),
                "verified": u.get("verified", False),
                "followerCount": st.get("followerCount", 0),
                "followingCount": st.get("followingCount", 0),
                "videoCount": st.get("videoCount", 0),
                "heartCount": st.get("heartCount", 0),
            }
            cache_user(username, data)
            return self._json(200, data)

        # --- following / followers ---
        if path in ("/api/following", "/api/followers"):
            username = qs.get("username", [""])[0].lstrip("@").strip()
            if not username:
                return self._json(400, {"error": "Укажите username"})
            list_type = "following" if path == "/api/following" else "followers"
            cache_key = f"{list_type}:{username}"
            cached = get_cached_list(cache_key)
            if cached:
                return self._json(200, {**cached, "_cached": True})
            data = run_browser_list(username, list_type)
            users = [fmt_user(u) for u in data.get("users", [])]
            cache_list(cache_key, users)
            return self._json(200, {
                "count": len(users),
                "reportedTotal": data.get("reportedTotal"),
                "hasMore": data.get("hasMore"),
                "users": users,
            })

        # --- compare ---
        if path == "/api/compare":
            a = qs.get("a", [""])[0].lstrip("@").strip()
            b = qs.get("b", [""])[0].lstrip("@").strip()
            if not a or not b:
                return self._json(400, {"error": "Укажите двух пользователей"})

            def following_ids(name):
                key = f"following:{name}"
                cached = get_cached_list(key)
                if cached:
                    return {str(u.get("id")) for u in cached["users"]}
                data = run_browser_list(name, "following")
                users = [fmt_user(u) for u in data.get("users", [])]
                cache_list(key, users)
                return {str(u.get("id")) for u in users}

            ids_a = following_ids(a)
            ids_b = following_ids(b)
            return self._json(200, {
                "userA": a, "userB": b,
                "countA": len(ids_a), "countB": len(ids_b),
                "commonCount": len(ids_a & ids_b),
                "onlyACount": len(ids_a - ids_b), "onlyBCount": len(ids_b - ids_a),
            })

        # --- config ---
        if path == "/api/config":
            sid = get_config("tt_sessionid") or ""
            return self._json(200, {
                "has_sessionid": bool(sid),
                "sessionid_preview": (sid[:8] + "...") if sid else "",
                "has_ttwid": bool(get_config("tt_ttwid") or ""),
            })

        # --- stats ---
        if path == "/api/stats":
            conn = get_db()
            u = conn.execute("SELECT COUNT(*) c FROM cached_users").fetchone()["c"]
            l = conn.execute("SELECT COUNT(*) c FROM cached_lists").fetchone()["c"]
            s = conn.execute("SELECT COUNT(*) c FROM sessions").fetchone()["c"]
            conn.close()
            return self._json(200, {"cachedUsers": u, "cachedLists": l, "activeSessions": s})

        self.send_error(404)

    # --- POST ---
    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        try:
            body = self._read_body()
        except Exception:
            return self._json(400, {"error": "Неверный JSON"})

        if path == "/api/login":
            user = body.get("username", "")
            pw = body.get("password", "")
            stored_pw = get_config("admin_pw")
            pw_hash = hashlib.sha256(pw.encode()).hexdigest()
            if user == ADMIN_USER and stored_pw == pw_hash:
                token = create_session()
                self._json(200, {"ok": True, "token": token})
            else:
                self._json(401, {"error": "Неверный логин или пароль"})
            return

        # всё остальное — только авторизованным
        if not self._authed():
            return self._json(401, {"error": "Не авторизован"})

        if path == "/api/config":
            if "tt_sessionid" in body:
                set_config("tt_sessionid", body["tt_sessionid"].strip())
            if "tt_ttwid" in body:
                set_config("tt_ttwid", body["tt_ttwid"].strip())
            return self._json(200, {"ok": True})

        if path == "/api/cache/clear":
            conn = get_db()
            conn.execute("DELETE FROM cached_users")
            conn.execute("DELETE FROM cached_lists")
            conn.commit()
            conn.close()
            return self._json(200, {"ok": True})

        self.send_error(404)

    def log_message(self, format, *args):
        pass  # тихо

# ---------------------------------------------------------------- main
if __name__ == "__main__":
    init_db()
    ensure_admin()
    print(f"TikTok Explorer: http://localhost:{PORT}")
    print(f"Логин: {ADMIN_USER}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
