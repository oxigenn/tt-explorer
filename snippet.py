#!/usr/bin/env python3
"""
tt_unofficial.py — неофициальный клиент TikTok веб-API.

Что умеет:
  * профиль любого пользователя (подписчики/подписки — ЦИФРЫ, secUid, видео)
  * СПИСОК подписок (following) ЛЮБОГО пользователя
  * СПИСОК подписчиков (followers) ЛЮБОГО пользователя

Как получить sessionid cookie:
  1. Зайдите с браузера на tiktok.com (лучше с отдельного/запасного аккаунта!)
  2. F12 -> Application -> Cookies -> https://www.tiktok.com
  3. Скопируйте значение cookie "sessionid" (и если есть "sid_guard", "ttwid")

Запуск:
  export TT_SESSIONID="..."
  export TT_UA="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ..."
  python tt_unofficial.py user @drakee            # профиль + счётчики
  python tt_unofficial.py following @drakee       # на кого подписан
  python tt_unofficial.py followers @drakee       # кто подписан
  python tt_unofficial.py compare @a @b           # общие подписки двух аккаунтов

ВАЖНО: это нарушение ToS TikTok. Используйте трезвые паузы, не долбите
тысячи запросов, не светьте основным аккаунтом — его могут забанить.
Алгоритм X-Bogus со временем меняется; если всё внезапно отвечает
пустотой/403 — обновите функцию x_bogus из свежей реверс-разработки.
"""
import base64, functools, hashlib, json, os, re, sys, time
import urllib.parse as up

import requests

# ---------------------------------------------------------------- X-Bogus
_SHORT = "Dkdpgh4ZKsQB80/Mfvw36XI1R25-WUAlEi7NLboqYTOPuzmFjJnryx9HVGcaStCe="
_UA_KEY = "\x00\x01\x0e"

def _rc4(key: bytes, data: bytes) -> bytes:
    d = list(range(256)); c = 0
    for i in range(256):
        c = (c + d[i] + key[i % len(key)]) % 256
        d[i], d[c] = d[c], d[i]
    t = c = 0; out = bytearray(len(data))
    for i, b in enumerate(data):
        t = (t + 1) % 256
        c = (c + d[t]) % 256
        d[t], d[c] = d[c], d[t]
        out[i] = b ^ d[(d[t] + d[c]) % 256]
    return bytes(out)

def _arr2(payload: str, ua: str) -> list:
    p = list(hashlib.md5(hashlib.md5(payload.encode()).digest()).digest())
    u = list(hashlib.md5(base64.b64encode(_rc4(_UA_KEY.encode("latin-1"), ua.encode()))).digest())
    ts = int(time.time())
    a = [64, 0, 1, 14, p[14], p[15], p[14], p[15], u[14], u[15],
         (ts >> 24) & 255, (ts >> 16) & 255, (ts >> 8) & 255, ts & 255,
         88, 194, 176, 26]
    a.append(functools.reduce(lambda x, y: x ^ y, a))
    return a[::2] + a[1::2]

def x_bogus(url: str, ua: str) -> str:
    query = up.urlparse(url).query
    a = _arr2(query, ua)
    order = [0, 10, 1, 11, 2, 12, 3, 13, 4, 14, 5, 15, 6, 16, 7, 17, 8, 18, 9]
    garbled = [2, 255] + list(_rc4(b"\xff", "".join(chr(i) for i in [a[k] for k in order]).encode()))
    ret = ""
    for i in range(0, 21, 3):
        n = (garbled[i] << 16) | (garbled[i + 1] << 8) | garbled[i + 2]
        for j in range(18, -1, -6):
            ret += _SHORT[(n >> j) & 63]
    return ret

# ---------------------------------------------------------------- session
UA = os.environ.get("TT_UA", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
     "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

def make_session(sessionid: str, ttwid: str = "") -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Referer": "https://www.tiktok.com/",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin",
    })
    s.cookies.set("sessionid", sessionid, domain=".tiktok.com")
    if ttwid:
        s.cookies.set("ttwid", ttwid, domain=".tiktok.com")
    return s

class TT:
    def __init__(self, sessionid, ttwid="", pause=1.5):
        self.s = make_session(sessionid, ttwid)
        self.pause = pause
        self._uid_cache = {}

    # --- базовый подписанный GET ---
    def api(self, path, params):
        url = "https://www.tiktok.com" + path + "?" + up.urlencode(params)
        url += "&X-Bogus=" + x_bogus(url, UA)
        r = self.s.get(url, timeout=30)
        r.raise_for_status()
        time.sleep(self.pause)
        return r.json()

    # --- текущий аккаунт по cookie (проверка, что сессия жива) ---
    def account_info(self):
        r = self.s.get("https://www.tiktok.com/passport/web/account/info/?aid=1988", timeout=20)
        r.raise_for_status()
        return r.json().get("data") or {}

    # --- профиль по @username: берём из HTML страницы (без подписи) ---
    def user_by_name(self, username):
        username = username.lstrip("@")
        r = self.s.get(f"https://www.tiktok.com/@{username}", timeout=30)
        time.sleep(self.pause)
        m = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', r.text, re.S)
        if not m:
            raise RuntimeError("Не нашёл данные профиля — аккаунт приватный/не существует или TikTok поменял вёрстку")
        data = json.loads(m.group(1))
        ud = data["__DEFAULT_SCOPE__"]["webapp.user-detail"]["userInfo"]
        status = ud.get("statusCode", 0)
        if status != 0:
            raise RuntimeError(f"TikTok: {status} — приватный или удалённый аккаунт")
        u = ud.get("user", {})
        if not u:
            raise RuntimeError("TikTok не вернул данные пользователя")
        self._uid_cache[u["id"]] = u
        return ud

    def user_id(self, username):
        return self.user_by_name(username)["user"]["id"]

    # --- список подписок / подписчиков с пагинацией ---
    def _list(self, username, endpoint):
        uid = self.user_id(username)
        items, cursor = [], 0
        while True:
            body = self.api(endpoint, {"user_id": uid, "count": 20, "cursor": cursor})
            batch = body.get("followings") or body.get("followers") or []
            items += batch
            if not body.get("hasMore") or not batch:
                return items
            cursor = body.get("cursor", 0)
            # маленький backoff, чтобы не ловить 403
            time.sleep(self.pause)

    def following(self, username):
        """На кого подписан этот аккаунт."""
        return self._list(username, "/api/user/following/")

    def followers(self, username):
        """Кто подписан на этот аккаунт."""
        return self._list(username, "/api/user/followers/")

    def following_ids(self, username):
        return {str(u["id"]) for u in self.following(username)}

# ---------------------------------------------------------------- формат вывода
def fmt(u):
    return f"{u.get('nickname',''):<30} @{u.get('uniqueId',''):<20} id={u.get('id','')}"

# ---------------------------------------------------------------- CLI
def main():
    sid = os.environ.get("TT_SESSIONID")
    if not sid or len(sys.argv) < 2:
        sys.exit("Задайте TT_SESSIONID. Команды: user | following | followers | compare")
    tt = TT(sid, os.environ.get("TT_TTWID", ""))
    cmd, args = sys.argv[1], sys.argv[2:]

    if cmd == "user":
        ud = tt.user_by_name(args[0])
        u, st = ud["user"], ud["stats"]
        print(fmt(u))
        print(f"  подписчики: {st['followerCount']} | подписки: {st['followingCount']} | "
              f"видео: {st['videoCount']} | likes: {st['heartCount']}")
        print("  bio:", u.get("signature", ""))
    elif cmd in ("following", "followers"):
        fn = tt.following if cmd == "following" else tt.followers
        for u in fn(args[0]):
            print(fmt(u))
    elif cmd == "compare":
        if len(args) < 2: sys.exit("compare @user1 @user2")
        a, b = tt.following_ids(args[0]), tt.following_ids(args[1])
        print(f"{args[0]}: {len(a)} подписок, {args[1]}: {len(b)} подписок")
        print(f"Общих: {len(a & b)}")
        print("Только у", args[0], ":", len(a - b), "| только у", args[1], ":", len(b - a))
    else:
        sys.exit("Команды: user @name | following @name | followers @name | compare @a @b")

if __name__ == "__main__":
    main()