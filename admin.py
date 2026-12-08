#!/usr/bin/env python3
"""Backend ya website ya hadithi. Inatumia Python tu (hakuna pip)."""
import base64, hashlib, hmac, json, os, re, secrets, sqlite3, sys, time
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

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", CSP)
        if self.path.startswith("/api/") or self.is_admin_page():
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
            rows, _ = query("SELECT id,title,category,layout,created,kind,status,views,likes,"
                            "length(cover)>0 AS has_cover,substr(content,1,141) AS content FROM stories ORDER BY id DESC")
            return self.send(200, rows)
        sid = self.story_id()
        if sid is not None:
            rows, _ = query("SELECT * FROM stories WHERE id=?", (sid,))
            if rows:
                s = rows[0]
                s["chapters"] = json.loads(s["chapters"] or "null") or [
                    {"title": "", "text": s["content"], "images": []}]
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
        except (ValueError, KeyError, TypeError, AttributeError):
            return self.send(400, {"error": "Data si sahihi, sura ni tupu au picha ni kubwa mno"})
        if not title or not 0 < len(chapters) <= 100:
            return self.send(400, {"error": "Weka kichwa na angalau sura moja"})
        vals = (title, category, summary or chapters[0]["text"], layout, json.dumps(chapters),
                summary, cover, kind, status)
        if sid is None:
            query("INSERT INTO stories(title,category,content,layout,chapters,summary,cover,kind,status,created) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?)", (*vals, int(time.time())))
        elif not query("UPDATE stories SET title=?,category=?,content=?,layout=?,chapters=?,"
                       "summary=?,cover=?,kind=?,status=? WHERE id=?", (*vals, sid))[1]:
            return self.send(404, {"error": "Hadithi haipo"})
        self.send(200, {"ok": True})

    def do_POST(self):
        if m := re.fullmatch(r"/api/upload/(mp3|m4a|ogg)", self.path):
            return self.upload(m[1])
        if m := re.fullmatch(r"/api/stories/(\d{1,12})/(view|like)", self.path):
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
        if self.path == "/api/stories":
            query("DELETE FROM stories")
            return self.send(200, {"ok": True})
        sid = self.story_id()
        if sid is None or not query("DELETE FROM stories WHERE id=?", (sid,))[1]:
            return self.send(404, {"error": "Hadithi haipo"})
        self.send(200, {"ok": True})

if __name__ == "__main__":
    if sys.argv[1:] == ["hash"]:
        print(make_hash(sys.stdin.readline().rstrip("\n")[:200]))  # sawa na kikomo cha login
        sys.exit()
    query("""CREATE TABLE IF NOT EXISTS stories(id INTEGER PRIMARY KEY AUTOINCREMENT,
             title TEXT, category TEXT, content TEXT, created INTEGER)""")
    have = {r["name"] for r in query("PRAGMA table_info(stories)")[0]}
    for col in ("layout TEXT", "chapters TEXT", "summary TEXT", "cover TEXT", "kind TEXT",
                "status TEXT", "views INTEGER DEFAULT 0", "likes INTEGER DEFAULT 0"):
        if col.split()[0] not in have:  # database ya zamani inaongezewa columns
            query(f"ALTER TABLE stories ADD COLUMN {col}")
    os.makedirs(AUDIO, exist_ok=True)
    cleanup()
    print(f"Website iko kwenye port {PORT}; admin " + ("imewashwa" if ADMIN else "IMEZIMWA (STORY_ADMIN haijawekwa)"))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
