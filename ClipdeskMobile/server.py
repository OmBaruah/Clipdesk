"""
Clipdesk Mobile - the hosted version.

Runs on a small cloud server and is used from a phone's browser.
 - Password protected (APP_PASSWORD).
 - Logs in to MonsterLab / Instagram through a live view of the server's browser,
   or by importing a saved login file.
 - Submits Reels either by finding them from an Instagram username ("auto")
   or from links you paste ("links").

Environment variables:
  APP_PASSWORD  (required, at least 8 characters)
  PORT          (default 8080)
  DATA_DIR      (default ./data, put this on a persistent disk)
  HEADED        (1 = run Chrome in a virtual screen, used by the Docker image)
"""
import hashlib
import hmac
import json
import os
import queue
import random
import re
import secrets
import threading
import time
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

import clipper_autosubmit as core

BASE = Path(__file__).parent
DATA = Path(os.environ.get("DATA_DIR") or (BASE / "data"))
DATA.mkdir(parents=True, exist_ok=True)
PORT = int(os.environ.get("PORT", "8080"))
HEADED = os.environ.get("HEADED", "0") == "1"
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
USER_AGENT = os.environ.get(
    "USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
)

core.LOG_FILE = DATA / "submitted.json"
core.ERROR_DIR = DATA / "errors"
SETTINGS_FILE = DATA / "settings.json"

REMOTE_W, REMOTE_H = 430, 860
USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
SHOT_RE = re.compile(r"^[0-9]+-[0-9]+\.png$")
URL_RE = re.compile(r"https?://[^\s<>\"'\\]+")
ALLOWED_HOSTS = ("instagram.com", "tiktok.com", "youtube.com", "youtu.be")
BUSY = {"remote", "checking", "sending"}
KEYS = {"Enter", "Backspace", "Tab", "Escape", "ArrowDown", "ArrowUp"}
COOKIE_NAME = "clipdesk_session"
SESSION_DAYS = 30

SITES = {
    "monsterlab": {"name": "MonsterLab", "file": DATA / "monsterlab_auth.json", "domain": "monsterlab.io"},
    "instagram": {"name": "Instagram", "file": DATA / "instagram_auth.json", "domain": "instagram.com",
                  "url": "https://www.instagram.com/accounts/login/"},
}

lock = threading.RLock()
cancel_flag = threading.Event()
remote_q = queue.Queue(maxsize=60)
state = {"phase": "idle", "message": "", "reels": [], "logs": []}
remote = {"shot": None, "url": "", "site": ""}


class Cancelled(Exception):
    pass


class IGWall(Exception):
    pass


# ---------- small helpers ----------
def log(msg):
    with lock:
        state["logs"].append(f"{datetime.now():%H:%M:%S}  {msg}")
        del state["logs"][:-300]


def set_phase(phase, message=""):
    with lock:
        state["phase"] = phase
        state["message"] = message
    if message:
        log(message)


def begin(phase, message):
    with lock:
        if state["phase"] in BUSY:
            return False
        state["phase"] = phase
        state["message"] = message
        state["reels"] = []
        if phase == "remote":
            remote["shot"] = None
            remote["url"] = ""
    log(message)
    return True


def load_settings():
    if SETTINGS_FILE.exists():
        try:
            return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_settings(s):
    SETTINGS_FILE.write_text(json.dumps(s, indent=2), encoding="utf-8")


def remember_campaign(name):
    s = load_settings()
    items = [c for c in s.get("campaigns", []) if c.lower() != name.lower()]
    items.insert(0, name)
    s["campaigns"] = items[:8]
    s["last_campaign"] = name
    save_settings(s)


def set_connected(flag):
    s = load_settings()
    s["monsterlab_connected"] = flag
    save_settings(s)


def ml_connected():
    return SITES["monsterlab"]["file"].exists() and bool(load_settings().get("monsterlab_connected", True))


def friendly(e):
    t = str(e)
    low = t.lower()
    if "closed" in low:
        return "The browser on the server stopped unexpectedly. Please try again."
    if "executable doesn't exist" in low:
        return "The server's browser isn't installed correctly. Rebuild the server image."
    first = t.strip().splitlines()[0][:220] if t.strip() else e.__class__.__name__
    return f"Something went wrong: {first}"


def label_for(url):
    m = re.search(r"/reel/([^/]+)", url)
    if m and "instagram.com" in url:
        return m.group(1)
    u = urlparse(url)
    host = (u.hostname or "").replace("www.", "")
    tail = [p for p in u.path.split("/") if p]
    return (host + "/" + tail[-1])[:28] if tail else host[:28]


def parse_links(text):
    seen, out = set(), []
    for m in URL_RE.findall(text or ""):
        u = m.rstrip(".,;)")
        host = (urlparse(u).hostname or "").lower()
        if not any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS):
            continue
        c = core.canonical(u) if host.endswith("instagram.com") else u
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out[:50]


# ---------- browser helpers ----------
def launch(p):
    return p.chromium.launch(
        headless=not HEADED,
        ignore_default_args=["--enable-automation"],
        args=["--disable-blink-features=AutomationControlled", "--no-sandbox", "--disable-dev-shm-usage"],
    )


def new_ctx(browser, w=1400, h=900):
    return browser.new_context(viewport={"width": w, "height": h}, user_agent=USER_AGENT, locale="en-US")


def apply_state(ctx, path):
    """Put a saved login back into a fresh browser context."""
    if not path.exists():
        return
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
        now = time.time()
        good = [c for c in st.get("cookies", []) if c.get("expires", -1) in (-1, 0) or c["expires"] > now]
        if good:
            ctx.add_cookies(good)
        for o in st.get("origins", []):
            items = {i["name"]: i["value"] for i in o.get("localStorage", [])}
            if items:
                ctx.add_init_script(
                    "(()=>{if(location.origin!==%s)return;const d=%s;"
                    "for(const k in d){try{if(localStorage.getItem(k)===null)localStorage.setItem(k,d[k]);}catch(e){}}})();"
                    % (json.dumps(o["origin"]), json.dumps(items))
                )
    except Exception as e:
        log(f"Could not restore a saved login: {e}")


def save_state(ctx, key):
    site = SITES[key]
    st = ctx.storage_state()
    st["cookies"] = [c for c in st.get("cookies", []) if site["domain"] in c.get("domain", "")]
    st["origins"] = [o for o in st.get("origins", []) if site["domain"] in o.get("origin", "")]
    site["file"].write_text(json.dumps(st), encoding="utf-8")
    try:
        os.chmod(site["file"], 0o600)
    except Exception:
        pass


def interruptible_pause(rng):
    end = time.time() + random.uniform(rng[0], rng[1])
    while time.time() < end:
        if cancel_flag.is_set():
            raise Cancelled()
        time.sleep(0.25)


def ig_wall():
    raise IGWall()


# ---------- job: send reels ----------
def run_job(mode, username, links_text, campaign, dry):
    logged_in = False
    ctx = None
    cancel_flag.clear()
    try:
        cfg = core.load_config()
        campaigns_url = cfg["monsterlab_campaigns_url"]
        limit = cfg.get("max_recent_reels_per_account", 10)
        delay = cfg.get("delay_between_submissions_seconds", [6, 12])

        with sync_playwright() as p:
            browser = launch(p)
            try:
                ctx = new_ctx(browser)
                apply_state(ctx, SITES["monsterlab"]["file"])
                if mode == "auto":
                    apply_state(ctx, SITES["instagram"]["file"])
                page = ctx.new_page()

                set_phase("checking", "Checking your MonsterLab login…")
                page.goto(campaigns_url, wait_until="domcontentloaded")
                page.wait_for_timeout(3000)
                if "/login" in page.url:
                    set_connected(False)
                    set_phase("error", "Your MonsterLab login has expired. Open Connections and log in to MonsterLab again.")
                    return
                logged_in = True

                if mode == "auto":
                    set_phase("checking", f"Reading the newest Reels from @{username}…")
                    try:
                        reels = core.get_recent_reels(page, username, limit, on_login=ig_wall)
                    except IGWall:
                        set_phase("error",
                                  "Instagram is asking this server to log in. Use “Paste links” instead, "
                                  "or open Connections and log in to Instagram.")
                        return
                    if not reels:
                        set_phase("error",
                                  f"No Reels found for @{username}. Check the spelling and that the account is public. "
                                  "You can also use “Paste links”.")
                        return
                else:
                    reels = parse_links(links_text)
                    if not reels:
                        set_phase("error", "No valid links found. Paste Instagram, TikTok or YouTube video links.")
                        return

                done_before = core.load_log()
                items = [{"url": l, "label": label_for(l), "status": "before" if l in done_before else "queued",
                          "message": "", "shot": ""} for l in reels]
                with lock:
                    state["reels"] = items
                pending = [it for it in reversed(items) if it["status"] == "queued"] if mode == "auto" \
                    else [it for it in items if it["status"] == "queued"]
                if not pending:
                    set_phase("done", f"Nothing new to send. All {len(items)} were already submitted.")
                    return

                n = len(pending)
                set_phase("sending",
                          f"Found {n} new {'link' if n == 1 else 'links'}. "
                          + ("Preview only, nothing will be submitted." if dry
                             else f"Sending to “{campaign}”. You can close this page, it keeps running."))

                ok_n = fail_n = 0
                for i, it in enumerate(pending):
                    if cancel_flag.is_set():
                        raise Cancelled()
                    if dry:
                        with lock:
                            it["status"] = "preview"
                        continue
                    with lock:
                        it["status"] = "sending"
                    ok, msg = core.submit_link(page, campaigns_url, campaign, it["url"])
                    shot = ""
                    if not ok:
                        core.ERROR_DIR.mkdir(parents=True, exist_ok=True)
                        shot = f"{int(time.time())}-{i}.png"
                        try:
                            page.screenshot(path=str(core.ERROR_DIR / shot))
                        except Exception:
                            shot = ""
                    with lock:
                        it["status"] = "sent" if ok else "failed"
                        it["message"] = msg
                        it["shot"] = shot
                    if ok:
                        ok_n += 1
                        db = core.load_log()
                        db[it["url"]] = {"campaign": campaign, "account": username if mode == "auto" else "",
                                         "status": "submitted", "time": datetime.now().isoformat(timespec="seconds")}
                        core.save_log(db)
                        log(f"Sent {it['url']}")
                    else:
                        fail_n += 1
                        log(f"Failed {it['url']}: {msg}")
                    if i < len(pending) - 1:
                        interruptible_pause(delay)

                if dry:
                    set_phase("done", f"Preview finished. {n} would be sent to “{campaign}”. Nothing was submitted.")
                elif fail_n:
                    set_phase("done", f"Finished: {ok_n} sent, {fail_n} failed. See the problems below.")
                else:
                    set_phase("done", f"All done. {ok_n} sent to “{campaign}”.")
            finally:
                if logged_in and ctx is not None:
                    try:
                        save_state(ctx, "monsterlab")
                    except Exception:
                        pass
                try:
                    browser.close()
                except Exception:
                    pass
    except Cancelled:
        set_phase("cancelled", "Cancelled. Anything already sent stays recorded and won't be sent twice.")
    except Exception as e:
        set_phase("error", friendly(e))
    finally:
        with lock:
            if state["phase"] in BUSY:
                set_phase("error", "Stopped unexpectedly. Try again.")


# ---------- job: log in through a live view of the server's browser ----------
def remote_job(key):
    cancel_flag.clear()
    while not remote_q.empty():
        try:
            remote_q.get_nowait()
        except queue.Empty:
            break
    site = SITES[key]
    try:
        cfg = core.load_config()
        url = cfg["monsterlab_campaigns_url"] if key == "monsterlab" else site["url"]
        with sync_playwright() as p:
            browser = launch(p)
            try:
                ctx = new_ctx(browser, REMOTE_W, REMOTE_H)
                apply_state(ctx, site["file"])
                page = ctx.new_page()
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=45000)
                except Exception as e:
                    log(f"Page was slow to load: {str(e).splitlines()[0][:100]}")
                while True:
                    if cancel_flag.is_set():
                        set_phase("idle", "Cancelled.")
                        return
                    try:
                        cmd = remote_q.get(timeout=0.4)
                    except queue.Empty:
                        cmd = None
                    if cmd:
                        t = cmd.get("type")
                        try:
                            if t == "click":
                                page.mouse.click(float(cmd["x"]), float(cmd["y"]))
                            elif t == "type":
                                text = str(cmd.get("text", ""))[:500]
                                page.keyboard.type(text, delay=25)
                                log(f"Typed {len(text)} characters")
                            elif t == "key" and cmd.get("key") in KEYS:
                                page.keyboard.press(cmd["key"])
                            elif t == "scroll":
                                page.mouse.wheel(0, max(-1200, min(1200, float(cmd.get("dy", 0)))))
                            elif t == "back":
                                page.go_back()
                            elif t == "done":
                                if key == "monsterlab":
                                    ok = any("monsterlab.io" in pg.url and "/login" not in pg.url
                                             and "/signup" not in pg.url for pg in ctx.pages)
                                else:
                                    ok = any(c.get("name") == "sessionid" for c in ctx.cookies("https://www.instagram.com"))
                                if ok:
                                    save_state(ctx, key)
                                    if key == "monsterlab":
                                        set_connected(True)
                                    set_phase("idle", f"{site['name']} is connected and saved.")
                                    return
                                set_phase("remote", f"{site['name']} still isn't logged in. Finish logging in, then tap “I’m logged in”.")
                        except Exception as e:
                            log(f"Action failed: {str(e).splitlines()[0][:100]}")
                    try:
                        shot = page.screenshot(type="jpeg", quality=60)
                        with lock:
                            remote["shot"] = shot
                            remote["url"] = page.url
                    except Exception:
                        pass
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except Exception as e:
        set_phase("error", friendly(e))
    finally:
        with lock:
            if state["phase"] in BUSY:
                set_phase("error", "Stopped unexpectedly. Try again.")


def start_thread(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True).start()


# ---------- state snapshot ----------
def snapshot():
    s = load_settings()
    try:
        cfg = core.load_config()
    except SystemExit:
        cfg = {}
    with lock:
        snap = {
            "phase": state["phase"],
            "message": state["message"],
            "reels": [dict(r) for r in state["reels"]],
            "logs": list(state["logs"][-80:]),
            "remote": {"site": remote["site"], "url": remote["url"]},
        }
    snap["connections"] = {"monsterlab": ml_connected(), "instagram": SITES["instagram"]["file"].exists()}
    campaigns = list(s.get("campaigns", []))
    default = cfg.get("default_campaign", "")
    if default and default.lower() not in [c.lower() for c in campaigns]:
        campaigns.append(default)
    snap["campaigns"] = campaigns
    snap["default_campaign"] = s.get("last_campaign") or default
    db = core.load_log()
    rows = [{"url": u, "label": label_for(u), "account": v.get("account", ""), "campaign": v.get("campaign", ""),
             "time": v.get("time", "")} for u, v in db.items() if v.get("status") == "submitted"]
    rows.sort(key=lambda r: r["time"], reverse=True)
    snap["history"] = rows[:15]
    return snap


# ---------- login protection ----------
def _secret():
    f = DATA / "secret.key"
    if not f.exists():
        f.write_text(secrets.token_hex(32))
        try:
            os.chmod(f, 0o600)
        except Exception:
            pass
    return f.read_text().strip().encode()


SECRET = _secret()
fails = {}
fails_all = []


def _key():
    return SECRET + APP_PASSWORD.encode()


def make_token():
    ts = str(int(time.time()))
    return f"{ts}.{hmac.new(_key(), ts.encode(), hashlib.sha256).hexdigest()}"


def valid_token(tok):
    try:
        ts, sig = tok.split(".", 1)
        good = hmac.compare_digest(sig, hmac.new(_key(), ts.encode(), hashlib.sha256).hexdigest())
        return good and time.time() - int(ts) < SESSION_DAYS * 86400
    except Exception:
        return False


def too_many_fails(ip):
    now = time.time()
    fails[ip] = [t for t in fails.get(ip, []) if now - t < 600]
    fails_all[:] = [t for t in fails_all if now - t < 600]
    return len(fails[ip]) >= 8 or len(fails_all) >= 40


def record_fail(ip):
    fails.setdefault(ip, []).append(time.time())
    fails_all.append(time.time())


# ---------- HTTP ----------
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
}
MAX_BODY = 2_000_000


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _ip(self):
        xff = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        return xff or self.client_address[0]

    def _authed(self):
        raw = self.headers.get("Cookie", "")
        try:
            c = SimpleCookie(raw)
            return COOKIE_NAME in c and valid_token(c[COOKIE_NAME].value)
        except Exception:
            return False

    def _send(self, code, payload, ctype="application/json; charset=utf-8", headers=None):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _cookie(self, token, max_age):
        parts = [f"{COOKIE_NAME}={token}", "Path=/", "HttpOnly", "SameSite=Strict", f"Max-Age={max_age}"]
        if self.headers.get("X-Forwarded-Proto", "").lower() == "https" or os.environ.get("FORCE_SECURE") == "1":
            parts.append("Secure")
        return "; ".join(parts)

    def _json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("too big")
        data = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("not an object")
        return data

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/healthz":
            return self._send(200, b"ok", "text/plain")
        if path in STATIC:
            name, ctype = STATIC[path]
            f = BASE / name
            if not f.exists():
                return self._send(404, {"error": "Not found"})
            return self._send(200, f.read_bytes(), ctype)
        if path == "/api/session":
            return self._send(200, {"authed": self._authed()})
        if not path.startswith("/api/"):
            return self._send(404, {"error": "Not found"})
        if not self._authed():
            return self._send(401, {"error": "Please sign in."})
        if path == "/api/state":
            return self._send(200, snapshot())
        if path == "/api/remote/shot":
            with lock:
                shot = remote["shot"]
            if not shot:
                return self._send(204, b"", "image/jpeg")
            return self._send(200, shot, "image/jpeg")
        if path.startswith("/api/shot/"):
            name = path.rsplit("/", 1)[1]
            f = core.ERROR_DIR / name
            if SHOT_RE.match(name) and f.exists():
                return self._send(200, f.read_bytes(), "image/png")
            return self._send(404, {"error": "Not found"})
        self._send(404, {"error": "Not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if self.headers.get("X-Clipper") != "1":
            return self._send(403, {"error": "Forbidden"})
        try:
            data = self._json()
        except Exception:
            return self._send(400, {"error": "Bad request."})

        if path == "/api/login":
            ip = self._ip()
            if too_many_fails(ip):
                return self._send(429, {"error": "Too many wrong attempts. Try again in 10 minutes."})
            pw = str(data.get("password", ""))
            if hmac.compare_digest(pw.encode(), APP_PASSWORD.encode()):
                return self._send(200, {"ok": True},
                                  headers={"Set-Cookie": self._cookie(make_token(), SESSION_DAYS * 86400)})
            record_fail(ip)
            return self._send(401, {"error": "Wrong password."})

        if path == "/api/logout":
            return self._send(200, {"ok": True}, headers={"Set-Cookie": self._cookie("", 0)})

        if not self._authed():
            return self._send(401, {"error": "Please sign in."})

        if path == "/api/start":
            mode = data.get("mode")
            campaign = str(data.get("campaign", "")).strip()
            dry = bool(data.get("dry_run"))
            username = str(data.get("username", "")).strip().lstrip("@")
            links_text = str(data.get("links", ""))[:20000]
            if mode not in ("auto", "links"):
                return self._send(400, {"error": "Choose how to find the Reels."})
            if not campaign or len(campaign) > 100:
                return self._send(400, {"error": "Enter the campaign name (any part of the title shown on MonsterLab)."})
            if mode == "auto" and not USERNAME_RE.match(username):
                return self._send(400, {"error": "Enter the Instagram username using only letters, numbers, dots and underscores."})
            if mode == "links" and not parse_links(links_text):
                return self._send(400, {"error": "Paste at least one Instagram, TikTok or YouTube video link."})
            if not ml_connected():
                return self._send(400, {"error": "Log in to MonsterLab first (Connections)."})
            if not begin("checking", "Starting…"):
                return self._send(409, {"error": "Something is already running."})
            remember_campaign(campaign)
            start_thread(run_job, mode, username, links_text, campaign, dry)
            return self._send(200, {"ok": True})

        if path == "/api/cancel":
            cancel_flag.set()
            try:
                remote_q.put_nowait({"type": "cancel"})
            except queue.Full:
                pass
            return self._send(200, {"ok": True})

        if path == "/api/remote/start":
            key = data.get("site")
            if key not in SITES:
                return self._send(400, {"error": "Unknown site."})
            if not begin("remote", f"A live view of the server’s browser opened. Log in to {SITES[key]['name']} below, then tap “I’m logged in”."):
                return self._send(409, {"error": "Something is already running."})
            with lock:
                remote["site"] = key
            start_thread(remote_job, key)
            return self._send(200, {"ok": True})

        if path == "/api/remote/cmd":
            with lock:
                active = state["phase"] == "remote"
            if not active:
                return self._send(409, {"error": "No live view is open."})
            if data.get("type") not in ("click", "type", "key", "scroll", "back", "done"):
                return self._send(400, {"error": "Bad command."})
            try:
                remote_q.put_nowait(data)
            except queue.Full:
                return self._send(429, {"error": "Too fast."})
            return self._send(200, {"ok": True})

        if path == "/api/import-login":
            st = data.get("state")
            if not isinstance(st, dict) or not isinstance(st.get("cookies"), list):
                return self._send(400, {"error": "That doesn't look like a Clipdesk login file."})
            dom = SITES["monsterlab"]["domain"]
            st["cookies"] = [c for c in st["cookies"] if isinstance(c, dict) and dom in str(c.get("domain", ""))]
            st["origins"] = [o for o in st.get("origins", []) if isinstance(o, dict) and dom in str(o.get("origin", ""))]
            if not st["cookies"]:
                return self._send(400, {"error": "That file has no MonsterLab login in it."})
            SITES["monsterlab"]["file"].write_text(json.dumps(st), encoding="utf-8")
            try:
                os.chmod(SITES["monsterlab"]["file"], 0o600)
            except Exception:
                pass
            set_connected(True)
            log("MonsterLab login file imported.")
            return self._send(200, {"ok": True})

        self._send(404, {"error": "Not found"})


def main():
    if len(APP_PASSWORD) < 8:
        raise SystemExit("Set the APP_PASSWORD environment variable to a password of at least 8 characters.")
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Clipdesk Mobile is running on port {PORT}. Data folder: {DATA}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")


if __name__ == "__main__":
    main()
