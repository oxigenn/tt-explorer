#!/usr/bin/env python3
"""
server.py — веб-интерфейс для TikTok unofficial client.

Мультиаккаунтный: админ приглашает пользователей ссылками, у каждого своя
независимая база (цели, известные пользователи, совпадения, расписание) и
своя TikTok-сессия.

Запуск:
  python3 server.py [порт]          # порт по умолчанию 8080
"""
import hashlib, json, os, queue, re, secrets, shutil, sqlite3, subprocess, sys
import threading, time, traceback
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
MAX_SCAN_WORKERS = 4
INVITE_DAYS_DEFAULT = 7

SCHED_DEFAULTS = {
    "scan_enabled": "0",
    "scan_interval_min": "180",
    "scan_kind": "both",
    "scan_limit": "5",
    "scan_max_pages": "60",
    "scan_workers": "1",
    "scan_scope": "new",
}
SCAN_KINDS = ("following", "followers", "both")
SCAN_SCOPES = ("new", "stale", "all")

# ---------------------------------------------------------------- DB
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    pw_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',
    created_at REAL
);
CREATE TABLE IF NOT EXISTS invites (
    token TEXT PRIMARY KEY,
    created_by INTEGER,
    created_at REAL,
    expires_at REAL,
    used_at REAL,
    used_by INTEGER,
    note TEXT
);
CREATE TABLE IF NOT EXISTS targets (
    owner_id INTEGER NOT NULL,
    unique_id TEXT NOT NULL,
    tt_id TEXT, nickname TEXT, avatar_url TEXT, signature TEXT,
    verified INTEGER DEFAULT 0,
    follower_count INTEGER, following_count INTEGER,
    status TEXT DEFAULT 'ok',
    added_at REAL, updated_at REAL,
    PRIMARY KEY (owner_id, unique_id)
);
CREATE TABLE IF NOT EXISTS known_users (
    owner_id INTEGER NOT NULL,
    unique_id TEXT NOT NULL,
    tt_id TEXT, nickname TEXT, avatar_url TEXT, signature TEXT,
    verified INTEGER DEFAULT 0,
    first_seen REAL, last_checked REAL,
    checked_following INTEGER DEFAULT 0,
    checked_followers INTEGER DEFAULT 0,
    match_count INTEGER DEFAULT 0,
    new_match_count INTEGER DEFAULT 0,
    last_error TEXT DEFAULT '',
    PRIMARY KEY (owner_id, unique_id)
);
CREATE TABLE IF NOT EXISTS user_sources (
    owner_id INTEGER NOT NULL,
    unique_id TEXT NOT NULL,
    source TEXT NOT NULL,
    list_type TEXT NOT NULL,
    seen_at REAL,
    PRIMARY KEY (owner_id, unique_id, source, list_type)
);
CREATE TABLE IF NOT EXISTS matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL,
    known_user TEXT NOT NULL,
    list_type TEXT NOT NULL,
    target_unique_id TEXT NOT NULL,
    detected_at REAL, last_seen REAL,
    status TEXT DEFAULT 'new',
    UNIQUE (owner_id, known_user, list_type, target_unique_id)
);
CREATE TABLE IF NOT EXISTS scan_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER,
    mode TEXT, kind TEXT,
    started_at REAL, finished_at REAL,
    processed INTEGER DEFAULT 0, found INTEGER DEFAULT 0, errors INTEGER DEFAULT 0,
    status TEXT, log TEXT
);
CREATE INDEX IF NOT EXISTS ix_matches_owner_target ON matches (owner_id, target_unique_id);
CREATE INDEX IF NOT EXISTS ix_matches_owner_user ON matches (owner_id, known_user);
CREATE INDEX IF NOT EXISTS ix_known_owner_match ON known_users (owner_id, match_count);
CREATE INDEX IF NOT EXISTS ix_sources_owner_uid ON user_sources (owner_id, unique_id);
CREATE INDEX IF NOT EXISTS ix_targets_owner ON targets (owner_id);
"""


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _cols(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def init_db():
    conn = get_db()
    conn.executescript(SCHEMA_V2)

    legacy_pw = None

    # --- config: single global -> per owner ---
    if _table_exists(conn, "config") and "owner_id" not in _cols(conn, "config"):
        row = conn.execute("SELECT value FROM config WHERE key='admin_pw'").fetchone()
        legacy_pw = row["value"] if row else None
        conn.execute("ALTER TABLE config RENAME TO config_v1")
        conn.execute("CREATE TABLE config (owner_id INTEGER NOT NULL, key TEXT NOT NULL, value TEXT, PRIMARY KEY (owner_id, key))")
        conn.execute("INSERT INTO config (owner_id, key, value) SELECT 1, key, value FROM config_v1")
        conn.execute("DROP TABLE config_v1")
    elif not _table_exists(conn, "config"):
        conn.execute("CREATE TABLE config (owner_id INTEGER NOT NULL, key TEXT NOT NULL, value TEXT, PRIMARY KEY (owner_id, key))")

    # --- cached_users / cached_lists: per owner ---
    if _table_exists(conn, "cached_users") and "owner_id" not in _cols(conn, "cached_users"):
        conn.execute("ALTER TABLE cached_users RENAME TO cached_users_v1")
        conn.execute("CREATE TABLE cached_users (owner_id INTEGER NOT NULL, username TEXT NOT NULL, data TEXT, cached_at REAL, PRIMARY KEY (owner_id, username))")
        conn.execute("INSERT INTO cached_users (owner_id, username, data, cached_at) SELECT 1, username, data, cached_at FROM cached_users_v1")
        conn.execute("DROP TABLE cached_users_v1")
    elif not _table_exists(conn, "cached_users"):
        conn.execute("CREATE TABLE cached_users (owner_id INTEGER NOT NULL, username TEXT NOT NULL, data TEXT, cached_at REAL, PRIMARY KEY (owner_id, username))")

    if _table_exists(conn, "cached_lists") and "owner_id" not in _cols(conn, "cached_lists"):
        conn.execute("ALTER TABLE cached_lists RENAME TO cached_lists_v1")
        conn.execute("CREATE TABLE cached_lists (owner_id INTEGER NOT NULL, key TEXT NOT NULL, data TEXT, count INTEGER, cached_at REAL, PRIMARY KEY (owner_id, key))")
        conn.execute("INSERT INTO cached_lists (owner_id, key, data, count, cached_at) SELECT 1, key, data, count, cached_at FROM cached_lists_v1")
        conn.execute("DROP TABLE cached_lists_v1")
    elif not _table_exists(conn, "cached_lists"):
        conn.execute("CREATE TABLE cached_lists (owner_id INTEGER NOT NULL, key TEXT NOT NULL, data TEXT, count INTEGER, cached_at REAL, PRIMARY KEY (owner_id, key))")

    # --- sessions: tie to user ---
    if _table_exists(conn, "sessions") and "user_id" not in _cols(conn, "sessions"):
        conn.execute("ALTER TABLE sessions ADD COLUMN user_id INTEGER")
        conn.execute("UPDATE sessions SET user_id=1 WHERE user_id IS NULL")
    elif not _table_exists(conn, "sessions"):
        conn.execute("CREATE TABLE sessions (token TEXT PRIMARY KEY, user_id INTEGER, created_at REAL)")

    # --- admin account ---
    row = conn.execute("SELECT id FROM users WHERE username=?", (ADMIN_USER,)).fetchone()
    if row:
        conn.execute("UPDATE users SET role='admin' WHERE id=?", (row["id"],))
    else:
        conn.execute(
            "INSERT INTO users (username, pw_hash, role, created_at) VALUES (?,?,?,?)",
            (ADMIN_USER, legacy_pw or hashlib.sha256(ADMIN_PASS.encode()).hexdigest(), "admin", time.time()),
        )
    # пароль админа фиксирован (как и в прежней версии)
    conn.execute("UPDATE users SET pw_hash=? WHERE username=?",
                 (hashlib.sha256(ADMIN_PASS.encode()).hexdigest(), ADMIN_USER))

    conn.commit()
    backfill_known(conn, 1)
    conn.execute("PRAGMA user_version=2")
    conn.commit()
    conn.close()


def backfill_known(conn, owner_id):
    """Один раз наполняет базу пользователей из уже собранных кэшей списков."""
    n = conn.execute("SELECT COUNT(*) c FROM known_users WHERE owner_id=?", (owner_id,)).fetchone()["c"]
    if n:
        return
    for r in conn.execute("SELECT key, data FROM cached_lists WHERE owner_id=?", (owner_id,)):
        list_type, _, owner = (r["key"] or "").partition(":")
        if list_type not in ("following", "followers") or not owner:
            continue
        try:
            users = json.loads(r["data"])
        except Exception:
            continue
        for u in users:
            _upsert_user(conn, owner_id, u, source=owner, list_type=list_type)


# ---------------------------------------------------------------- helpers
def norm(uid):
    return (uid or "").lstrip("@").strip().lower()


def check_session(token):
    if not token:
        return None
    conn = get_db()
    row = conn.execute(
        "SELECT u.id, u.username, u.role FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token = ?",
        (token,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def create_session(user_id):
    token = secrets.token_hex(32)
    conn = get_db()
    conn.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
                 (token, user_id, time.time()))
    conn.commit()
    conn.close()
    return token


def get_config(key, owner_id):
    conn = get_db()
    row = conn.execute("SELECT value FROM config WHERE owner_id=? AND key=?", (owner_id, key)).fetchone()
    conn.close()
    return row["value"] if row else None


def set_config(key, value, owner_id):
    conn = get_db()
    conn.execute("INSERT OR REPLACE INTO config (owner_id, key, value) VALUES (?, ?, ?)",
                 (owner_id, key, value))
    conn.commit()
    conn.close()


def get_schedule(owner_id):
    cfg = dict(SCHED_DEFAULTS)
    conn = get_db()
    for r in conn.execute("SELECT key, value FROM config WHERE owner_id=? AND key LIKE 'scan_%'", (owner_id,)):
        if r["value"] is not None:
            cfg[r["key"]] = r["value"]
    conn.close()
    return cfg


def get_cached_user(owner_id, username):
    conn = get_db()
    row = conn.execute("SELECT data, cached_at FROM cached_users WHERE owner_id=? AND username=?",
                       (owner_id, username)).fetchone()
    conn.close()
    if row and time.time() - row["cached_at"] < 3600:
        return json.loads(row["data"])
    return None


def cache_user(owner_id, username, data):
    conn = get_db()
    conn.execute("INSERT OR REPLACE INTO cached_users (owner_id, username, data, cached_at) VALUES (?, ?, ?, ?)",
                 (owner_id, username, json.dumps(data, ensure_ascii=False), time.time()))
    conn.commit()
    conn.close()


def get_cached_list(owner_id, key):
    conn = get_db()
    row = conn.execute("SELECT data, count, cached_at FROM cached_lists WHERE owner_id=? AND key=?",
                       (owner_id, key)).fetchone()
    conn.close()
    if row and time.time() - row["cached_at"] < 7200:
        return {"count": row["count"], "users": json.loads(row["data"])}
    return None


def cache_list(owner_id, key, users):
    conn = get_db()
    conn.execute("INSERT OR REPLACE INTO cached_lists (owner_id, key, data, count, cached_at) VALUES (?, ?, ?, ?, ?)",
                 (owner_id, key, json.dumps(users, ensure_ascii=False), len(users), time.time()))
    conn.commit()
    conn.close()


def get_tt(owner_id):
    sid = get_config("tt_sessionid", owner_id)
    if not sid:
        return None, "TikTok sessionid не задан. Откройте Настройки или Инструкцию."
    ttwid = get_config("tt_ttwid", owner_id) or ""
    return TT(sid, ttwid, pause=1.2), None


def run_browser_list(owner_id, username, list_type, max_pages=None):
    """Fetch Following/Followers through a logged-in headless browser.

    TikTok signs /api/user/list/ in JS (X-Dynosaur/X-Gnarly), so a plain HTTP
    request returns an empty body. tt_list_fetch.js drives a browser that is
    logged in with the stored session cookie and pages the modal.
    """
    sid = get_config("tt_sessionid", owner_id)
    if not sid:
        raise RuntimeError("TikTok sessionid не задан. Откройте Настройки или Инструкцию.")
    ttwid = get_config("tt_ttwid", owner_id) or ""
    env = dict(os.environ)
    env.update({
        "HANDLE": username.lstrip("@"),
        "TYPE": "followers" if list_type == "followers" else "following",
        "MAX_PAGES": str(max_pages or TT_MAX_PAGES),
        "TT_SESSIONID": sid,
        "TT_TTWID": ttwid,
        "PATH": (os.environ.get("PATH", "") + ":/home/user/.local/bin"),
    })
    proc = subprocess.run([NODE_BIN, LIST_SCRIPT], env=env,
                          capture_output=True, text=True, timeout=1200)
    # Не используем splitlines(): bio/никнейм могут содержать U+2028/U+2029,
    # и Python режет по ним валидный JSON.
    raw = (proc.stdout or "").strip()
    if not raw:
        raise RuntimeError(f"Фетчер не вернул данных: {(proc.stderr or '')[-300:]}")
    try:
        data = json.loads(raw)
    except Exception:
        try:
            data = json.loads(raw.rsplit("\n", 1)[-1].strip())
        except Exception:
            raise RuntimeError(f"Некорректный ответ фетчера: {raw[-300:]}")
    if data.get("error"):
        raise RuntimeError(data["error"])
    return data


def fmt_user(u):
    return {
        "id": str(u.get("id", "")),
        "nickname": u.get("nickname", ""),
        "uniqueId": u.get("uniqueId", ""),
        "signature": u.get("signature", ""),
        "avatarUrl": u.get("avatarUrl") or u.get("avatarLarger", "") or u.get("avatarMedium", ""),
        "verified": u.get("verified", False),
    }


# ---------------------------------------------------------------- user base
def _upsert_user(conn, owner_id, u, source=None, list_type=None, now=None):
    uid = norm(u.get("uniqueId"))
    if not uid:
        return None
    now = now or time.time()
    conn.execute("""
        INSERT INTO known_users (owner_id, unique_id, tt_id, nickname, avatar_url, signature, verified, first_seen)
        VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(owner_id, unique_id) DO UPDATE SET
            tt_id      = COALESCE(NULLIF(excluded.tt_id,''), known_users.tt_id),
            nickname   = COALESCE(NULLIF(excluded.nickname,''), known_users.nickname),
            avatar_url = COALESCE(NULLIF(excluded.avatar_url,''), known_users.avatar_url),
            signature  = COALESCE(NULLIF(excluded.signature,''), known_users.signature),
            verified   = MAX(known_users.verified, excluded.verified)
    """, (owner_id, uid, str(u.get("id") or ""), u.get("nickname") or "",
          u.get("avatarUrl") or u.get("avatarLarger") or "", u.get("signature") or "",
          1 if u.get("verified") else 0, now))
    if source:
        conn.execute("""
            INSERT INTO user_sources (owner_id, unique_id, source, list_type, seen_at)
            VALUES (?,?,?,?,?)
            ON CONFLICT(owner_id, unique_id, source, list_type) DO UPDATE SET seen_at=excluded.seen_at
        """, (owner_id, uid, norm(source), list_type, now))
    return uid


def refresh_match_counts(conn, owner_id, uid):
    total = conn.execute("SELECT COUNT(*) c FROM matches WHERE owner_id=? AND known_user=?",
                         (owner_id, uid)).fetchone()["c"]
    new = conn.execute("SELECT COUNT(*) c FROM matches WHERE owner_id=? AND known_user=? AND status='new'",
                       (owner_id, uid)).fetchone()["c"]
    conn.execute("UPDATE known_users SET match_count=?, new_match_count=? WHERE owner_id=? AND unique_id=?",
                 (total, new, owner_id, uid))


def record_matches(conn, owner_id, known_user, list_type, users, now=None):
    now = now or time.time()
    tmap = {r["unique_id"] for r in conn.execute("SELECT unique_id FROM targets WHERE owner_id=?", (owner_id,))}
    found = []
    for u in users:
        uid = norm(u.get("uniqueId"))
        if not uid or uid not in tmap:
            continue
        row = conn.execute("""
            SELECT id FROM matches
            WHERE owner_id=? AND known_user=? AND list_type=? AND target_unique_id=?
        """, (owner_id, known_user, list_type, uid)).fetchone()
        if row:
            conn.execute("UPDATE matches SET last_seen=? WHERE id=?", (now, row["id"]))
        else:
            conn.execute("""
                INSERT INTO matches (owner_id, known_user, list_type, target_unique_id, detected_at, last_seen, status)
                VALUES (?,?,?,?,?,?, 'new')
            """, (owner_id, known_user, list_type, uid, now, now))
        found.append(uid)
    if found:
        refresh_match_counts(conn, owner_id, known_user)
    return found


def store_list(owner_id, owner, list_type, users, owner_info=None):
    """Persist a fetched following/followers list; returns matched target ids."""
    owner_id_norm = norm(owner)
    conn = get_db()
    now = time.time()
    try:
        conn.execute("INSERT OR IGNORE INTO known_users (owner_id, unique_id, first_seen) VALUES (?,?,?)",
                     (owner_id, owner_id_norm, now))
        if owner_info:
            _upsert_user(conn, owner_id, owner_info, now=now)
        for u in users:
            _upsert_user(conn, owner_id, u, source=owner_id_norm, list_type=list_type, now=now)
        found = record_matches(conn, owner_id, owner_id_norm, list_type, users, now=now)
        col = "checked_following" if list_type == "following" else "checked_followers"
        conn.execute(f"UPDATE known_users SET {col}=1, last_checked=?, last_error='' WHERE owner_id=? AND unique_id=?",
                     (now, owner_id, owner_id_norm))
        conn.commit()
    finally:
        conn.close()
    return found


def annotate_users(owner_id, users):
    if not users:
        return []
    tmap = {r["unique_id"] for r in _query("SELECT unique_id FROM targets WHERE owner_id=?", (owner_id,))}
    conn = get_db()
    ids = [norm(u.get("uniqueId")) for u in users]
    info = {}
    for i in range(0, len(ids), 500):
        chunk = [x for x in ids[i:i + 500] if x]
        if not chunk:
            continue
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(
                f"SELECT unique_id, match_count, new_match_count FROM known_users WHERE owner_id=? AND unique_id IN ({marks})",
                (owner_id, *chunk)):
            info[r["unique_id"]] = (r["match_count"], r["new_match_count"])
    conn.close()
    out = []
    for u in users:
        uid = norm(u.get("uniqueId"))
        u = dict(u)
        u["isTarget"] = uid in tmap
        u["matchCount"], u["newMatchCount"] = info.get(uid, (0, 0))
        out.append(u)
    return out


def _query(sql, args=()):
    conn = get_db()
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return rows


def profile_meta(owner_id, uid):
    uid = norm(uid)
    conn = get_db()
    t = conn.execute("SELECT 1 FROM targets WHERE owner_id=? AND unique_id=?", (owner_id, uid)).fetchone()
    k = conn.execute("""SELECT match_count, new_match_count, checked_following, checked_followers
                        FROM known_users WHERE owner_id=? AND unique_id=?""", (owner_id, uid)).fetchone()
    conn.close()
    return {
        "isTarget": bool(t),
        "inBase": bool(k),
        "matchCount": k["match_count"] if k else 0,
        "newMatchCount": k["new_match_count"] if k else 0,
        "checkedFollowing": bool(k["checked_following"]) if k else False,
        "checkedFollowers": bool(k["checked_followers"]) if k else False,
    }


# ---------------------------------------------------------------- targets
def add_target(owner_id, username):
    uid = norm(username)
    if not re.fullmatch(r"[a-z0-9._]{1,64}", uid):
        return None, "Некорректный username (латиница, цифры, точка, _)"

    profile, perr = None, None
    tt, err = get_tt(owner_id)
    if err:
        perr = err
    else:
        try:
            ud = tt.user_by_name(uid)
            u, st = ud["user"], ud["stats"]
            profile = {
                "id": str(u.get("id") or ""),
                "uniqueId": uid,
                "nickname": u.get("nickname") or "",
                "signature": u.get("signature") or "",
                "avatarUrl": u.get("avatarLarger") or u.get("avatarMedium") or "",
                "verified": u.get("verified", False),
                "followerCount": st.get("followerCount", 0),
                "followingCount": st.get("followingCount", 0),
            }
        except Exception as e:
            perr = str(e)

    conn = get_db()
    now = time.time()
    p = profile or {}
    try:
        conn.execute("""
            INSERT INTO targets (owner_id, unique_id, tt_id, nickname, avatar_url, signature,
                                 verified, follower_count, following_count, status, added_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(owner_id, unique_id) DO UPDATE SET
                tt_id          = COALESCE(NULLIF(excluded.tt_id,''), targets.tt_id),
                nickname       = COALESCE(NULLIF(excluded.nickname,''), targets.nickname),
                avatar_url     = COALESCE(NULLIF(excluded.avatar_url,''), targets.avatar_url),
                signature      = COALESCE(NULLIF(excluded.signature,''), targets.signature),
                verified       = MAX(targets.verified, excluded.verified),
                follower_count = COALESCE(excluded.follower_count, targets.follower_count),
                following_count= COALESCE(excluded.following_count, targets.following_count),
                status         = excluded.status,
                updated_at     = excluded.updated_at
        """, (owner_id, uid, p.get("id", ""), p.get("nickname", ""), p.get("avatarUrl", ""),
              p.get("signature", ""), 1 if p.get("verified") else 0,
              p.get("followerCount"), p.get("followingCount"),
              "ok" if profile else "error", now, now))
        if profile:
            _upsert_user(conn, owner_id, profile, now=now)

        # Совпадения по уже собранной базе: если цель встречалась в чьих-то списках.
        srcs = conn.execute("""SELECT source, list_type FROM user_sources
                               WHERE owner_id=? AND unique_id=?""", (owner_id, uid)).fetchall()
        for s in srcs:
            row = conn.execute("""SELECT id FROM matches
                                  WHERE owner_id=? AND known_user=? AND list_type=? AND target_unique_id=?""",
                               (owner_id, s["source"], s["list_type"], uid)).fetchone()
            if row:
                conn.execute("UPDATE matches SET last_seen=? WHERE id=?", (now, row["id"]))
            else:
                conn.execute("""INSERT INTO matches (owner_id, known_user, list_type, target_unique_id,
                                                     detected_at, last_seen, status)
                                VALUES (?,?,?,?,?,?, 'new')""",
                             (owner_id, s["source"], s["list_type"], uid, now, now))
            refresh_match_counts(conn, owner_id, s["source"])
        conn.commit()
    finally:
        conn.close()
    return {"profile": profile, "warning": perr}, None


def remove_target(owner_id, uid):
    uid = norm(uid)
    conn = get_db()
    affected = [r["known_user"] for r in conn.execute(
        "SELECT DISTINCT known_user FROM matches WHERE owner_id=? AND target_unique_id=?", (owner_id, uid))]
    conn.execute("DELETE FROM matches WHERE owner_id=? AND target_unique_id=?", (owner_id, uid))
    conn.execute("DELETE FROM targets WHERE owner_id=? AND unique_id=?", (owner_id, uid))
    for u in affected:
        refresh_match_counts(conn, owner_id, u)
    conn.commit()
    conn.close()
    return affected


# ---------------------------------------------------------------- scan engine
SCAN = {}
SCAN_LOCK = threading.Lock()


def scan_state(owner_id):
    st = SCAN.get(owner_id)
    if st is None:
        st = {
            "running": False, "kind": "both", "scope": "new",
            "total": 0, "done": 0, "found": 0, "errors": 0,
            "started_at": None, "finished_at": None,
            "current": [], "cancel": False, "log": [], "run_id": None, "trigger": None,
        }
        SCAN[owner_id] = st
    return st


def _scan_types(kind):
    return ["following", "followers"] if kind == "both" else [kind]


def _select_scan_users(conn, owner_id, scope, kind, limit):
    types = _scan_types(kind)
    if scope == "new":
        where = "(" + " OR ".join(f"checked_{t}=0" for t in types) + ")"
    elif scope == "stale":
        where = "(" + " AND ".join(f"checked_{t}=1" for t in types) + ")"
    else:
        where = "1=1"
    sql = f"""SELECT unique_id FROM known_users
              WHERE owner_id=? AND {where}
              ORDER BY (checked_following + checked_followers) ASC,
                       COALESCE(last_checked, 0) ASC,
                       match_count DESC
              LIMIT ?"""
    return [r["unique_id"] for r in conn.execute(sql, (owner_id, limit))]


def start_scan(owner_id, trigger="manual", users=None, kind=None, limit=None,
               max_pages=None, workers=None, scope=None):
    cfg = get_schedule(owner_id)
    kind = kind if kind in SCAN_KINDS else cfg["scan_kind"]
    if kind not in SCAN_KINDS:
        kind = "both"
    scope = scope if scope in SCAN_SCOPES else cfg["scan_scope"]
    if scope not in SCAN_SCOPES:
        scope = "new"
    try:
        limit = max(1, min(500, int(limit or cfg["scan_limit"])))
    except Exception:
        limit = 5
    try:
        max_pages = max(1, min(500, int(max_pages or cfg["scan_max_pages"])))
    except Exception:
        max_pages = 60
    try:
        workers = max(1, min(MAX_SCAN_WORKERS, int(workers or cfg["scan_workers"])))
    except Exception:
        workers = 1

    if not _query("SELECT 1 FROM targets WHERE owner_id=? LIMIT 1", (owner_id,)):
        return False, "Сначала добавьте хотя бы одну цель на вкладке «Целевые»."

    conn = get_db()
    try:
        if users is not None:
            uids, seen = [], set()
            for x in users:
                u = norm(x)
                if u and u not in seen:
                    seen.add(u)
                    uids.append(u)
        else:
            uids = _select_scan_users(conn, owner_id, scope, kind, limit)
        if not uids:
            return False, "Нет пользователей для проверки — загрузите списки или измените охват."

        with SCAN_LOCK:
            st = scan_state(owner_id)
            if st["running"]:
                return False, "Проверка уже идёт."
            cur = conn.execute("""INSERT INTO scan_runs (owner_id, mode, kind, started_at, status)
                                  VALUES (?,?,?,?, 'running')""",
                               (owner_id, trigger, kind, time.time()))
            run_id = cur.lastrowid
            conn.commit()
            st.update({
                "running": True, "kind": kind, "scope": scope,
                "total": len(uids), "done": 0, "found": 0, "errors": 0,
                "started_at": time.time(), "finished_at": None,
                "current": [], "cancel": False, "log": [], "run_id": run_id, "trigger": trigger,
            })
    finally:
        conn.close()

    t = threading.Thread(target=_run_scan, args=(owner_id, run_id, uids, kind, max_pages, workers), daemon=True)
    t.start()
    return True, f"Запущено: {len(uids)} польз., тип «{kind}»"


def _run_scan(owner_id, run_id, uids, kind, max_pages, workers):
    st = scan_state(owner_id)
    types = _scan_types(kind)
    jobq = queue.Queue()
    for u in uids:
        jobq.put(u)

    def log(msg):
        with SCAN_LOCK:
            st["log"].append(msg)
            if len(st["log"]) > 300:
                del st["log"][:len(st["log"]) - 300]

    def worker():
        while True:
            with SCAN_LOCK:
                if st["cancel"]:
                    return
            try:
                uid = jobq.get_nowait()
            except queue.Empty:
                return
            with SCAN_LOCK:
                st["current"].append(uid)
            try:
                for lt in types:
                    with SCAN_LOCK:
                        if st["cancel"]:
                            break
                    try:
                        data = run_browser_list(owner_id, uid, lt, max_pages=max_pages)
                        users = [fmt_user(x) for x in data.get("users", [])]
                        found = store_list(owner_id, uid, lt, users, data.get("owner"))
                        with SCAN_LOCK:
                            st["found"] += len(found)
                        log(f"@{uid} · {lt}: {len(users)} чел., совпадений {len(found)}")
                    except Exception as e:
                        with SCAN_LOCK:
                            st["errors"] += 1
                        log(f"@{uid} · {lt}: ошибка — {e}")
                        conn = get_db()
                        conn.execute("UPDATE known_users SET last_error=? WHERE owner_id=? AND unique_id=?",
                                     (str(e)[:300], owner_id, uid))
                        conn.commit()
                        conn.close()
            finally:
                with SCAN_LOCK:
                    if uid in st["current"]:
                        st["current"].remove(uid)
                    st["done"] += 1

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    with SCAN_LOCK:
        cancelled = st["cancel"]
        st["running"] = False
        st["finished_at"] = time.time()
        st["current"] = []
        snapshot = {"done": st["done"], "found": st["found"], "errors": st["errors"],
                    "status": "cancelled" if cancelled else "done", "finished_at": st["finished_at"],
                    "log": list(st["log"])}
        st["cancel"] = False

    conn = get_db()
    conn.execute("""UPDATE scan_runs SET finished_at=?, processed=?, found=?, errors=?, status=?, log=?
                    WHERE id=?""",
                 (snapshot["finished_at"], snapshot["done"], snapshot["found"], snapshot["errors"],
                  snapshot["status"], "\n".join(snapshot["log"][-100:]), run_id))
    conn.commit()
    conn.close()
    set_config("scan_last_finished", str(time.time()), owner_id)


def scan_snapshot(owner_id):
    with SCAN_LOCK:
        st = dict(scan_state(owner_id))
        st["current"] = list(st["current"])
        st["log"] = list(st["log"])[-100:]
        st["schedule"] = get_schedule(owner_id)
    conn = get_db()
    runs = [dict(r) for r in conn.execute(
        "SELECT id, mode, kind, started_at, finished_at, processed, found, errors, status "
        "FROM scan_runs WHERE owner_id=? ORDER BY id DESC LIMIT 5", (owner_id,))]
    conn.close()
    st["runs"] = runs
    return st


def scheduler_loop():
    time.sleep(10)
    while True:
        try:
            conn = get_db()
            owners = [r["owner_id"] for r in conn.execute(
                "SELECT DISTINCT owner_id FROM config WHERE key='scan_enabled' AND value='1'")]
            conn.close()
            for oid in owners:
                try:
                    with SCAN_LOCK:
                        if scan_state(oid)["running"]:
                            continue
                    if not get_config("tt_sessionid", oid):
                        continue
                    interval = max(1, int(get_config("scan_interval_min", oid) or 180)) * 60
                    last = float(get_config("scan_last_finished", oid) or 0)
                    if time.time() - last >= interval:
                        ok, msg = start_scan(oid, trigger="schedule")
                        if not ok:
                            set_config("scan_last_finished", str(time.time()), oid)
                except Exception:
                    traceback.print_exc()
        except Exception:
            traceback.print_exc()
        time.sleep(10)


# ---------------------------------------------------------------- users/invites
def users_list(owner_id, q, filt, limit=500):
    conn = get_db()
    where, args = ["owner_id=?"], [owner_id]
    if q:
        where.append("(unique_id LIKE ? OR nickname LIKE ?)")
        args += [f"%{q.lower()}%", f"%{q}%"]
    if filt == "matches":
        where.append("match_count > 0")
    elif filt == "new":
        where.append("new_match_count > 0")
    elif filt == "unchecked":
        where.append("checked_following = 0 AND checked_followers = 0")
    elif filt == "checked":
        where.append("(checked_following = 1 OR checked_followers = 1)")
    sql = ("SELECT * FROM known_users WHERE " + " AND ".join(where) +
           " ORDER BY new_match_count DESC, match_count DESC, COALESCE(last_checked,0) DESC LIMIT ?")
    rows = [dict(r) for r in conn.execute(sql, (*args, limit))]
    targets = {r["unique_id"] for r in conn.execute("SELECT unique_id FROM targets WHERE owner_id=?", (owner_id,))}
    for r in rows:
        r["isTarget"] = r["unique_id"] in targets
    totals = {
        "all": conn.execute("SELECT COUNT(*) c FROM known_users WHERE owner_id=?", (owner_id,)).fetchone()["c"],
        "matches": conn.execute("SELECT COUNT(*) c FROM known_users WHERE owner_id=? AND match_count>0", (owner_id,)).fetchone()["c"],
        "new": conn.execute("SELECT COUNT(*) c FROM known_users WHERE owner_id=? AND new_match_count>0", (owner_id,)).fetchone()["c"],
        "checked": conn.execute("SELECT COUNT(*) c FROM known_users WHERE owner_id=? AND (checked_following=1 OR checked_followers=1)", (owner_id,)).fetchone()["c"],
    }
    # источники (в чьих списках встречался)
    if rows:
        ids = [r["unique_id"] for r in rows]
        src = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            for s in conn.execute(
                    f"SELECT unique_id, GROUP_CONCAT(DISTINCT source) src FROM user_sources "
                    f"WHERE owner_id=? AND unique_id IN ({marks}) GROUP BY unique_id",
                    (owner_id, *chunk)):
                src[s["unique_id"]] = (s["src"] or "").split(",")
        for r in rows:
            r["sources"] = src.get(r["unique_id"], [])[:5]
    conn.close()
    return rows, totals


def matches_list(owner_id, status=None, limit=200, user=None):
    conn = get_db()
    where, args = ["m.owner_id=?"], [owner_id]
    if status:
        where.append("m.status=?")
        args.append(status)
    if user:
        where.append("(m.known_user=? OR m.target_unique_id=?)")
        args += [user, user]
    rows = [dict(r) for r in conn.execute(f"""
        SELECT m.*, k.nickname AS user_nickname, k.avatar_url AS user_avatar,
               t.nickname AS target_nickname, t.avatar_url AS target_avatar
        FROM matches m
        LEFT JOIN known_users k ON k.owner_id=m.owner_id AND k.unique_id=m.known_user
        LEFT JOIN targets t ON t.owner_id=m.owner_id AND t.unique_id=m.target_unique_id
        WHERE {' AND '.join(where)}
        ORDER BY m.detected_at DESC LIMIT ?""", (*args, limit))]
    conn.close()
    return rows


def matches_summary(owner_id):
    conn = get_db()
    new = conn.execute("SELECT COUNT(*) c FROM matches WHERE owner_id=? AND status='new'", (owner_id,)).fetchone()["c"]
    total = conn.execute("SELECT COUNT(*) c FROM matches WHERE owner_id=?", (owner_id,)).fetchone()["c"]
    last = conn.execute("SELECT MAX(id) m FROM matches WHERE owner_id=?", (owner_id,)).fetchone()["m"] or 0
    conn.close()
    return {"new": new, "total": total, "last_id": last}


def ack_matches(owner_id):
    conn = get_db()
    users = [r["known_user"] for r in conn.execute(
        "SELECT DISTINCT known_user FROM matches WHERE owner_id=? AND status='new'", (owner_id,))]
    conn.execute("UPDATE matches SET status='seen' WHERE owner_id=? AND status='new'", (owner_id,))
    for u in users:
        refresh_match_counts(conn, owner_id, u)
    conn.commit()
    conn.close()


def create_invite(created_by, days, note):
    days = max(1, min(365, int(days or INVITE_DAYS_DEFAULT)))
    token = secrets.token_urlsafe(24)
    now = time.time()
    conn = get_db()
    conn.execute("INSERT INTO invites (token, created_by, created_at, expires_at, note) VALUES (?,?,?,?,?)",
                 (token, created_by, now, now + days * 86400, note or ""))
    conn.commit()
    conn.close()
    return token


def invite_info(token):
    if not token:
        return None
    conn = get_db()
    r = conn.execute("""SELECT i.*, u.username AS inviter FROM invites i
                        LEFT JOIN users u ON u.id=i.created_by WHERE i.token=?""", (token,)).fetchone()
    conn.close()
    if not r:
        return None
    d = dict(r)
    if d["used_at"]:
        d["status"] = "used"
    elif d["expires_at"] < time.time():
        d["status"] = "expired"
    else:
        d["status"] = "active"
    return d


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

    def _static(self, rel):
        base = os.path.realpath(os.path.join(APP_DIR, "static"))
        full = os.path.realpath(os.path.join(base, rel))
        if full != base and not full.startswith(base + os.sep):
            return self.send_error(403)
        try:
            with open(full, "rb") as f:
                data = f.read()
        except (FileNotFoundError, IsADirectoryError):
            return self.send_error(404)
        ext = os.path.splitext(full)[1].lower()
        ct = {
            ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".webp": "image/webp", ".gif": "image/gif", ".svg": "image/svg+xml",
            ".css": "text/css; charset=utf-8", ".js": "application/javascript; charset=utf-8",
            ".html": "text/html; charset=utf-8", ".ico": "image/x-icon",
        }.get(ext, "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=600")
        self.end_headers()
        self.wfile.write(data)

    def _cookie(self, name):
        for c in self.headers.get("Cookie", "").split(";"):
            c = c.strip()
            if c.startswith(name + "="):
                return c[len(name) + 1:]
        return None

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length)) if length else {}

    def _user(self):
        if not hasattr(self, "_cached_user"):
            self._cached_user = check_session(self._cookie("session"))
        return self._cached_user

    # --- GET ---
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)

        if path in ("/login", "/register"):
            return self._html("login.html" if path == "/login" else "register.html")
        if path == "/":
            if not self._user():
                return self._html("login.html")
            return self._html("index.html")
        if path == "/api/health":
            return self._json(200, {"ok": True})
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path == "/api/invite":
            info = invite_info(qs.get("token", [""])[0])
            if not info:
                return self._json(404, {"error": "Приглашение не найдено"})
            return self._json(200, {"status": info["status"], "note": info["note"],
                                    "inviter": info["inviter"]})

        if path.startswith("/api/") and path != "/api/login":
            if not self._user():
                return self._json(401, {"error": "Не авторизован"})

        try:
            self._route_api(path, qs)
        except Exception as e:
            traceback.print_exc()
            self._json(500, {"error": str(e)})

    def _route_api(self, path, qs):
        me = self._user()
        if not me and path not in ("/api/login",):
            return
        owner_id = me["id"] if me else 0

        # --- auth ---
        if path == "/api/login/check":
            return self._json(200, {"ok": True, "user": {"username": me["username"], "role": me["role"]}})

        if path == "/api/logout":
            token = self._cookie("session")
            if token:
                conn = get_db()
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                conn.commit()
                conn.close()
            return self._json(200, {"ok": True})

        # --- profile ---
        if path == "/api/user":
            username = norm(qs.get("username", [""])[0])
            if not username:
                return self._json(400, {"error": "Укажите username"})
            cached = get_cached_user(owner_id, username)
            if cached:
                return self._json(200, {**cached, **profile_meta(owner_id, username), "_cached": True})
            tt, err = get_tt(owner_id)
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
            cache_user(owner_id, username, data)
            conn = get_db()
            _upsert_user(conn, owner_id, data)
            conn.commit()
            conn.close()
            return self._json(200, {**data, **profile_meta(owner_id, username), "_cached": False})

        # --- following / followers ---
        if path in ("/api/following", "/api/followers"):
            username = norm(qs.get("username", [""])[0])
            if not username:
                return self._json(400, {"error": "Укажите username"})
            list_type = "following" if path == "/api/following" else "followers"
            cache_key = f"{list_type}:{username}"
            cached = get_cached_list(owner_id, cache_key)
            if cached:
                users = annotate_users(owner_id, cached["users"])
                return self._json(200, {
                    **cached, "users": users,
                    "matched": [u for u in users if u["isTarget"]],
                    "_cached": True,
                })
            data = run_browser_list(owner_id, username, list_type)
            users = [fmt_user(u) for u in data.get("users", [])]
            store_list(owner_id, username, list_type, users, data.get("owner"))
            cache_list(owner_id, cache_key, users)
            users = annotate_users(owner_id, users)
            return self._json(200, {
                "count": len(users),
                "reportedTotal": data.get("reportedTotal"),
                "hasMore": data.get("hasMore"),
                "users": users,
                "matched": [u for u in users if u["isTarget"]],
            })

        # --- compare ---
        if path == "/api/compare":
            a = norm(qs.get("a", [""])[0])
            b = norm(qs.get("b", [""])[0])
            if not a or not b:
                return self._json(400, {"error": "Укажите двух пользователей"})

            def following_ids(name):
                key = f"following:{name}"
                cached = get_cached_list(owner_id, key)
                if cached:
                    return {str(u.get("id")) for u in cached["users"]}
                data = run_browser_list(owner_id, name, "following")
                users = [fmt_user(u) for u in data.get("users", [])]
                store_list(owner_id, name, "following", users, data.get("owner"))
                cache_list(owner_id, key, users)
                return {str(u.get("id")) for u in users}

            ids_a = following_ids(a)
            ids_b = following_ids(b)
            return self._json(200, {
                "userA": a, "userB": b,
                "countA": len(ids_a), "countB": len(ids_b),
                "commonCount": len(ids_a & ids_b),
                "onlyACount": len(ids_a - ids_b), "onlyBCount": len(ids_b - ids_a),
            })

        # --- config / stats ---
        if path == "/api/config":
            sid = get_config("tt_sessionid", owner_id) or ""
            return self._json(200, {
                "has_sessionid": bool(sid),
                "sessionid_preview": (sid[:8] + "...") if sid else "",
                "has_ttwid": bool(get_config("tt_ttwid", owner_id) or ""),
                "user": {"username": me["username"], "role": me["role"]},
            })

        if path == "/api/session/test":
            tt, err = get_tt(owner_id)
            if err:
                return self._json(400, {"error": err})
            try:
                d = tt.account_info()
            except Exception as e:
                return self._json(502, {"error": f"TikTok не ответил: {e}"})
            if not d.get("user_id_str"):
                return self._json(400, {"error": "Сессия недействительна или истекла"})
            return self._json(200, {
                "ok": True,
                "username": d.get("screen_name") or "",
                "user_id": d.get("user_id_str"),
                "avatar": d.get("avatar_url") or "",
            })

        if path == "/api/stats":
            conn = get_db()
            u = conn.execute("SELECT COUNT(*) c FROM cached_users WHERE owner_id=?", (owner_id,)).fetchone()["c"]
            l = conn.execute("SELECT COUNT(*) c FROM cached_lists WHERE owner_id=?", (owner_id,)).fetchone()["c"]
            k = conn.execute("SELECT COUNT(*) c FROM known_users WHERE owner_id=?", (owner_id,)).fetchone()["c"]
            t = conn.execute("SELECT COUNT(*) c FROM targets WHERE owner_id=?", (owner_id,)).fetchone()["c"]
            m = conn.execute("SELECT COUNT(*) c FROM matches WHERE owner_id=?", (owner_id,)).fetchone()["c"]
            conn.close()
            return self._json(200, {"cachedUsers": u, "cachedLists": l, "knownUsers": k,
                                    "targets": t, "matches": m})

        # --- targets ---
        if path == "/api/targets":
            rows = [dict(r) for r in _query("""
                SELECT t.*,
                       (SELECT COUNT(*) FROM matches m
                        WHERE m.owner_id=t.owner_id AND m.target_unique_id=t.unique_id) AS match_count,
                       (SELECT COUNT(*) FROM known_users k
                        WHERE k.owner_id=t.owner_id AND k.unique_id=t.unique_id) AS in_base
                FROM targets t WHERE t.owner_id=? ORDER BY t.added_at DESC""", (owner_id,))]
            return self._json(200, {"targets": rows})

        # --- users ---
        if path == "/api/users":
            q = qs.get("q", [""])[0].strip()
            filt = qs.get("filter", ["all"])[0]
            rows, totals = users_list(owner_id, q, filt)
            return self._json(200, {"users": rows, "totals": totals})

        # --- matches ---
        if path == "/api/matches":
            status = qs.get("status", [""])[0] or None
            user = norm(qs.get("user", [""])[0]) or None
            try:
                limit = max(1, min(500, int(qs.get("limit", ["200"])[0])))
            except Exception:
                limit = 200
            return self._json(200, {"matches": matches_list(owner_id, status, limit, user),
                                    "summary": matches_summary(owner_id)})
        if path == "/api/matches/summary":
            return self._json(200, matches_summary(owner_id))

        # --- scan ---
        if path == "/api/scan/status":
            return self._json(200, scan_snapshot(owner_id))
        if path == "/api/schedule":
            return self._json(200, get_schedule(owner_id))

        # --- invites (admin) ---
        if path == "/api/invites":
            if me["role"] != "admin":
                return self._json(403, {"error": "Только для администратора"})
            conn = get_db()
            rows = []
            now = time.time()
            for r in conn.execute("""SELECT i.*, u.username AS inviter
                                     FROM invites i LEFT JOIN users u ON u.id=i.created_by
                                     ORDER BY i.created_at DESC LIMIT 200"""):
                d = dict(r)
                d["status"] = "used" if d["used_at"] else ("expired" if d["expires_at"] < now else "active")
                rows.append(d)
            users_rows = [dict(r) for r in conn.execute("""
                SELECT u.id, u.username, u.role, u.created_at,
                    (SELECT COUNT(*) FROM targets t WHERE t.owner_id=u.id) AS targets,
                    (SELECT COUNT(*) FROM known_users k WHERE k.owner_id=u.id) AS known,
                    (SELECT COUNT(*) FROM matches m WHERE m.owner_id=u.id) AS matches
                FROM users u ORDER BY u.id""")]
            conn.close()
            return self._json(200, {"invites": rows, "users": users_rows})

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
            username = norm(body.get("username", ""))
            pw = body.get("password", "")
            conn = get_db()
            row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            conn.close()
            if row and row["pw_hash"] == hashlib.sha256(pw.encode()).hexdigest():
                token = create_session(row["id"])
                return self._json(200, {"ok": True, "token": token,
                                        "user": {"username": row["username"], "role": row["role"]}})
            return self._json(401, {"error": "Неверный логин или пароль"})

        if path == "/api/register":
            token = body.get("token", "")
            username = norm(body.get("username", ""))
            pw = body.get("password", "")
            info = invite_info(token)
            if not info or info["status"] != "active":
                return self._json(400, {"error": "Приглашение недействительно или истекло"})
            if not re.fullmatch(r"[a-z0-9_.-]{3,32}", username):
                return self._json(400, {"error": "Логин: 3–32 символа, латиница/цифры/._-"})
            if len(pw) < 6:
                return self._json(400, {"error": "Пароль минимум 6 символов"})
            conn = get_db()
            try:
                if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                    return self._json(400, {"error": "Такой логин уже занят"})
                cur = conn.execute("INSERT INTO users (username, pw_hash, role, created_at) VALUES (?,?, 'user', ?)",
                                   (username, hashlib.sha256(pw.encode()).hexdigest(), time.time()))
                uid = cur.lastrowid
                conn.execute("UPDATE invites SET used_at=?, used_by=? WHERE token=?",
                             (time.time(), uid, token))
                conn.commit()
            finally:
                conn.close()
            session = create_session(uid)
            return self._json(200, {"ok": True, "token": session, "user": {"username": username, "role": "user"}})

        me = self._user()
        if not me:
            return self._json(401, {"error": "Не авторизован"})
        owner_id = me["id"]

        if path == "/api/config":
            if "tt_sessionid" in body:
                set_config("tt_sessionid", (body["tt_sessionid"] or "").strip(), owner_id)
            if "tt_ttwid" in body:
                set_config("tt_ttwid", (body["tt_ttwid"] or "").strip(), owner_id)
            return self._json(200, {"ok": True})

        if path == "/api/cache/clear":
            conn = get_db()
            conn.execute("DELETE FROM cached_users WHERE owner_id=?", (owner_id,))
            conn.execute("DELETE FROM cached_lists WHERE owner_id=?", (owner_id,))
            conn.commit()
            conn.close()
            return self._json(200, {"ok": True})

        # --- targets ---
        if path == "/api/targets":
            username = body.get("username", "")
            res, err = add_target(owner_id, username)
            if err:
                return self._json(400, {"error": err})
            out = {"ok": True}
            if res.get("warning"):
                out["warning"] = f"Профиль не загрузился: {res['warning']}"
            return self._json(200, out)

        if path == "/api/targets/remove":
            remove_target(owner_id, body.get("unique_id", ""))
            return self._json(200, {"ok": True})

        if path == "/api/targets/refresh":
            res, err = add_target(owner_id, body.get("unique_id", ""))
            if err:
                return self._json(400, {"error": err})
            return self._json(200, {"ok": True, "warning": res.get("warning")})

        # --- scan control ---
        if path == "/api/users/scan":
            uid = body.get("unique_id", "")
            kind = body.get("kind", "both")
            ok, msg = start_scan(owner_id, trigger="single", users=[uid], kind=kind)
            return self._json(200 if ok else 400, {"ok": ok, "message": msg})

        if path == "/api/scan/run":
            ok, msg = start_scan(owner_id, trigger="manual",
                                 kind=body.get("kind"), limit=body.get("limit"),
                                 max_pages=body.get("max_pages"), workers=body.get("workers"),
                                 scope=body.get("scope"))
            return self._json(200 if ok else 400, {"ok": ok, "message": msg})

        if path == "/api/scan/cancel":
            with SCAN_LOCK:
                scan_state(owner_id)["cancel"] = True
            return self._json(200, {"ok": True})

        if path == "/api/schedule":
            for k in SCHED_DEFAULTS:
                if k in body and body[k] is not None:
                    set_config(k, str(body[k]), owner_id)
            return self._json(200, {"ok": True, "schedule": get_schedule(owner_id)})

        if path == "/api/matches/ack":
            ack_matches(owner_id)
            return self._json(200, {"ok": True})

        # --- invites (admin) ---
        if path == "/api/invites":
            if me["role"] != "admin":
                return self._json(403, {"error": "Только для администратора"})
            token = create_invite(owner_id, body.get("days", INVITE_DAYS_DEFAULT), body.get("note", ""))
            return self._json(200, {"ok": True, "token": token})

        if path == "/api/invites/revoke":
            if me["role"] != "admin":
                return self._json(403, {"error": "Только для администратора"})
            conn = get_db()
            conn.execute("DELETE FROM invites WHERE token=? AND used_at IS NULL", (body.get("token", ""),))
            conn.commit()
            conn.close()
            return self._json(200, {"ok": True})

        self.send_error(404)

    def log_message(self, format, *args):
        pass  # тихо


# ---------------------------------------------------------------- main
if __name__ == "__main__":
    init_db()
    print(f"TikTok Explorer: http://localhost:{PORT}")
    print(f"Логин: {ADMIN_USER}")
    threading.Thread(target=scheduler_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
