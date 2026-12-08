#!/usr/bin/env python3
"""Backend ya website ya hadithi. Inatumia Python tu (hakuna pip)."""
import base64, hashlib, hmac, json, os, re, secrets, sqlite3, sys, time
from http.cookies import SimpleCookie
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("STORY_DB", os.path.join(BASE, "story.db"))
PORT = int(os.environ.get("STORY_PORT", "8080"))
AUDIO = os.path.join(os.path.dirname(os.path.abspath(DB)), "audio")
TYPES = {"mp3": "audio/mpeg", "m4a": "audio/mp4", "ogg": "audio/ogg"}
AUDIO_NAME = r"[0-9a-f]{32}\.(mp3|m4a|ogg)"
SESSIONS = {}  # token -> muda wa kuisha
ADMIN = os.environ.get("STORY_ADMIN", "")  # njia ya siri ya admin, mfano a_3f9c...; tupu = admin imezimwa
USER = os.environ.get("STORY_USER", "admin") or "admin"  # username ya admin (menu.sh -> 13)
FAILS = {}  # ip -> [makosa, imefungwa hadi]
MAX_FAILS, LOCK_SECS = 5, 15 * 60
REGS = {}  # ip -> nyakati za usajili (kuzuia spam)
USERNAME = re.compile(r"[A-Za-z0-9_.-]{3,32}")
COOKIE, USER_DAYS = "ustk", 30
DEFAULTS = {"site_name": "Hadithi", "whatsapp": "", "guest_browse": "1", "free_credit": "1",
            "default_preview": "2", "vip_text": "Kuwa VIP kusoma hadithi zote bila kikomo. Wasiliana nasi kupata VIP.",
            "about": "", "terms": "", "privacy": ""}
AUDIO_OWNER = {}  # jina la audio -> (story id, access, preview, chapter index)

def settings():
    d = dict(DEFAULTS)
    d.update({r["k"]: r["v"] for r in query("SELECT k,v FROM settings")[0]})
    return d

def is_vip(u):
    return bool(u) and (u["vip_until"] or 0) > time.time()

def may_read(u, s, i):  # u = mtumiaji (dict) au None; s = hadithi (id,access,preview); i = namba ya sura
    if not u:
        return False
    if s["access"] != "vip":
        return True
    return is_vip(u) or i < (s["preview"] or 0) or u["free_story"] == s["id"]

def audio_owner(name):
    if name not in AUDIO_OWNER:
        for r in query("SELECT id,access,preview,chapters FROM stories WHERE chapters LIKE ?", ("%" + name + "%",))[0]:
            for i, c in enumerate(json.loads(r["chapters"] or "[]")):
                if c.get("audio") == name:
                    AUDIO_OWNER[name] = (r["id"], r["access"], r["preview"], i)
    return AUDIO_OWNER.get(name)

def make_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    d = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000)
    return f"{salt}:{d.hex()}"

def db():
    con = sqlite3.connect(DB, timeout=15)
    con.row_factory = sqlite3.Row
    return con

def query(sql, args=()):
    with closing(db()) as con, con:
        cur = con.execute(sql, args)
        return [dict(r) for r in cur.fetchall()], cur.rowcount

CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
       "font-src https://fonts.gstatic.com; img-src 'self' data: blob:; media-src 'self'; connect-src 'self'; "
       "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
IMAGE = re.compile(r"data:image/(jpeg|png|webp);base64,[A-Za-z0-9+/=]+")

def clean_chapter(c):
    title, text = str(c.get("title", "")).strip(), str(c.get("text", "")).strip()
    images = c.get("images", [])
    audio = str(c.get("audio", ""))
    if audio and not re.fullmatch(AUDIO_NAME, audio):
        raise ValueError
    if len(images) > 10 or not all(IMAGE.fullmatch(i) for i in images) or not (text or images or audio):
        raise ValueError
    return {"title": title, "text": text, "images": images, "audio": audio}

def cleanup():  # futa audio zisizotumika (za zaidi ya siku moja)
    used = " ".join(r["chapters"] or "" for r in query("SELECT chapters FROM stories")[0])
    for name in os.listdir(AUDIO):
        path = os.path.join(AUDIO, name)
        if name not in used and time.time() - os.path.getmtime(path) > 86400:
            os.remove(path)

class Handler(BaseHTTPRequestHandler):
    timeout = 120  # picha/audio kubwa kwenye simu zinaweza kuchelewa

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as e:  # usidondoshe muunganisho kimya (nginx inaonyesha 502)
            import traceback
            traceback.print_exc()
            self.close_connection = True
            try:
                self.send(500, {"error": "Kosa la server: " + type(e).__name__ + " " + str(e)[:150]})
            except Exception:
                pass

    def send(self, code, body, ctype="application/json; charset=utf-8", cookie=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", CSP)
        if self.path.startswith("/api/cover/") and code == 200:
            self.send_header("Cache-Control", "private, max-age=600")
        elif self.path.startswith("/api/") or self.is_admin_page():
            self.send_header("Cache-Control", "no-store")
        if self.is_admin_page():
            self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.end_headers()
        self.wfile.write(data)

    def is_admin_page(self):
        return bool(ADMIN) and self.path.split("?")[0].rstrip("/") == "/" + ADMIN

    def client_ip(self):  # nyuma ya nginx (127.0.0.1) tumia IP halisi ya mteja
        ip = self.client_address[0]
        if ip in ("127.0.0.1", "::1"):
            fwd = self.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
            return self.headers.get("X-Real-IP") or fwd or ip
        return ip

    def authed(self):
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else auth
        return SESSIONS.get(token, 0) > time.time()

    def user(self):  # mteja aliyeingia (cookie) -> (id, username) au None
        try:
            tok = SimpleCookie(self.headers.get("Cookie", ""))[COOKIE].value
        except Exception:
            return None
        rows, _ = query("SELECT u.id,u.username,u.vip_until,u.free_story FROM sessions s JOIN users u ON u.id=s.user_id "
                        "WHERE s.token=? AND s.expires>?", (hashlib.sha256(tok.encode()).hexdigest(), int(time.time())))
        return rows[0] if rows else None

    def viewer(self):  # mteja aliyeingia AU admin
        return self.authed() or self.user() is not None

    def can_browse(self):  # orodha ya hadithi (bila maandishi ya sura)
        return self.viewer() or settings()["guest_browse"] == "1"

    def me_info(self, u):
        st = settings()
        return {"username": u["username"], "vip": is_vip(u), "vip_until": u["vip_until"] or 0,
                "free_story": u["free_story"] or 0,
                "free_available": st["free_credit"] == "1" and not u["free_story"]}

    def start_session(self, uid, code=200, extra=None):
        tok = secrets.token_urlsafe(32)
        query("INSERT INTO sessions(token,user_id,expires) VALUES(?,?,?)",
              (hashlib.sha256(tok.encode()).hexdigest(), uid, int(time.time()) + USER_DAYS * 86400))
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        cookie = f"{COOKIE}={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={USER_DAYS * 86400}{secure}"
        return self.send(code, {"ok": True, **(extra or {})}, cookie=cookie)

    def throttle(self, key):  # inarudisha ujumbe ikiwa IP imefungwa
        now = time.time()
        for k in [k for k, v in FAILS.items() if v[1] and v[1] < now]:
            del FAILS[k]
        tries, until = FAILS.get(key, [0, 0])
        if until > now:
            return f"Umejaribu mara nyingi. Subiri dakika {int((until - now) // 60) + 1}."

    def fail(self, key):
        tries, _ = FAILS.get(key, [0, 0])
        tries += 1
        FAILS[key] = [0, time.time() + LOCK_SECS] if tries >= MAX_FAILS else [tries, 0]
        time.sleep(2)

    def body(self, limit=10_000):
        n = int(self.headers.get("Content-Length", 0))
        if not 0 < n <= limit:
            raise ValueError
        raw = b""
        while len(raw) < n:
            chunk = self.rfile.read(min(65536, n - len(raw)))
            if not chunk:
                raise ValueError
            raw += chunk
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        return data

    def story_id(self):
        m = re.fullmatch(r"/api/stories/(\d{1,12})", self.path)
        return int(m[1]) if m else None

    def audio(self, name):
        if not self.authed():
            u, own = self.user(), audio_owner(name)
            if not u:
                return self.send(401, {"error": "Ingia kwanza"})
            if not own or not may_read(u, {"id": own[0], "access": own[1], "preview": own[2]}, own[3]):
                return self.send(402, {"error": "VIP inahitajika"})
        path = os.path.join(AUDIO, name)
        if not os.path.isfile(path):
            return self.send(404, {"error": "Haipatikani"})
        size = os.path.getsize(path)
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        start = int(m[1]) if m else 0
        end = min(int(m[2]), size - 1) if m and m[2] else size - 1
        if start > end:
            return self.send(416, {"error": "Range si sahihi"})
        self.send_response(206 if m else 200)
        self.send_header("Content-Type", TYPES[name.rsplit(".", 1)[1]])
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if m:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0 and (chunk := f.read(min(65536, left))):
                self.wfile.write(chunk)
                left -= len(chunk)

    def upload(self, ext):
        if not self.authed():
            return self.send(401, {"error": "Ingia kwanza"})
        try:
            size = int(self.headers.get("Content-Length", 0))
        except ValueError:
            size = 0
        if not 0 < size <= 24_000_000:
            self.close_connection = True
            return self.send(413 if size > 24_000_000 else 400, {"error": "Audio isizidi 24MB kwa sehemu"})
        os.makedirs(AUDIO, exist_ok=True)
        name = f"{secrets.token_hex(16)}.{ext}"
        path = os.path.join(AUDIO, name)
        with open(path, "wb") as f:
            while size > 0 and (chunk := self.rfile.read(min(65536, size))):
                f.write(chunk)
                size -= len(chunk)
        if size > 0:  # muunganisho ulikatika katikati: usiache faili nusu
            os.remove(path)
            return self.send(400, {"error": "Upload imekatika, jaribu tena"})
        self.send(200, {"name": name})

    def do_GET(self):
        if self.path == "/api/me":
            u = self.user()
            return self.send(200, self.me_info(u)) if u else self.send(401, {"error": "Ingia kwanza"})
        if self.path == "/api/site":  # wazi kwa wote: jina, mipangilio, takwimu
            st = settings()
            one = lambda sql: query(sql)[0][0]["n"] or 0
            return self.send(200, {
                "name": st["site_name"], "whatsapp": st["whatsapp"], "vip_text": st["vip_text"],
                "guest_browse": st["guest_browse"] == "1", "free_credit": st["free_credit"] == "1",
                "pages": {"kuhusu": st["about"], "masharti": st["terms"], "faragha": st["privacy"]},
                "stats": {"stories": one("SELECT COUNT(*) AS n FROM stories"),
                          "authors": one("SELECT COUNT(DISTINCT author) AS n FROM stories WHERE author<>''"),
                          "readers": one("SELECT COUNT(*) AS n FROM users"),
                          "chapters": one("SELECT SUM(nchap) AS n FROM stories")}})
        if self.path == "/api/library":
            u = self.user()
            if not u:
                return self.send(401, {"error": "Ingia kwanza"})
            return self.send(200, {
                "me": self.me_info(u),
                "saved": [r["story_id"] for r in query("SELECT story_id FROM bookmarks WHERE user_id=? ORDER BY rowid DESC", (u["id"],))[0]],
                "reading": query("SELECT story_id AS id, chapter, updated FROM progress WHERE user_id=? ORDER BY updated DESC", (u["id"],))[0]})
        if self.path.startswith(("/api/users", "/api/settings")):
            if not self.authed():
                return self.send(403, {"error": "Admin pekee"})
            if self.path == "/api/settings":
                return self.send(200, settings())
            return self.send(200, query("SELECT id,username,created,vip_until FROM users ORDER BY id DESC")[0])
        if self.path.startswith(("/api/cover/", "/api/stories")) and not self.can_browse():
            return self.send(401, {"error": "Ingia kwanza"})
        if m := re.fullmatch(r"/api/stories/(\d{1,12})/chapter/(\d{1,3})", self.path):
            u = self.user()
            if not (u or self.authed()):
                return self.send(401, {"error": "Ingia kwanza"})
            rows, _ = query("SELECT id,access,preview,chapters,content FROM stories WHERE id=?", (int(m[1]),))
            if not rows:
                return self.send(404, {"error": "Hadithi haipo"})
            st, n = rows[0], int(m[2])
            chs = json.loads(st["chapters"] or "null") or [{"title": "", "text": st["content"], "images": []}]
            if n >= len(chs):
                return self.send(404, {"error": "Sura haipo"})
            if not self.authed() and not may_read(u, st, n):
                return self.send(402, {"error": "VIP inahitajika", "locked": True,
                                       "free_available": self.me_info(u)["free_available"]})
            if u:
                query("INSERT OR REPLACE INTO progress(user_id,story_id,chapter,updated) VALUES(?,?,?,?)",
                      (u["id"], st["id"], n, int(time.time())))
            return self.send(200, {**chs[n], "index": n, "total": len(chs)})
        if m := re.fullmatch("/audio/(" + AUDIO_NAME + ")", self.path):
            return self.audio(m[1])
        if m := re.fullmatch(r"/api/cover/(\d{1,12})(\?.*)?", self.path):
            rows, _ = query("SELECT cover FROM stories WHERE id=?", (int(m[1]),))
            if rows and rows[0]["cover"]:
                try:
                    head, data = rows[0]["cover"].split(",", 1)
                    return self.send(200, base64.b64decode(data), head[5:].split(";")[0])
                except ValueError:
                    pass
        if self.path.split("?")[0] in ("/", "/story.html"):
            with open(os.path.join(BASE, "story.html"), "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        if self.is_admin_page():
            with open(os.path.join(BASE, "admin.html"), "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        if self.path == "/api/session":  # admin.html inaangalia kama token bado ni halali
            return self.send(200, {"ok": True}) if self.authed() else self.send(401, {"error": "Ingia kwanza"})
        if self.path == "/api/stories":
            rows, _ = query("SELECT id,title,category,author,tags,access,adult,pinned,layout,created,updated,kind,status,"
                            "views,likes,nchap,length(cover)>0 AS has_cover,substr(summary,1,220) AS summary "
                            "FROM stories ORDER BY id DESC")
            return self.send(200, rows)
        sid = self.story_id()
        if sid is not None:
            rows, _ = query("SELECT * FROM stories WHERE id=?", (sid,))
            if rows:
                s = rows[0]
                chs = json.loads(s["chapters"] or "null") or [{"title": "", "text": s["content"], "images": []}]
                if self.authed():  # admin: kila kitu (kwa kuhariri)
                    s["chapters"] = chs
                    return self.send(200, s)
                u = self.user()
                s["has_cover"] = bool(s.get("cover"))
                for k in ("content", "cover"):
                    s.pop(k, None)
                s["chapters"] = [{"title": c.get("title", ""), "locked": not may_read(u, s, i)} for i, c in enumerate(chs)]
                s["audio"] = any(c.get("audio") for c in chs)
                return self.send(200, s)
        self.send(404, {"error": "Haipatikani"})

    def save(self, sid=None):
        if not self.authed():
            return self.send(401, {"error": "Ingia kwanza"})
        try:
            d = self.body(15_000_000)
            title, category = (str(d.get(k, "")).strip() for k in ("title", "category"))
            layout = d.get("layout") if d.get("layout") in ("usiku", "kitabu", "picha") else "usiku"
            summary, cover = str(d.get("summary") or "").strip(), d.get("cover") or ""
            if cover and not IMAGE.fullmatch(cover):
                raise ValueError
            kind = "sauti" if d.get("kind") == "sauti" else "maandishi"
            status = "imekamilika" if d.get("status") == "imekamilika" else "inaendelea"
            chapters = [clean_chapter(c) for c in d["chapters"]]
            author = str(d.get("author") or "").strip()[:80]
            raw = d.get("tags") or []
            raw = raw.split(",") if isinstance(raw, str) else raw
            tags = ",".join(dict.fromkeys(str(t).strip()[:30] for t in raw if str(t).strip()))
            tags = ",".join(tags.split(",")[:8])
            access = "vip" if d.get("access") == "vip" else "bure"
            preview = max(0, min(int(d.get("preview", settings()["default_preview"])), 100))
            adult, pinned = int(bool(d.get("adult"))), int(bool(d.get("pinned")))
        except (ValueError, KeyError, TypeError, AttributeError):
            return self.send(400, {"error": "Data si sahihi, sura ni tupu au picha ni kubwa mno"})
        if not title or not 0 < len(chapters) <= 100:
            return self.send(400, {"error": "Weka kichwa na angalau sura moja"})
        now = int(time.time())
        vals = (title, category, summary or chapters[0]["text"], layout, json.dumps(chapters),
                summary, cover, kind, status, author, tags, access, preview, adult, pinned, len(chapters), now)
        if pinned:
            query("UPDATE stories SET pinned=0")
        if sid is None:
            query("INSERT INTO stories(title,category,content,layout,chapters,summary,cover,kind,status,"
                  "author,tags,access,preview,adult,pinned,nchap,updated,created) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (*vals, now))
        elif not query("UPDATE stories SET title=?,category=?,content=?,layout=?,chapters=?,"
                       "summary=?,cover=?,kind=?,status=?,author=?,tags=?,access=?,preview=?,adult=?,"
                       "pinned=?,nchap=?,updated=? WHERE id=?", (*vals, sid))[1]:
            return self.send(404, {"error": "Hadithi haipo"})
        AUDIO_OWNER.clear()
        self.send(200, {"ok": True})

    def do_POST(self):
        if m := re.fullmatch(r"/api/upload/(mp3|m4a|ogg)", self.path):
            return self.upload(m[1])
        if self.path in ("/api/register", "/api/user/login"):
            ip, reg = self.client_ip(), self.path == "/api/register"
            now = time.time()
            if reg:
                REGS[ip] = [t for t in REGS.get(ip, []) if t > now - 3600]
                if len(REGS[ip]) >= 10:
                    return self.send(429, {"error": "Akaunti nyingi mno kutoka kwenye mtandao huu. Jaribu baadae."})
            elif msg := self.throttle("u:" + ip):
                return self.send(429, {"error": msg})
            try:
                data = self.body()
                name, pw = str(data.get("username", "")).strip(), str(data.get("password", ""))[:200]
            except ValueError:
                return self.send(400, {"error": "Data si sahihi"})
            if reg:
                if not USERNAME.fullmatch(name):
                    return self.send(400, {"error": "Username: herufi/namba/_.- , 3 hadi 32"})
                if len(pw) < 6:
                    return self.send(400, {"error": "Password iwe na angalau herufi 6"})
                try:
                    uid = query("INSERT INTO users(username,pass,created) VALUES(?,?,?)",
                                (name, make_hash(pw), int(now)))[1] and query("SELECT id FROM users WHERE username=?", (name,))[0][0]["id"]
                except sqlite3.IntegrityError:
                    return self.send(409, {"error": "Username hiyo tayari imetumika"})
                REGS[ip].append(now)
                return self.start_session(uid, extra={"username": name})
            rows, _ = query("SELECT id,username,pass FROM users WHERE username=?", (name,))
            ok = False
            if rows:
                stored = rows[0]["pass"]
                ok = hmac.compare_digest(make_hash(pw, stored.split(":")[0]), stored)
            else:
                make_hash(pw)  # muda sawa ili usifichue kama username ipo
            if not ok:
                self.fail("u:" + ip)
                return self.send(401, {"error": "Username au password si sahihi"})
            FAILS.pop("u:" + ip, None)
            return self.start_session(rows[0]["id"], extra={"username": rows[0]["username"]})
        if self.path == "/api/user/logout":
            try:
                tok = SimpleCookie(self.headers.get("Cookie", ""))[COOKIE].value
                query("DELETE FROM sessions WHERE token=?", (hashlib.sha256(tok.encode()).hexdigest(),))
            except Exception:
                pass
            return self.send(200, {"ok": True}, cookie=f"{COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
        if m := re.fullmatch(r"/api/users/(\d{1,12})/password", self.path):
            if not self.authed():
                return self.send(401, {"error": "Ingia kwanza"})
            try:
                pw = str(self.body().get("password", ""))[:200]
            except ValueError:
                return self.send(400, {"error": "Data si sahihi"})
            if len(pw) < 6:
                return self.send(400, {"error": "Password iwe na angalau herufi 6"})
            if not query("UPDATE users SET pass=? WHERE id=?", (make_hash(pw), int(m[1])))[1]:
                return self.send(404, {"error": "Mtumiaji hayupo"})
            query("DELETE FROM sessions WHERE user_id=?", (int(m[1]),))
            return self.send(200, {"ok": True})
        if self.path == "/api/settings":
            if not self.authed():
                return self.send(401, {"error": "Ingia kwanza"})
            try:
                data = self.body(60_000)
            except ValueError:
                return self.send(400, {"error": "Data si sahihi"})
            for k, v in data.items():
                if k in DEFAULTS:
                    v = "1" if v is True else "0" if v is False else str(v)[:8000]
                    query("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)", (k, v))
            return self.send(200, settings())
        if m := re.fullmatch(r"/api/users/(\d{1,12})/vip", self.path):
            if not self.authed():
                return self.send(401, {"error": "Ingia kwanza"})
            try:
                days = int(self.body().get("days", 0))
            except (ValueError, TypeError):
                return self.send(400, {"error": "Data si sahihi"})
            rows, _ = query("SELECT vip_until FROM users WHERE id=?", (int(m[1]),))
            if not rows:
                return self.send(404, {"error": "Mtumiaji hayupo"})
            now = int(time.time())
            until = 0 if days <= 0 else max(now, rows[0]["vip_until"] or 0) + min(days, 3650) * 86400
            query("UPDATE users SET vip_until=? WHERE id=?", (until, int(m[1])))
            return self.send(200, {"vip_until": until})
        if m := re.fullmatch(r"/api/stories/(\d{1,12})/(save|free)", self.path):
            u = self.user()
            if not u:
                return self.send(401, {"error": "Ingia kwanza"})
            sid = int(m[1])
            rows, _ = query("SELECT access FROM stories WHERE id=?", (sid,))
            if not rows:
                return self.send(404, {"error": "Hadithi haipo"})
            if m[2] == "save":
                if query("DELETE FROM bookmarks WHERE user_id=? AND story_id=?", (u["id"], sid))[1]:
                    return self.send(200, {"saved": False})
                query("INSERT INTO bookmarks(user_id,story_id) VALUES(?,?)", (u["id"], sid))
                return self.send(200, {"saved": True})
            if settings()["free_credit"] != "1" or u["free_story"] or rows[0]["access"] != "vip":
                return self.send(400, {"error": "Huwezi kutumia hadithi ya bure tena"})
            query("UPDATE users SET free_story=? WHERE id=? AND free_story=0", (sid, u["id"]))
            return self.send(200, {"ok": True})
        if m := re.fullmatch(r"/api/stories/(\d{1,12})/(view|like)", self.path):
            if not self.viewer():
                return self.send(401, {"error": "Ingia kwanza"})
            col = m[2] + "s"
            query(f"UPDATE stories SET {col}=COALESCE({col},0)+1 WHERE id=?", (int(m[1]),))
            return self.send(200, {"ok": True})
        if self.path == "/api/login":
            ip, now = self.client_ip(), time.time()
            for k in [k for k, v in FAILS.items() if v[1] and v[1] < now]:  # futa zilizoisha muda
                del FAILS[k]
            tries, until = FAILS.get(ip, [0, 0])
            if until > now:
                return self.send(429, {"error": f"Umejaribu mara nyingi. Subiri dakika {int((until - now) // 60) + 1}."})
            try:
                data = self.body()
                username, password = str(data.get("username", "")).strip()[:64], str(data.get("password", ""))[:200]
            except ValueError:
                return self.send(400, {"error": "Data si sahihi"})
            stored = os.environ.get("STORY_HASH", "")
            salt = stored.split(":")[0]
            ok_pass = bool(stored) and hmac.compare_digest(make_hash(password, salt), stored)
            ok_user = hmac.compare_digest(username.encode(), USER.encode())
            if ok_pass and ok_user:
                FAILS.pop(ip, None)
                for t in [t for t, e in SESSIONS.items() if e < now]:
                    del SESSIONS[t]
                token = secrets.token_urlsafe(32)
                SESSIONS[token] = now + 8 * 3600
                return self.send(200, {"token": token})
            tries += 1
            FAILS[ip] = [0, now + LOCK_SECS] if tries >= MAX_FAILS else [tries, 0]
            time.sleep(2)
            return self.send(401, {"error": "Username au password si sahihi"})
        if self.path == "/api/stories":
            return self.save()
        if self.path == "/api/update":
            if not self.authed():
                return self.send(401, {"error": "Ingia kwanza"})
            # root (story-update.path) ndiye anayefanya update
            open(os.path.join(os.path.dirname(os.path.abspath(DB)), "update.request"), "w").close()
            return self.send(200, {"ok": True})
        self.send(404, {"error": "Haipatikani"})

    def do_PUT(self):
        sid = self.story_id()
        if sid is None:
            return self.send(404, {"error": "Haipatikani"})
        self.save(sid)

    def do_DELETE(self):
        if not self.authed():
            return self.send(401, {"error": "Ingia kwanza"})
        if m := re.fullmatch(r"/api/users/(\d{1,12})", self.path):
            query("DELETE FROM sessions WHERE user_id=?", (int(m[1]),))
            query("DELETE FROM bookmarks WHERE user_id=?", (int(m[1]),))
            query("DELETE FROM progress WHERE user_id=?", (int(m[1]),))
            if not query("DELETE FROM users WHERE id=?", (int(m[1]),))[1]:
                return self.send(404, {"error": "Mtumiaji hayupo"})
            return self.send(200, {"ok": True})
        if self.path == "/api/stories":
            query("DELETE FROM bookmarks"); query("DELETE FROM progress"); AUDIO_OWNER.clear()
            query("DELETE FROM stories")
            return self.send(200, {"ok": True})
        sid = self.story_id()
        if sid is not None:
            query("DELETE FROM bookmarks WHERE story_id=?", (sid,)); query("DELETE FROM progress WHERE story_id=?", (sid,))
            AUDIO_OWNER.clear()
        if sid is None or not query("DELETE FROM stories WHERE id=?", (sid,))[1]:
            return self.send(404, {"error": "Hadithi haipo"})
        self.send(200, {"ok": True})

if __name__ == "__main__":
    if sys.argv[1:] == ["hash"]:
        print(make_hash(sys.stdin.readline().rstrip("\n")[:200]))  # sawa na kikomo cha login
        sys.exit()
    query("""CREATE TABLE IF NOT EXISTS stories(id INTEGER PRIMARY KEY AUTOINCREMENT,
             title TEXT, category TEXT, content TEXT, created INTEGER)""")
    query("""CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,
             username TEXT UNIQUE COLLATE NOCASE, pass TEXT, created INTEGER)""")
    query("""CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER, expires INTEGER)""")
    query("""CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT)""")
    query("""CREATE TABLE IF NOT EXISTS bookmarks(user_id INTEGER, story_id INTEGER, PRIMARY KEY(user_id, story_id))""")
    query("""CREATE TABLE IF NOT EXISTS progress(user_id INTEGER, story_id INTEGER, chapter INTEGER, updated INTEGER,
             PRIMARY KEY(user_id, story_id))""")
    for col in ("vip_until INTEGER DEFAULT 0", "free_story INTEGER DEFAULT 0"):
        if col.split()[0] not in {r["name"] for r in query("PRAGMA table_info(users)")[0]}:
            query(f"ALTER TABLE users ADD COLUMN {col}")
    query("DELETE FROM sessions WHERE expires<?", (int(time.time()),))
    have = {r["name"] for r in query("PRAGMA table_info(stories)")[0]}
    for col in ("layout TEXT", "chapters TEXT", "summary TEXT", "cover TEXT", "kind TEXT",
                "status TEXT", "views INTEGER DEFAULT 0", "likes INTEGER DEFAULT 0",
                "author TEXT", "tags TEXT", "access TEXT", "preview INTEGER", "adult INTEGER DEFAULT 0",
                "pinned INTEGER DEFAULT 0", "updated INTEGER", "nchap INTEGER"):
        if col.split()[0] not in have:  # database ya zamani inaongezewa columns
            query(f"ALTER TABLE stories ADD COLUMN {col}")
    for r in query("SELECT id,chapters,created FROM stories WHERE nchap IS NULL")[0]:  # hadithi za zamani
        n = len(json.loads(r["chapters"] or "null") or [1])
        query("UPDATE stories SET nchap=?, updated=COALESCE(updated,?) WHERE id=?", (n, r["created"], r["id"]))
    os.makedirs(AUDIO, exist_ok=True)
    cleanup()
    print(f"Website iko kwenye port {PORT}; admin " + ("imewashwa" if ADMIN else "IMEZIMWA (STORY_ADMIN haijawekwa)"))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
