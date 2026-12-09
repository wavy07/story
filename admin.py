#!/usr/bin/env python3
"""Backend ya website ya hadithi. Inatumia Python tu (hakuna pip)."""
import base64, fcntl, hashlib, hmac, json, os, re, secrets, shutil, socket, sqlite3, ssl, sys, tarfile, tempfile, threading, time
import urllib.error, urllib.request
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
            "about": "", "terms": "", "privacy": "",
            "pay_api_url": "", "pay_api_key": "", "pay_site": "", "pay_live": "0"}
SECRET_KEYS = ("pay_api_secret", "pay_secret", "tg_token")  # hazionyeshwi tena kwa admin; tupu = acha iliyohifadhiwa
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

# ---------------- MALIPO (payment API): muundo ule ule wa visibleTech Store ----------------
# Settings (admin -> Malipo):  pay_api_url | pay_api_key | pay_api_secret | pay_secret | pay_live | pay_site
#   SonicPesa: URL https://api.sonicpesa.com  | key = X-API-KEY | api_secret = X-API-SECRET (pia inathibitisha webhook)
#   EasyPay:   URL https://api.easypay.co.tz  | key = epk_...   | api_secret = ep_sk_... | pay_secret = webhook signing secret | pay_live = 1 baada ya kupandishwa LIVE
#   PeterPay:  URL https://api.peterpay.link/api/v1 | key = pk_... | pay_secret = sk_... | pay_site = website iliyosajiliwa
# Webhook URL: https://DOMAIN/api/webhook/<webhook_secret>  (admin inaionyesha)
POLLED = {}  # token -> mara ya mwisho tuliuliza provider (kuzuia kuuliza kila sekunde)
BUYS = {}    # ip -> nyakati za maombi ya malipo
MSG_CFG = "Mipangilio ya malipo haijakamilika. Wasiliana nasi."

def webhook_secret():
    rows, _ = query("SELECT v FROM settings WHERE k='webhook_secret'")
    if rows and rows[0]["v"]:
        return rows[0]["v"]
    v = secrets.token_urlsafe(18)
    query("INSERT OR REPLACE INTO settings(k,v) VALUES('webhook_secret',?)", (v,))
    return v

def clean_plans(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except ValueError:
            raw = []
    out = []
    for i, p in enumerate(raw if isinstance(raw, list) else []):
        try:
            name, days, price = str(p.get("name", "")).strip()[:40], int(p.get("days")), int(float(p.get("price")))
        except (ValueError, TypeError, AttributeError):
            continue
        if name and 1 <= days <= 3650 and 500 <= price <= 3_000_000:
            out.append({"id": str(len(out) + 1), "name": name, "days": days, "price": price})
        if len(out) >= 12:
            break
    return out

def plans():
    return clean_plans(settings().get("vip_plans", "[]"))

def admin_settings():  # kwa admin: siri hazirudishwi, ni "zimewekwa / hazijawekwa" tu
    d = settings()
    for k in SECRET_KEYS:
        d[k + "_set"] = "1" if d.pop(k, "") else "0"
    d["webhook_secret"] = webhook_secret()
    d["vip_plans"] = plans()
    return d

def http_post(url, headers, body, timeout=25):
    """-> (http code, json dict, hali). code 0 = hatukupata jibu. hali: '' | 'timeout' | 'connect' (haikufika) | 'lost' (haijulikani)"""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as r:  # cheti DAIMA kinakaguliwa
            code, raw = r.status, r.read(300_000)
    except urllib.error.HTTPError as e:
        code, raw = e.code, e.read(300_000)
    except (socket.timeout, TimeoutError):
        return 0, {}, "timeout"
    except urllib.error.URLError as e:
        return 0, {}, "timeout" if isinstance(e.reason, (socket.timeout, TimeoutError)) else "connect"
    except Exception:
        return 0, {}, "lost"
    try:
        d = json.loads(raw)
    except ValueError:
        d = {}
    return code, d if isinstance(d, dict) else {}, ""

def pmap_put(prov, token):
    query("INSERT OR REPLACE INTO pmap(prov,token,created) VALUES(?,?,?)", (prov, token, int(time.time())))
    query("DELETE FROM pmap WHERE created<?", (int(time.time()) - 90 * 86400,))

def pmap_token(prov):
    rows, _ = query("SELECT token FROM pmap WHERE prov=?", (prov,))
    return rows[0]["token"] if rows else ""

def pmap_prov(token):
    rows, _ = query("SELECT prov FROM pmap WHERE token=?", (token,))
    return rows[0]["prov"] if rows else ""

def on(s, name):
    return name in (s.get("pay_api_url") or "").lower()

def ep_call(s, path, body, idem):
    base = s["pay_api_url"].rstrip("/")
    base = base if base.endswith("/v1") else base + "/v1"
    h = {"Content-Type": "application/json", "Accept": "application/json", "X-API-Key": s["pay_api_key"],
         "X-Secret-Key": s.get("pay_api_secret", ""), "X-Idempotency-Key": idem, "User-Agent": "Story-Site/1.0"}
    return http_post(base + path, h, body, 20)

def sp_call(s, path, body, timeout=20):
    base = s["pay_api_url"].rstrip("/")
    base = base if base.endswith("/api/v1") else base + "/api/v1"
    h = {"Content-Type": "application/json", "Accept": "application/json", "X-API-KEY": s["pay_api_key"],
         "X-API-SECRET": s.get("pay_api_secret", ""), "User-Agent": "Story-Site/1.0"}
    return http_post(base + path, h, body, timeout)

def pp_call(s, host, path, body, timeout=25):
    site = s.get("pay_site") or host.split(":")[0]
    h = {"X-API-KEY": s["pay_api_key"], "X-PeterPay-Site": site, "Content-Type": "application/json",
         "Accept": "application/json", "User-Agent": "PeterPay-Client/1.0"}
    return http_post(s["pay_api_url"].rstrip("/") + path, h, body, timeout)

def ep_request(s, token, o):
    if not s.get("pay_api_key") or not s.get("pay_api_secret") or not s.get("pay_secret"):
        print("EasyPay: weka public key, secret key NA webhook signing secret kwenye admin"); return MSG_CFG
    amt = int(o["price"])
    body = {"amount": str(amt), "currency": "TZS", "mode": "instant", "payerPhone": o["phone"], "payerName": "Customer",
            "description": o["package"][:200], "merchantReference": token, "metadata": {"orderId": token}}
    idem = ("st-order-" + token)[:100]  # oda ile ile haiwezi kukatwa mara mbili
    code, d, why = ep_call(s, "/payments", body, idem)
    if code >= 500:
        code, d, why = ep_call(s, "/payments", body, idem)  # 5xx: jaribu MARA MOJA tena na idempotency key ile ile
    err = str((d.get("errors") or {}).get("code", "")) if isinstance(d.get("errors"), dict) else ""
    if code == 201 and d.get("success") and (d.get("data") or {}).get("reference"):
        return None
    if why == "timeout" or (code == 409 and err == "IDEMPOTENCY_ERROR"):
        return None  # inaweza kuwa inaendelea: webhook itamalizia
    print("EasyPay imeshindwa:", code, json.dumps(d)[:300])
    if err == "CHANNEL_PAUSED":
        return "Mtandao huu wa malipo umesimama kwa muda. Jaribu tena baadaye."
    return {400: "Namba ya simu au kiasi si sahihi.", 401: "Mipangilio ya malipo si sahihi (API key). Wasiliana nasi.",
            403: "Malipo yamezuiwa (application haijawashwa au IP haijaruhusiwa). Wasiliana nasi.",
            429: "Maombi mengi sana. Jaribu tena baada ya dakika moja."}.get(code, "Imeshindikana kutuma ombi la malipo.")

def sp_request(s, token, o, host):
    if not s.get("pay_api_key") or not s.get("pay_api_secret"):
        print("SonicPesa: weka API key NA API secret kwenye admin"); return MSG_CFG
    hd = re.sub(r"[^a-z0-9.-]", "", host.lower())
    body = {"buyer_email": "customer@" + (hd if "." in hd else "example.com"), "buyer_name": "Customer",
            "buyer_phone": "255" + o["phone"][1:], "amount": int(o["price"]), "currency": "TZS"}
    code, d, why = sp_call(s, "/payment/create_order", body, 40)  # HaloPesa/M-Pesa zinaweza kuchukua sekunde 20-30
    if why == "connect":
        time.sleep(1.2); code, d, why = sp_call(s, "/payment/create_order", body, 40)  # tena TU kama ombi halikufika kabisa
    prov = str((d.get("data") or {}).get("order_id") or "") if isinstance(d.get("data"), dict) else ""
    if code in (200, 201) and d.get("status") == "success" and prov:
        pmap_put(prov, token); return None
    # JIBU LISILOJULIKANA (timeout / 5xx / OK bila id): USSD inaweza kuwa tayari iko kwenye simu na mteja akalipa.
    # Usifeli oda hapa: ibaki PENDING; webhook (phone+kiasi) au kitufe cha admin "Thibitisha" kitamalizia.
    if (code == 0 and why in ("timeout", "lost")) or code >= 500 or (code in (200, 201) and not prov):
        print("SonicPesa AMBIGUOUS:", code, why, json.dumps(d)[:200]); return None
    print("SonicPesa imeshindwa:", code, json.dumps(d)[:300])
    if code == 0:
        return "Imeshindikana kuwasiliana na mtoa huduma wa malipo. Jaribu tena."
    return {400: "Namba ya simu au kiasi si sahihi.", 401: "Mipangilio ya malipo si sahihi (API key). Wasiliana nasi.",
            403: "Malipo yamezuiwa (salio au ruhusa hazitoshi kwa akaunti ya malipo). Wasiliana nasi."}.get(code, "Imeshindikana kutuma ombi la malipo.")

def pay_request(s, token, o, host):
    """Inarudisha None ikiwa ombi limetumwa, au maandishi ya kosa kwa mteja."""
    if not s.get("pay_api_url"):
        return "Malipo hayajawekwa bado. Wasiliana nasi."
    if on(s, "easypay"):
        return ep_request(s, token, o)
    if on(s, "sonicpesa"):
        return sp_request(s, token, o, host)
    if on(s, "peterpay"):
        amt = int(o["price"])
        code, d, why = pp_call(s, host, "/create_order", {"amount": amt, "buyer_phone": "255" + o["phone"][1:], "buyer_name": "Customer", "order_id": token})
        if code in (200, 201) and str(d.get("status", "")).lower() == "success":
            return None
        if why == "timeout":
            return None  # docs: kwenye timeout usifeli oda
        print("PeterPay create_order imeshindwa:", code, json.dumps(d)[:300])
        return {401: "Mipangilio ya malipo si sahihi (API key). Wasiliana nasi.", 403: "Malipo yamezuiwa (IP/website haijaruhusiwa). Wasiliana nasi.",
                422: "Namba ya simu au kiasi si sahihi (kiwango cha chini 500/=)."}.get(code, "Imeshindikana kutuma ombi la malipo.")
    # provider mwingine (generic): webhook lazima isainiwe (pay_secret)
    cb = "https://" + host + "/api/webhook/" + webhook_secret()
    code, d, why = http_post(s["pay_api_url"], {"Content-Type": "application/json", "Authorization": "Bearer " + s["pay_api_key"]},
                             {"order_id": token, "amount": o["price"], "phone": o["phone"], "network": "", "callback_url": cb}, 20)
    return None if 200 <= code < 300 or why == "timeout" else "Imeshindikana kutuma ombi la malipo."

def pay_poll(s, host, token, price, timeout=25):
    """Uliza provider moja kwa moja (backup ya webhook iliyopotea): 'ok' = imelipwa kweli (kiasi kimekaguliwa), 'failed', au None = bado."""
    if time.time() - POLLED.get(token, 0) < 3:
        return None
    POLLED[token] = time.time()
    if len(POLLED) > 2000:
        POLLED.clear()
    if on(s, "sonicpesa"):
        prov = pmap_prov(token)
        if not prov:
            return None
        code, d, _ = sp_call(s, "/payment/order_status", {"order_id": prov}, timeout)
        x = d.get("data") if isinstance(d.get("data"), dict) else {}
        st = str(x.get("payment_status", "")).upper()
        if st == "SUCCESS" and float(x.get("amount") or 0) >= price and str(x.get("currency", "TZS")).upper() == "TZS":
            return "ok"
        return "failed" if st in ("CANCELLED", "CANCELED", "REJECTED", "FAILED", "EXPIRED") else None
    if on(s, "peterpay"):
        code, d, _ = pp_call(s, host, "/order_status", {"order_id": token}, timeout)
        x = d.get("data") if isinstance(d.get("data"), dict) else {}
        st = str(x.get("payment_status", "")).upper()
        if st == "COMPLETED" and float(x.get("amount") or 0) >= price:
            return "ok"
        return "failed" if st in ("FAILED", "CANCELLED", "CANCELED", "EXPIRED") else None
    return None  # EasyPay haina polling: saini ya webhook ndiyo uthibitisho

def deliver(token):
    """Oda imelipwa: washa VIP. Mara MOJA tu (webhook mbili / polling / admin haziwezi kuongeza siku mara mbili)."""
    with closing(db()) as con:
        con.isolation_level = None
        con.execute("BEGIN IMMEDIATE")
        try:
            o = con.execute("SELECT user_id,days FROM orders WHERE token=? AND status IN ('pending','failed')", (token,)).fetchone()
            if not o:
                con.execute("ROLLBACK"); return False
            now = int(time.time())
            con.execute("UPDATE orders SET status='paid',updated=? WHERE token=?", (now, token))
            con.execute("UPDATE users SET vip_until=MAX(?,COALESCE(vip_until,0))+? WHERE id=?", (now, o["days"] * 86400, o["user_id"]))
            con.execute("COMMIT"); return True
        except Exception:
            con.execute("ROLLBACK"); raise

def fail_order(token):
    query("UPDATE orders SET status='failed',updated=? WHERE token=? AND status='pending'", (int(time.time()), token))

def covers(token, amount, cur="TZS"):  # kiasi kilicholipwa lazima kifikie bei, na sarafu TZS
    rows, _ = query("SELECT price FROM orders WHERE token=?", (token,))
    return bool(rows) and str(cur or "TZS").upper() == "TZS" and float(amount or 0) >= rows[0]["price"]

def sp_orphan(f, prov):  # webhook ya SUCCESS ambayo id yake hatukuihifadhi (jibu la create_order lilipotea): tafuta oda kwa simu + kiasi
    if not prov or str(f.get("status", "")).upper() != "SUCCESS" or str(f.get("currency", "TZS")).upper() != "TZS":
        return ""
    amt = float(f.get("amount") or 0)
    if amt <= 0:
        return ""
    ph = next((re.sub(r"\D", "", str(f[k]))[-9:] for k in ("buyer_phone", "phone", "msisdn", "customer_phone", "phone_number") if f.get(k)), "")
    c = [r["token"] for r in query("SELECT token,phone FROM orders WHERE status IN ('pending','failed') AND price<=? AND created>? ORDER BY created",
                                   (amt, int(time.time()) - 86400))[0]
         if not pmap_prov(r["token"]) and (not ph or re.sub(r"\D", "", r["phone"])[-9:] == ph)]
    if not c or (not ph and len(c) > 1):
        return ""
    pmap_put(prov, c[0]); return c[0]

def handle_webhook(s, hdr, raw):
    """-> (http code, jibu). Kila provider ana sahihi yake; bila sahihi sahihi HAKUNA oda inayolipwa."""
    try:
        f = json.loads(raw or b"{}")
    except ValueError:
        f = {}
    f = f if isinstance(f, dict) else {}
    sign = lambda key: hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()
    same = lambda a, b: hmac.compare_digest(str(a), str(b))
    host = s.get("pay_site") or ""
    if on(s, "sonicpesa"):  # X-SonicPesa-Signature = HMAC-SHA256(raw body, API secret)
        sec = s.get("pay_api_secret", "")
        if not sec:
            return 503, {"error": "secret not configured"}
        if not same(sign(sec), hdr.get("X-SonicPesa-Signature", "").strip().lower()):
            return 403, {"error": "Invalid signature"}
        prov = str(f.get("order_id", "")); st = str(f.get("status", "")).upper()
        tok = (pmap_token(prov) if prov else "") or sp_orphan(f, prov)
        if not tok:
            print("SonicPesa webhook: oda haijulikani", prov); return 200, {"ok": True}
        if st == "SUCCESS":
            if covers(tok, f.get("amount"), f.get("currency")):
                deliver(tok)
            else:
                print("SonicPesa webhook: kiasi hakitoshi, oda", tok[:6], "HAIJAWASHWA")
        elif st in ("CANCELLED", "CANCELED", "REJECTED", "FAILED"):
            fail_order(tok)
        return 200, {"ok": True}
    if on(s, "easypay"):  # X-Webhook-Signature = HMAC-SHA256(raw body, webhook signing secret)
        sec = s.get("pay_secret", "")
        if not sec:
            return 503, {"error": "webhook secret not configured"}
        if not same(sign(sec), hdr.get("X-Webhook-Signature", "").strip().lower()):
            return 403, {"error": "Invalid signature"}
        ev = hdr.get("X-Webhook-Event") or str(f.get("eventType", ""))
        if f.get("test") or ev.startswith("DISBURSEMENT"):
            return 200, {"ok": True}
        dd = f.get("data") if isinstance(f.get("data"), dict) else {}
        tok = str(dd.get("merchantReference") or (dd.get("metadata") or {}).get("orderId") or "")
        st = str(dd.get("state", "")).upper()
        if tok and ev == "TRANSACTION_COMPLETED" and st == "COMPLETED":
            if s.get("pay_live") != "1":
                print("EasyPay webhook: LIVE mode IMEZIMWA -> haijawashwa (malipo ya majaribio hayasogezi pesa)"); return 200, {"ok": True, "ignored": "live mode off"}
            if covers(tok, dd.get("amount"), dd.get("currency")):
                deliver(tok)
            else:
                print("EasyPay webhook: kiasi hakitoshi, oda", tok[:6])
        elif tok and (ev == "TRANSACTION_FAILED" or st in ("FAILED", "CANCELLED")):
            fail_order(tok)
        return 200, {"ok": True}
    # PeterPay / generic
    sig = hdr.get("X-PeterPay-Signature", hdr.get("X-Signature", "")).strip().lower().replace("sha256=", "")
    if not on(s, "peterpay") and not s.get("pay_secret"):
        return 503, {"error": "webhook secret not configured"}
    if s.get("pay_secret") and not same(sign(s["pay_secret"]), sig):
        return 403, {"error": "Invalid signature"}
    dd = f.get("data") if isinstance(f.get("data"), dict) else {}
    g = lambda k: next((src[k] for src in (f, dd) if src.get(k) not in (None, "")), "")
    ev = str(g("event") or g("type"))
    if ev.startswith("payout"):
        return 200, {"ok": True}
    tok, st = str(g("order_id")), str(g("payment_status") or g("status")).lower()
    rows, _ = query("SELECT price FROM orders WHERE token=?", (tok,))
    if not rows:
        return 200, {"ok": True}
    if st in ("success", "completed", "paid"):  # kamwe usiamini webhook peke yake: PeterPay -> uliza API yao; wengine -> kiasi lazima kifikie bei
        if on(s, "peterpay"):
            POLLED.pop(tok, None)
            ok = pay_poll(s, host or "localhost", tok, rows[0]["price"], 3) == "ok"
        else:
            ok = g("amount") != "" and float(g("amount")) >= rows[0]["price"]
        if ok:
            deliver(tok)
    elif st in ("failed", "cancelled", "canceled", "expired"):
        fail_order(tok)
    return 200, {"ok": True}

# ---------------- BACKUP + TELEGRAM (muundo ule ule wa visibleTech Store) ----------------
# story.tar.gz = KILA KITU: hadithi, wateja, malipo, mipangilio (story.db) + audio zote. Jina hilo ni la kudumu (backup mpya kabisa);
# nakala za tarehe: story-backup-YYYYMMDD-HHMMSS[-tag].tar.gz (mpya N tu zinabaki). Kila backup pia inatumwa Telegram (jina story.tar.gz,
# ujumbe wa zamani wa SOURCE ile ile unafutwa). Admin login (/etc/story.env) HAIMO kwenye backup: inabaki kwenye server hii.
EAT = 3 * 3600
BK_LATEST = "story.tar.gz"
BK_NAME = re.compile(r"story-backup-\d{8}-\d{6}(-[a-z][a-z-]{0,20})?\.tar\.gz")
TG_SRC = re.compile(r"[a-z0-9][a-z0-9_-]{0,23}")
BK_DIR = os.environ.get("STORY_BACKUP_DIR") or os.path.join(os.path.dirname(os.path.abspath(DB)), "backups")
BK_LOCK = threading.Lock()

def eat_str(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts + EAT)) if ts else ""

def fix_owner(path):  # CLI inaendeshwa na root: faili libaki la mtumiaji wa service
    try:
        if os.geteuid() == 0 and os.path.exists(DB):
            st = os.stat(DB); os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        pass

def bk_dir():
    if not os.path.isdir(BK_DIR):
        os.makedirs(BK_DIR, mode=0o700, exist_ok=True); fix_owner(BK_DIR)
    return BK_DIR

def put_kv(k, v):
    query("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)", (k, str(v)))

def bk_list():
    out = []
    for n in os.listdir(bk_dir()):
        if BK_NAME.fullmatch(n):
            p = os.path.join(bk_dir(), n); m = re.fullmatch(r"story-backup-\d{8}-\d{6}-([a-z-]+)\.tar\.gz", n)
            out.append({"name": n, "size": os.path.getsize(p), "t": eat_str(os.path.getmtime(p)), "kind": m[1] if m else "auto"})
    return sorted(out, key=lambda x: x["name"], reverse=True)

def bk_times_norm(v):  # "8:05, 20:00" -> "08:05,20:00"
    o = set()
    for t in str(v).replace(" ", "").split(","):
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", t)
        if m and int(m[1]) <= 23 and int(m[2]) <= 59:
            o.add("%02d:%02d" % (int(m[1]), int(m[2])))
    return ",".join(sorted(o))

def bk_sched_ok(m, v):  # off | min (1-1440) | hour (1-24) | daily (HH:MM mara 1-6, EAT)
    v = str(v)
    if m == "off":
        return True
    if m == "min":
        return bool(re.fullmatch(r"\d{1,4}", v)) and 1 <= int(v) <= 1440
    if m == "hour":
        return bool(re.fullmatch(r"\d{1,2}", v)) and 1 <= int(v) <= 24
    if m == "daily":
        return 1 <= len([x for x in v.split(",") if x]) <= 6 and bk_times_norm(v) == v
    return False

def bk_sched(s):
    m, v = s.get("backup_mode", ""), s.get("backup_val", "")
    return (m, v) if m in ("off", "min", "hour", "daily") and bk_sched_ok(m, v) else ("hour", "1")  # chaguo-msingi: kila saa 1

def bk_due(s, last, now):
    m, v = bk_sched(s)
    if m == "off":
        return False
    if not last:
        return True
    if m in ("min", "hour"):
        return now - last >= int(v) * (3600 if m == "hour" else 60)
    day, best = (int(now) + EAT) // 86400 * 86400 - EAT, 0  # daily: wakati wa mwisho uliopita (leo au jana, EAT)
    for d in (0, -86400):
        for t in v.split(","):
            h, mi = map(int, t.split(":")); ts = day + d + h * 3600 + mi * 60
            if best < ts <= now:
                best = ts
    return best > 0 and last < best

def bk_info():
    s, m = settings(), os.path.join(bk_dir(), ".last_backup")
    mode, val = bk_sched(s)
    try:
        last = json.load(open(os.path.join(bk_dir(), "tg_last.json")))
    except (OSError, ValueError):
        last = None
    return {"dir": bk_dir(), "mode": mode, "val": val, "keep": int(s.get("backup_keep") or 3), "last": eat_str(os.path.getmtime(m)) if os.path.exists(m) else "",
            "items": bk_list(), "free": shutil.disk_usage(bk_dir()).free,
            "tg": {"on": 1 if s.get("tg_on") == "1" else 0, "token_set": 1 if s.get("tg_token") else 0, "chat": s.get("tg_chat", ""),
                   "thread": int(s.get("tg_thread") or 0), "src": s.get("tg_source") or "story", "keep": int(s.get("tg_keep") or 3), "last": last}}

# ----- Telegram -----
def tg_call(token, method, fields, file=None, timeout=120):
    """-> 'result' ya Telegram. Kosa linasomeka na token HAIONEKANI kamwe."""
    url, headers = "https://api.telegram.org/bot%s/%s" % (token, method), {}
    if file:
        b = "----st" + secrets.token_hex(12); parts = []
        for k, v in fields.items():
            parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (b, k, v)).encode())
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"document\"; filename=\"%s\"\r\nContent-Type: application/gzip\r\n\r\n" % (b, file[0])).encode())
        parts += [file[1], ("\r\n--%s--\r\n" % b).encode()]
        data, headers = b"".join(parts), {"Content-Type": "multipart/form-data; boundary=" + b}
    else:
        from urllib.parse import urlencode
        data = urlencode(fields).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers, method="POST"), timeout=timeout, context=ssl.create_default_context()) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raw = e.read()
    except Exception as e:
        raise RuntimeError("cannot reach Telegram (%s) - server may be blocked from api.telegram.org" % str(e).replace(token, "***")[:150])
    try:
        d = json.loads(raw)
    except ValueError:
        d = None
    if not isinstance(d, dict) or not d.get("ok"):
        raise RuntimeError("Telegram said: " + (str(d.get("description", "")) if isinstance(d, dict) else "jibu baya")[:200])
    return d.get("result") or {}

def tg_cfg(s):
    return {"on": s.get("tg_on") == "1", "token": s.get("tg_token", ""), "chat": (s.get("tg_chat") or "").strip(), "thread": int(s.get("tg_thread") or 0),
            "src": s.get("tg_source") if TG_SRC.fullmatch(s.get("tg_source") or "") else "story", "keep": max(1, min(100, int(s.get("tg_keep") or 3)))}

def tg_state(fn):  # namba za ujumbe zilizotumwa (kwa kila source); faili moja, chini ya lock (service + CLI zinaweza kukimbia pamoja)
    with open(os.path.join(bk_dir(), "tg_msgs.json"), "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX); f.seek(0)
        try:
            d = json.loads(f.read() or "{}")
        except ValueError:
            d = {}
        d = d if isinstance(d, dict) else {}
        try:
            fn(d)
        finally:
            f.seek(0); f.truncate(); f.write(json.dumps(d)); f.flush(); fcntl.flock(f, fcntl.LOCK_UN)

def tg_status(ok, msg):
    p = os.path.join(bk_dir(), "tg_last.json")
    with open(p, "w") as f:
        json.dump({"t": eat_str(time.time()), "ok": 1 if ok else 0, "msg": str(msg)[:250]}, f)
    os.chmod(p, 0o600)

def tg_backup(path, snap, mpath):
    """Tuma backup MOJA kisha futa za zamani za source hii. Haitupi kosa: tatizo la Telegram lisiharibu backup yenyewe."""
    try:
        c = tg_cfg(settings())
        if not (c["on"] and c["token"] and c["chat"]):
            return
        note, send = "", path
        if os.path.getsize(path) > 49 * 1048576:  # Telegram bots: faili hadi 50 MB tu -> tuma story.db peke yake (bila audio)
            send = os.path.join(os.path.dirname(snap), "tg-db.tar.gz")
            with tarfile.open(send, "w:gz") as t:
                t.add(snap, "story.db"); t.add(mpath, "manifest.json")
            note = " · bila audio (backup kamili ni kubwa kuliko 50 MB)"
        sz = os.path.getsize(send)
        if sz > 49 * 1048576:
            tg_status(False, "Hata story.db peke yake ni %.1f MB - Telegram inapokea hadi 50 MB tu" % (sz / 1048576)); return
        f = {"chat_id": c["chat"], "caption": "#%s · %s EAT · %.1f MB%s" % (c["src"], eat_str(time.time()), sz / 1048576, note)}
        if c["thread"] > 0:
            f["message_thread_id"] = c["thread"]
        with open(send, "rb") as fh:
            r = tg_call(c["token"], "sendDocument", f, (BK_LATEST, fh.read()))
        mid = int(r.get("message_id") or 0)
        if mid < 1:
            raise RuntimeError("Telegram gave no message number")
        old = []
        def upd(d):  # mpya iko salama Telegram kwanza; ndipo za zamani za source HII zinaondolewa
            l = d.get(c["src"]) if isinstance(d.get(c["src"]), list) else []
            l.append({"chat": c["chat"], "mid": mid, "t": int(time.time())})
            old.extend(l[:-c["keep"]] if len(l) > c["keep"] else []); d[c["src"]] = l[len(old):]
        tg_state(upd)
        fail = []
        for o in old:
            try:
                tg_call(c["token"], "deleteMessage", {"chat_id": o["chat"], "message_id": o["mid"]}, timeout=20)
            except Exception as e:
                if not re.search(r"not found|can.t be deleted|to delete not found", str(e), re.I):
                    fail.append(o)  # kosa la mtandao: jaribu tena mara ijayo
        if fail:
            tg_state(lambda d: d.__setitem__(c["src"], fail + (d.get(c["src"]) or [])))
        tg_status(True, "Sent %s (%.1f MB)%s%s" % (BK_LATEST, sz / 1048576, note, " · removed %d old" % (len(old) - len(fail)) if old else ""))
    except Exception as e:
        tg_status(False, e); print("tg_backup:", e)

def bk_make(tag=""):
    """-> (jina, ukubwa). Inatupa kosa linalosomeka."""
    if not BK_LOCK.acquire(blocking=False):
        raise RuntimeError("backup nyingine inaendelea sasa hivi")
    lk = None
    try:
        lk = open(os.path.join(bk_dir(), ".backup.lock"), "w")
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("backup nyingine inaendelea sasa hivi")
        tmp = tempfile.mkdtemp(prefix="bk_", dir=bk_dir())
        try:
            snap, mpath, part = (os.path.join(tmp, x) for x in ("story.db", "manifest.json", "out.tar.gz"))
            src = db(); dst = sqlite3.connect(snap); src.backup(dst); dst.close(); src.close()  # nakala thabiti hata wasomaji wakiwa wanaingia
            cnt = {}
            for t in ("stories", "users", "orders"):
                try:
                    cnt[t] = query("SELECT COUNT(*) AS n FROM " + t)[0][0]["n"]
                except sqlite3.Error:
                    pass
            with open(mpath, "w") as f:
                json.dump({"app": "story-site", "v": 1, "created": int(time.time()), "created_eat": eat_str(time.time()), **cnt}, f)
            name = "story-backup-%s%s.tar.gz" % (time.strftime("%Y%m%d-%H%M%S", time.gmtime(time.time() + EAT)), "-" + tag if tag else "")
            with tarfile.open(part, "w:gz") as t:
                t.add(snap, "story.db"); t.add(mpath, "manifest.json")
                if os.path.isdir(AUDIO):
                    t.add(AUDIO, "audio")
            final = os.path.join(bk_dir(), name)
            os.replace(part, final); os.chmod(final, 0o600); fix_owner(final)
            lm = os.path.join(bk_dir(), ".last_backup"); open(lm, "a").close(); os.utime(lm)
            if tag != "before-restore":
                lt = os.path.join(bk_dir(), BK_LATEST); shutil.copyfile(final, lt + ".tmp"); os.replace(lt + ".tmp", lt); os.chmod(lt, 0o600); fix_owner(lt)  # story.tar.gz = ya mwisho kabisa
                tg_backup(final, snap, mpath)
                keep = max(1, int(settings().get("backup_keep") or 3))
                for x in [x for x in bk_list() if x["kind"] != "before-restore"][keep:]:
                    os.remove(os.path.join(bk_dir(), x["name"]))
            return name, os.path.getsize(final)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    finally:
        if lk:
            lk.close()
        BK_LOCK.release()

def bk_restore(file):
    """Badilisha database + audio kwa backup. Backup ya SASA inafanywa kwanza (before-restore). Admin login haiguswi."""
    tmp = tempfile.mkdtemp(prefix="rs_", dir=bk_dir())
    try:
        with tarfile.open(file, "r:gz") as t:
            for m in t.getmembers():
                p = m.name.split("/")
                ok = (m.isfile() and (m.name in ("story.db", "manifest.json") or (p[0] == "audio" and len(p) == 2 and re.fullmatch(AUDIO_NAME, p[1])))) or (m.isdir() and m.name == "audio")
                if not ok:
                    raise ValueError("faili hili si backup ya story")
                try:
                    t.extract(m, tmp, filter="data")
                except TypeError:
                    t.extract(m, tmp)
        try:
            man = json.load(open(os.path.join(tmp, "manifest.json")))
        except (OSError, ValueError):
            man = {}
        if man.get("app") != "story-site":
            raise ValueError("faili hili si backup ya story")
        c = sqlite3.connect(os.path.join(tmp, "story.db"))
        try:
            if c.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or not c.execute("SELECT 1 FROM sqlite_master WHERE name='stories'").fetchone():
                raise ValueError("database iliyomo kwenye backup imeharibika")
        finally:
            c.close()
        bk_make("before-restore")
        snap, live = sqlite3.connect(os.path.join(tmp, "story.db")), sqlite3.connect(DB, timeout=30)
        try:
            snap.backup(live)
        finally:
            snap.close(); live.close()
        os.makedirs(AUDIO, exist_ok=True)
        for n in os.listdir(AUDIO):
            if re.fullmatch(AUDIO_NAME, n):
                os.remove(os.path.join(AUDIO, n))
        ad = os.path.join(tmp, "audio")
        for n in (os.listdir(ad) if os.path.isdir(ad) else []):
            shutil.copyfile(os.path.join(ad, n), os.path.join(AUDIO, n)); fix_owner(os.path.join(AUDIO, n))
        AUDIO_OWNER.clear(); init_db()  # backup ya zamani: ongeza columns/meza mpya
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def tg_save(f):  # inatumika na admin na CLI; inarudisha ujumbe wa kosa au None
    src = str(f.get("source") or "story").strip().lower()
    if not TG_SRC.fullmatch(src):
        return "Source: herufi ndogo/namba/-/_ (mfano story, server1)"
    chat = str(f.get("chat", "")).strip()
    if chat and not re.fullmatch(r"-?\d{5,20}|@[A-Za-z0-9_]{4,40}", chat):
        return "Chat ID iwe namba kama 7580427684 (group inaanza na -100)"
    tk = str(f.get("token", "")).strip()
    if tk and tk != "-" and not re.fullmatch(r"\d{5,15}:[A-Za-z0-9_-]{20,80}", tk):
        return "Hii haionekani kama bot token (namba, nukta mbili, kisha herufi)"
    mode, val = f.get("mode"), str(f.get("val", "")).strip()
    if mode is not None:
        val = "" if mode == "off" else (bk_times_norm(val) if mode == "daily" else val)
        if not bk_sched_ok(str(mode), val):
            return "Wakati wa backup: dakika 1-1440, saa 1-24, au kila siku mfano 03:00 au 08:00,20:00 (hadi 6, saa 24, EAT)"
    if tk == "-":
        put_kv("tg_token", "")
    elif tk:
        put_kv("tg_token", tk)
    put_kv("tg_on", "1" if f.get("on") in (True, 1, "1") else "0"); put_kv("tg_chat", chat); put_kv("tg_source", src)
    put_kv("tg_thread", max(0, min(2_000_000_000, int(f.get("thread") or 0)))); put_kv("tg_keep", max(1, min(100, int(f.get("keep") or 3))))
    if f.get("bkeep") not in (None, ""):
        put_kv("backup_keep", max(1, min(1000, int(f["bkeep"]))))
    if mode is not None:
        put_kv("backup_mode", mode); put_kv("backup_val", val)

def tg_test():
    c = tg_cfg(settings())
    if not c["token"] or not c["chat"]:
        raise RuntimeError("Hifadhi bot token na chat ID kwanza")
    m = {"chat_id": c["chat"], "text": "✅ Telegram backup test from #%s (%s EAT)" % (c["src"], eat_str(time.time()))}
    if c["thread"] > 0:
        m["message_thread_id"] = c["thread"]
    tg_call(c["token"], "sendMessage", m, timeout=25)

def bk_loop():  # kila sekunde 30: wakati ukifika, backup inaanza (hakuna cron inayohitajika)
    while True:
        time.sleep(30)
        try:
            m = os.path.join(bk_dir(), ".last_backup")
            if bk_due(settings(), os.path.getmtime(m) if os.path.exists(m) else 0, time.time()):
                open(m, "a").close(); os.utime(m)  # dai nafasi hii kwanza: kosa lisirudiwe kila sekunde 30
                bk_make("")
        except Exception as e:
            print("backup:", e)

def cli(a):  # sudo story -> menu inaita: admin.py backup | backups | restore FILE | tg set TOKEN CHAT [SOURCE] | tg off|test|show
    c = a[0]
    if c == "backup":
        n, sz = bk_make("manual"); print("Backup: %s (%.1f MB)\nLATEST=%s" % (os.path.join(bk_dir(), n), sz / 1048576, os.path.join(bk_dir(), BK_LATEST)))
    elif c == "backups":
        for x in bk_list():
            print("%s  %.1f MB  %s" % (x["name"], x["size"] / 1048576, x["t"]))
    elif c == "restore" and len(a) > 1:
        f = a[1] if os.path.isfile(a[1]) else os.path.join(bk_dir(), a[1])
        if not os.path.isfile(f):
            sys.exit("Faili haipo: " + a[1])
        bk_restore(f); print("Imerejeshwa.")
    elif c == "tg" and a[1:2] == ["set"] and len(a) >= 4:
        err = tg_save({"token": a[2], "chat": a[3], "source": a[4] if len(a) > 4 else "story", "on": 1, "keep": 3})
        print(err or "Telegram backup IMEWASHWA")
    elif c == "tg" and a[1:2] == ["off"]:
        put_kv("tg_on", "0"); print("Telegram backup IMEZIMWA")
    elif c == "tg" and a[1:2] == ["test"]:
        try:
            tg_test(); print("OK: ujumbe wa majaribio umetumwa")
        except Exception as e:
            print("KOSA:", e)
    elif c == "tg":
        i = bk_info()["tg"]; print("Telegram: %s | token: %s | chat: %s | source: %s | keep: %s\nMwisho: %s" % ("ON" if i["on"] else "OFF", "imewekwa" if i["token_set"] else "HAIJAWEKWA", i["chat"] or "-", i["src"], i["keep"], i["last"]))
    else:
        sys.exit("Matumizi: backup | backups | restore FILE | tg set TOKEN CHAT [SOURCE] | tg off | tg test | tg show")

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

# ---------------- MABANGO / POSTERS / ARIFA ----------------
# place: juu (slider juu ya mwanzo) | kati (katikati ya mwanzo) | gundua (juu ya Gundua) | popup (poster ya kujitokeza, mara 1 kwa siku) | arifa (mstari wa maandishi juu ya tovuti)
PLACES = ("juu", "kati", "gundua", "popup", "arifa")
BANNER_LINK = re.compile(r"#/[A-Za-z0-9/_?=&%.-]{0,100}|https?://[^\s<>\"']{1,300}")
BCLICK = {}  # (ip, id) -> mara ya mwisho (kuzuia kuongeza clicks bandia)

class BannerError(ValueError):
    pass

def banner_clean(d, old=None):
    place = d.get("place") if d.get("place") in PLACES else "juu"
    title, text, btn = (str(d.get(k) or "").strip()[:n] for k, n in (("title", 120), ("text", 300), ("btn", 30)))
    link = str(d.get("link") or "").strip()
    if link and not BANNER_LINK.fullmatch(link):
        raise BannerError("Kiungo (link) si sahihi: tumia hadithi au https://...")
    image = d.get("image") or (old["image"] if old else "")
    if image and not IMAGE.fullmatch(image):
        raise BannerError("Picha si sahihi (jpeg, png au webp)")
    if place == "arifa":
        if not (title or text):
            raise BannerError("Arifa inahitaji maandishi")
        image = ""
    elif not image:
        raise BannerError("Weka picha ya bango / poster")
    starts, ends = int(d.get("starts") or 0), int(d.get("ends") or 0)
    if starts < 0 or ends < 0 or (starts and ends and ends <= starts):
        raise BannerError("Tarehe ya kuisha iwe baada ya tarehe ya kuanza")
    d_sort = max(-1000, min(1000, int(float(d.get("sort") or 0))))
    return (title, text, btn, link, place, image, 0 if d.get("active") in (0, False, "0") else 1, d_sort, starts, ends)

def live_banners():  # zinazoonekana sasa: zimewashwa + ndani ya tarehe
    now = int(time.time())
    return [{"id": r["id"], "title": r["title"] or "", "text": r["text"] or "", "btn": r["btn"] or "", "link": r["link"] or "", "place": r["place"],
             "v": r["updated"] or 0, "img": bool(r["has_image"])}
            for r in query("SELECT id,title,text,btn,link,place,updated,length(image)>0 AS has_image FROM banners "
                           "WHERE active=1 AND COALESCE(starts,0)<=? AND (COALESCE(ends,0)=0 OR ends>?) ORDER BY sort,id DESC", (now, now))[0]]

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
        if self.path.startswith(("/api/cover/", "/api/bannerimg/")) and code == 200:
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

    def host(self):  # host ya malipo: usiamini Host header bila kuikagua
        h = (settings().get("pay_site") or self.headers.get("Host", ""))[:100]
        return h if re.fullmatch(r"[A-Za-z0-9.-]+(:\d{1,5})?", h) else "localhost"

    def raw_body(self, limit=200_000):
        n = int(self.headers.get("Content-Length", 0))
        if not 0 <= n <= limit:
            raise ValueError
        return self.rfile.read(n) if n else b""

    def authed(self):
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else auth
        if SESSIONS.get(token, 0) > time.time():
            SESSIONS[token] = time.time() + 8 * 3600  # kila matumizi yanaongeza muda (admin anayefanya kazi hatolewi)
            return True
        return False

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
                "pay_on": bool(st["pay_api_url"]), "vip_plans": plans(), "banners": live_banners(),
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
        if self.path.startswith("/api/backup"):
            if not self.authed():
                return self.send(401, {"error": "Ingia kwanza"})
            if self.path == "/api/backups":
                return self.send(200, bk_info())
            m = re.fullmatch(r"/api/backup/get/(story-backup-[0-9-]+(?:-[a-z-]+)?\.tar\.gz|story\.tar\.gz)", self.path)
            fp = os.path.join(bk_dir(), m[1]) if m else ""
            if not m or not os.path.isfile(fp) or not (BK_NAME.fullmatch(m[1]) or m[1] == BK_LATEST):
                return self.send(404, {"error": "Haipatikani"})
            self.send_response(200)
            for k, v in (("Content-Type", "application/gzip"), ("Content-Length", str(os.path.getsize(fp))), ("Cache-Control", "no-store"),
                         ("X-Content-Type-Options", "nosniff"), ("Content-Disposition", 'attachment; filename="%s"' % m[1])):
                self.send_header(k, v)
            self.end_headers()
            with open(fp, "rb") as f:
                while chunk := f.read(65536):
                    self.wfile.write(chunk)
            return
        if self.path == "/api/banners":
            if not self.authed():
                return self.send(401, {"error": "Ingia kwanza"})
            return self.send(200, query("SELECT id,title,text,btn,link,place,active,sort,starts,ends,clicks,created,updated,length(image)>0 AS has_image "
                                        "FROM banners ORDER BY sort,id DESC")[0])
        if m := re.fullmatch(r"/api/bannerimg/(\d{1,12})(\?.*)?", self.path):
            if not (self.authed() or self.can_browse()):
                return self.send(401, {"error": "Ingia kwanza"})
            rows, _ = query("SELECT image FROM banners WHERE id=?", (int(m[1]),))
            if rows and rows[0]["image"]:
                try:
                    head, data = rows[0]["image"].split(",", 1)
                    return self.send(200, base64.b64decode(data), head[5:].split(";")[0])
                except ValueError:
                    pass
            return self.send(404, {"error": "Haipatikani"})
        if self.path == "/api/orders":
            if not self.authed():
                return self.send(401, {"error": "Ingia kwanza"})
            rows, _ = query("SELECT o.token,o.created,o.updated,o.plan,o.days,o.phone,o.price,o.status,u.username FROM orders o "
                            "LEFT JOIN users u ON u.id=o.user_id ORDER BY o.created DESC LIMIT 20000")
            tot, _ = query("SELECT COUNT(*) AS n, COALESCE(SUM(price),0) AS t FROM orders WHERE status='paid'")
            return self.send(200, {"items": rows, "paid_count": tot[0]["n"], "paid_total": tot[0]["t"]})
        if m := re.fullmatch(r"/api/vip/status/([0-9a-f]{32})", self.path):
            u = self.user()
            if not u:
                return self.send(401, {"error": "Ingia kwanza"})
            rows, _ = query("SELECT user_id,status,price FROM orders WHERE token=?", (m[1],))
            if not rows or rows[0]["user_id"] != u["id"]:
                return self.send(404, {"status": "failed"})
            if rows[0]["status"] == "pending":
                r = pay_poll(settings(), self.host(), m[1], rows[0]["price"])
                if r == "ok":
                    deliver(m[1])
                elif r == "failed":
                    fail_order(m[1])
                rows, _ = query("SELECT user_id,status,price FROM orders WHERE token=?", (m[1],))
            return self.send(200, {"status": rows[0]["status"], "me": self.me_info(self.user())})
        if self.path.startswith(("/api/users", "/api/settings")):
            if not self.authed():
                return self.send(401, {"error": "Ingia kwanza"})
            if self.path == "/api/settings":
                return self.send(200, admin_settings())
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

    def banner_save(self, bid=None):
        if not self.authed():
            return self.send(401, {"error": "Ingia kwanza"})
        try:
            d, old = self.body(6_000_000), None
            if bid is not None:
                rows, _ = query("SELECT * FROM banners WHERE id=?", (bid,))
                if not rows:
                    return self.send(404, {"error": "Bango halipo"})
                old = rows[0]
            v = banner_clean(d, old)
        except BannerError as e:
            return self.send(400, {"error": str(e)})
        except (ValueError, TypeError, AttributeError):
            return self.send(400, {"error": "Data si sahihi au picha ni kubwa mno"})
        now = int(time.time())
        if bid is None:
            query("INSERT INTO banners(title,text,btn,link,place,image,active,sort,starts,ends,created,updated,clicks) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0)", (*v, now, now))
        else:
            query("UPDATE banners SET title=?,text=?,btn=?,link=?,place=?,image=?,active=?,sort=?,starts=?,ends=?,updated=? WHERE id=?", (*v, now, bid))
        self.send(200, {"ok": True})

    def vip_buy(self):
        u = self.user()
        if not u:
            return self.send(401, {"error": "Ingia kwanza"})
        ip, now = self.client_ip(), time.time()
        BUYS[ip] = [t for t in BUYS.get(ip, []) if t > now - 600]
        if len(BUYS[ip]) >= 10:
            return self.send(429, {"error": "Maombi mengi mno. Subiri dakika chache."})
        try:
            data = self.body()
        except ValueError:
            return self.send(400, {"error": "Data si sahihi"})
        s = settings()
        if not s["pay_api_url"]:
            return self.send(503, {"error": "Malipo hayajawekwa bado. Wasiliana nasi."})
        plan = next((p for p in plans() if p["id"] == str(data.get("plan"))), None)  # bei inatoka kwenye server, kamwe kwenye browser
        if not plan:
            return self.send(400, {"error": "Kifurushi hakijapatikana."})
        ph = re.sub(r"\D", "", str(data.get("phone", "")))
        if ph.startswith("255") and len(ph) == 12:
            ph = "0" + ph[3:]
        elif len(ph) == 9:
            ph = "0" + ph
        if not re.fullmatch(r"0[67]\d{8}", ph):
            return self.send(400, {"error": "Namba ya simu si sahihi (mfano 0712345678)."})
        BUYS[ip].append(now)
        t = int(now)
        if (query("SELECT COUNT(*) AS n FROM orders WHERE user_id=? AND status='pending' AND created>?", (u["id"], t - 600))[0][0]["n"] >= 5
                or query("SELECT COUNT(*) AS n FROM orders WHERE phone=? AND status='pending' AND created>?", (ph, t - 3600))[0][0]["n"] >= 3):
            return self.send(429, {"error": "Una maombi mengi ya malipo yanayosubiri. Subiri dakika chache kisha ujaribu tena."})
        token = secrets.token_hex(16)
        query("INSERT INTO orders(token,created,updated,user_id,plan,days,phone,price,status) VALUES(?,?,?,?,?,?,?,?,'pending')",
              (token, t, t, u["id"], plan["name"], plan["days"], ph, plan["price"]))
        err = pay_request(s, token, {"price": plan["price"], "phone": ph, "package": "VIP " + plan["name"]}, self.host())
        if err:
            fail_order(token)
            return self.send(400, {"error": err})
        return self.send(200, {"ok": True, "token": token})

    def backup_post(self):
        if not self.authed():
            return self.send(401, {"error": "Ingia kwanza"})
        p = self.path
        try:
            if p == "/api/backup/now":
                n, sz = bk_make("manual"); return self.send(200, {"ok": True, "name": n, "size": sz})
            if m := re.fullmatch(r"/api/backup/chunk/([0-9a-f]{16})/(\d{1,5})", p):  # faili la backup linapakiwa vipande vya 4 MB
                n = int(self.headers.get("Content-Length", 0))
                if not 0 < n <= 6_000_000:
                    return self.send(400, {"error": "Kipande si sahihi"})
                part = os.path.join(bk_dir(), ".up_%s.part" % m[1])
                if int(m[2]) > 0 and not os.path.isfile(part):
                    return self.send(400, {"error": "Pakia upya kuanzia mwanzo"})
                if int(m[2]) > 0 and os.path.getsize(part) > 2_000_000_000:
                    return self.send(413, {"error": "Faili ni kubwa mno"})
                data = self.rfile.read(n)
                with open(part, "wb" if int(m[2]) == 0 else "ab") as f:
                    f.write(data)
                os.chmod(part, 0o600)
                return self.send(200, {"ok": True})
            data = self.body(10_000)
            if p == "/api/tg/save":
                err = tg_save(data)
                return self.send(400, {"error": err}) if err else self.send(200, {"ok": True})
            if p == "/api/tg/test":
                try:
                    tg_test()
                except RuntimeError as e:
                    return self.send(400, {"error": str(e)})
                return self.send(200, {"ok": True})
            if p == "/api/backup/delete":
                nm = str(data.get("name", ""))
                if not BK_NAME.fullmatch(nm):
                    return self.send(400, {"error": "Jina si sahihi"})
                try:
                    os.remove(os.path.join(bk_dir(), nm))
                except OSError:
                    pass
                return self.send(200, {"ok": True})
            if p == "/api/backup/restore":
                if data.get("confirm") != "RESTORE":
                    return self.send(400, {"error": "Uthibitisho haupo"})
                u = str(data.get("u", "")); tmpf = ""
                if data.get("name"):
                    nm = str(data["name"]); f = os.path.join(bk_dir(), nm)
                    if not (BK_NAME.fullmatch(nm) or nm == BK_LATEST) or not os.path.isfile(f):
                        return self.send(404, {"error": "Backup haipatikani"})
                else:
                    part = os.path.join(bk_dir(), ".up_%s.part" % u)
                    if not re.fullmatch(r"[0-9a-f]{16}", u) or not os.path.isfile(part):
                        return self.send(404, {"error": "Faili halikupatikana - pakia upya"})
                    f = tmpf = part
                try:
                    bk_restore(f)
                finally:
                    if tmpf and os.path.exists(tmpf):
                        os.remove(tmpf)
                return self.send(200, {"ok": True})
            if p == "/api/backup/settings":
                put_kv("backup_keep", max(1, min(1000, int(data.get("keep") or 3)))); return self.send(200, {"ok": True})
        except ValueError as e:
            return self.send(400, {"error": str(e) or "Data si sahihi"})
        except (RuntimeError, OSError, tarfile.TarError, sqlite3.Error) as e:
            return self.send(500, {"error": "Imeshindikana: " + str(e)[:200]})
        return self.send(404, {"error": "Haipatikani"})

    def do_POST(self):
        if m := re.fullmatch(r"/api/webhook/([A-Za-z0-9_-]{10,80})", self.path):
            if not hmac.compare_digest(m[1], webhook_secret()):
                return self.send(404, {"error": "Haipatikani"})
            try:
                raw = self.raw_body()
            except ValueError:
                return self.send(400, {"error": "Data si sahihi"})
            code, out = handle_webhook(settings(), self.headers, raw)
            return self.send(code, out)
        if self.path == "/api/vip/buy":
            return self.vip_buy()
        if self.path.startswith(("/api/backup/", "/api/tg/")):
            return self.backup_post()
        if self.path == "/api/orders/delete":
            if not self.authed():
                return self.send(401, {"error": "Ingia kwanza"})
            try:
                toks = self.body(300_000).get("tokens")
                if not isinstance(toks, list):
                    raise ValueError
            except ValueError:
                return self.send(400, {"error": "Data si sahihi"})
            toks = [t for t in toks if isinstance(t, str) and re.fullmatch(r"[0-9a-f]{32}", t)][:5000]
            n = 0
            with closing(db()) as con, con:
                for t in toks:
                    n += con.execute("DELETE FROM orders WHERE token=?", (t,)).rowcount
                    con.execute("DELETE FROM pmap WHERE token=?", (t,))
            return self.send(200, {"ok": True, "deleted": n})
        if m := re.fullmatch(r"/api/orders/([0-9a-f]{32})/(confirm|fail)", self.path):
            if not self.authed():
                return self.send(401, {"error": "Ingia kwanza"})
            if m[2] == "confirm":
                deliver(m[1])  # admin ameangalia dashboard ya provider na kuona pesa
            else:
                fail_order(m[1])
            return self.send(200, {"ok": True})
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
                    if k in ("pay_api_url", "pay_api_key", "pay_site"):
                        v = v.strip()[:300]
                    if k == "pay_live":
                        v = "1" if v == "1" else "0"
                    query("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)", (k, v))
            for k in SECRET_KEYS:  # tupu = acha siri iliyohifadhiwa
                if str(data.get(k, "")).strip():
                    query("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)", (k, str(data[k]).strip()[:300]))
            if "vip_plans" in data:
                query("INSERT OR REPLACE INTO settings(k,v) VALUES('vip_plans',?)", (json.dumps(clean_plans(data["vip_plans"])),))
            return self.send(200, admin_settings())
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
        if self.path == "/api/banners":
            return self.banner_save()
        if m := re.fullmatch(r"/api/banners/(\d{1,12})/click", self.path):  # wazi kwa wote: hesabu ya clicks
            k, now = (self.client_ip(), m[1]), time.time()
            if now - BCLICK.get(k, 0) > 30:
                BCLICK[k] = now
                if len(BCLICK) > 5000:
                    BCLICK.clear()
                query("UPDATE banners SET clicks=COALESCE(clicks,0)+1 WHERE id=?", (int(m[1]),))
            return self.send(200, {"ok": True})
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
        if m := re.fullmatch(r"/api/banners/(\d{1,12})", self.path):
            return self.banner_save(int(m[1]))
        sid = self.story_id()
        if sid is None:
            return self.send(404, {"error": "Haipatikani"})
        self.save(sid)

    def do_DELETE(self):
        if not self.authed():
            return self.send(401, {"error": "Ingia kwanza"})
        if m := re.fullmatch(r"/api/banners/(\d{1,12})", self.path):
            if not query("DELETE FROM banners WHERE id=?", (int(m[1]),))[1]:
                return self.send(404, {"error": "Bango halipo"})
            return self.send(200, {"ok": True})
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

def init_db():  # meza + columns mpya (inaitwa wakati wa kuanza na baada ya restore)
    query("""CREATE TABLE IF NOT EXISTS stories(id INTEGER PRIMARY KEY AUTOINCREMENT,
             title TEXT, category TEXT, content TEXT, created INTEGER)""")
    query("""CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,
             username TEXT UNIQUE COLLATE NOCASE, pass TEXT, created INTEGER)""")
    query("""CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER, expires INTEGER)""")
    query("""CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT)""")
    query("""CREATE TABLE IF NOT EXISTS orders(token TEXT PRIMARY KEY, created INTEGER, updated INTEGER, user_id INTEGER,
             plan TEXT, days INTEGER, phone TEXT, price INTEGER, status TEXT)""")
    query("""CREATE TABLE IF NOT EXISTS pmap(prov TEXT PRIMARY KEY, token TEXT, created INTEGER)""")
    query("CREATE INDEX IF NOT EXISTS orders_c ON orders(created)")
    query("""CREATE TABLE IF NOT EXISTS banners(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, text TEXT, btn TEXT, link TEXT, place TEXT, image TEXT,
             active INTEGER DEFAULT 1, sort INTEGER DEFAULT 0, starts INTEGER DEFAULT 0, ends INTEGER DEFAULT 0, clicks INTEGER DEFAULT 0, created INTEGER, updated INTEGER)""")
    webhook_secret()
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

if __name__ == "__main__":
    if sys.argv[1:] == ["hash"]:
        print(make_hash(sys.stdin.readline().rstrip("\n")[:200]))  # sawa na kikomo cha login
        sys.exit()
    init_db()
    if sys.argv[1:2] in (['backup'], ['backups'], ['restore'], ['tg']):
        cli(sys.argv[1:]); sys.exit()
    os.makedirs(AUDIO, exist_ok=True)
    cleanup()
    threading.Thread(target=bk_loop, daemon=True).start()
    print(f"Website iko kwenye port {PORT}; admin " + ("imewashwa" if ADMIN else "IMEZIMWA (STORY_ADMIN haijawekwa)"))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
