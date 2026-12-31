"""Sign-in for the manager: accounts, single sign-on (OpenID Connect) and roles.

Off until the first admin account is made at /accounts. Then every address needs
a sign-in. An admin can use everything. A viewer gets one read-only page and
nothing else: gate() refuses by default, so a new address is admin-only.

With KSM_REQUIRE_SIGN_IN=1 (Docker and LXC set it) nothing works before that
account exists, and making it takes the setup code from setup_code().

Locked out? On the computer the manager runs on:   python auth.py reset
"""

import base64
import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from flask import Blueprint, jsonify, make_response, redirect, render_template_string, request
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

import api_v1
import core_v10
import server_types

try:        # passkeys are optional; without the library their buttons do not show
    import webauthn
    from webauthn.helpers import base64url_to_bytes, bytes_to_base64url, structs
    from webauthn.helpers.exceptions import WebAuthnException
except ImportError:
    webauthn = None

AUTH_FILE = os.path.join(core_v10.APP_CONFIG_DIR, "accounts.json")
SETUP_FILE = os.path.join(core_v10.APP_CONFIG_DIR, "setup-code.txt")
REQUIRED = os.environ.get("KSM_REQUIRE_SIGN_IN") == "1"
COOKIE, SSO_COOKIE = "ksm_signin", "ksm_sso"
PASSWORD_DAYS, SSO_HOURS = 30, 12      # SSO is short, so that removing someone there takes effect
WINDOW, PER_NAME, PER_ADDRESS = 15 * 60, 8, 30
USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{1,31}")
ROLES = ("admin", "viewer")
VIEWER_PATHS = ("/", "/api/view", "/account", "/auth/me", "/auth/password", "/auth/code",
                "/auth/passkey/new", "/auth/passkey/add", "/auth/passkey/remove")
PUBLIC_PATHS = ("/login", "/auth/login", "/auth/logout", "/auth/sso", "/auth/sso/callback",
                "/auth/passkey/ask", "/auth/passkey/login")
DOWNLOADS = ("/api/worlds/download_export", "/api/modpacks/download")

_lock = threading.RLock()
_fails: dict = {}
_NO_ONE = generate_password_hash("nobody")      # makes an unknown name as slow as a wrong password

bp = Blueprint("auth", __name__)
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "_signin.html"), encoding="utf-8") as _f:
    PAGE = _f.read()


# ── Storage ──────────────────────────────────────────────────────────────────

def _load():
    """The accounts file. A damaged one stops the request: it must never read as "sign-in is off"."""
    try:
        with _lock, open(AUTH_FILE, encoding="utf-8") as f:    # Windows cannot replace a file being read
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    return {"key": "", "users": {}, "sso": {}, "keys": {}, **data}


def _save(data):
    os.makedirs(os.path.dirname(AUTH_FILE), exist_ok=True)
    tmp = AUTH_FILE + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    # Only this user may read it: it holds password hashes and the SSO secret.
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, AUTH_FILE)


def enabled():
    return bool(_load()["users"])


def setup_code():
    """The code that makes the first admin account. Only someone with access to the computer can read it."""
    with _lock:
        if not os.path.exists(SETUP_FILE):
            os.makedirs(os.path.dirname(SETUP_FILE), exist_ok=True)
            with os.fdopen(os.open(SETUP_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
                f.write("-".join(secrets.token_hex(2) for _ in range(4)))
        with open(SETUP_FILE) as f:
            return f.read().strip()


# ── Who is asking ────────────────────────────────────────────────────────────

def _signer(data, salt):
    return URLSafeTimedSerializer(data["key"], salt=salt)


def who():
    """The signed-in person as {name, role, sso}, or None."""
    data = _load()
    if not data["users"]:
        return None
    try:
        s = _signer(data, "signin").loads(request.cookies.get(COOKIE, ""), max_age=PASSWORD_DAYS * 86400)
        if s.get("sso"):
            sso = data["sso"]
            if not sso or s["v"] != sso["v"] or time.time() - s["at"] > SSO_HOURS * 3600:
                return None
            return {"name": s["u"], "role": s["role"], "sso": True}
        user = data["users"][s["u"]]
        return {"name": s["u"], "role": user["role"], "sso": False} if user["v"] == s["v"] else None
    except (BadData, KeyError, TypeError):
        return None


def _https():
    return request.is_secure or request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https"


def _set_cookie(response, name, data, salt, value, seconds):
    response.set_cookie(name, _signer(data, salt).dumps(value), max_age=seconds,
                        httponly=True, samesite="Lax", secure=_https())
    return response


def _say(reason, status=400):
    return jsonify({"success": False, "reason": reason}), status


def gate():
    """Runs before every request. Refuses unless a rule here allows it."""
    # Another website must not be able to press buttons here, signed in or not.
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("Origin")
        here = (request.host, request.headers.get("X-Forwarded-Host"))
        if origin and urllib.parse.urlsplit(origin).netloc not in here:
            return _say("This request came from another website", 403)
    if not enabled():
        if not REQUIRED or request.path == "/accounts" or (request.path, request.method) == ("/auth/users", "POST"):
            return None
        if request.path.startswith(("/api/", "/auth/")):
            return _say("Make the admin account first", 401)
        return redirect("/accounts")
    if request.path in PUBLIC_PATHS:
        return None
    if request.headers.get("Authorization", "").startswith("Bearer "):      # a program, never a person
        role = key_role(request.headers["Authorization"][7:].strip())
        if role is None:
            print(f"[sign-in] unknown key from {request.remote_addr}")
            return _say("That key does not work", 401)
        return None if api_v1.allows(role, request.path, request.method) else _say("This key may not do that", 403)
    me = who()
    if me is None:
        if request.path.startswith(("/api/", "/auth/")):
            return jsonify({"success": False, "reason": "Sign in first", "signin": True}), 401
        return redirect("/login")
    if me["role"] != "admin" and request.path not in VIEWER_PATHS:
        return _say("Your account can look, but not change anything", 403)
    # A link here from another website would arrive with the sign-in cookie.
    if (request.path.startswith("/api/") and request.path not in DOWNLOADS
            and "text/html" in request.headers.get("Accept", "")):
        return _say("Open the manager's page to do this", 403)
    return None


# ── Passwords, codes, lockout ────────────────────────────────────────────────

def _password_problem(password):
    if not isinstance(password, str) or len(password) < 10:
        return "Use a password of at least 10 characters"
    return "That password is too long" if len(password) > 200 else None


def _code_at(secret, step):
    mac = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    at = mac[-1] & 15
    return f"{(struct.unpack('>I', mac[at:at + 4])[0] & 0x7fffffff) % 1000000:06d}"


def _code_step(secret, code, last):
    """The time step this authenticator code belongs to, or None. A code works once."""
    code = re.sub(r"\D", "", str(code or ""))
    now = int(time.time() // 30)
    return next((s for s in (now, now - 1, now + 1)
                 if s > last and hmac.compare_digest(_code_at(secret, s), code)), None)


def _blocked(*limits):
    """limits: (key, how many). True if any has had that many failures lately."""
    now = time.time()
    with _lock:
        for k in [k for k, times in _fails.items() if now - times[-1] > WINDOW]:
            del _fails[k]
        return any(len([t for t in _fails.get(k, []) if now - t < WINDOW]) >= n for k, n in limits)


def _failed(*keys):
    with _lock:
        for k in keys:
            _fails[k] = _fails.get(k, [])[-PER_ADDRESS:] + [time.time()]


def _body():
    b = request.get_json(silent=True)
    return b if isinstance(b, dict) else {}


def _signed_in(data, name):
    user = data["users"][name]
    return _set_cookie(jsonify({"success": True}), COOKIE, data, "signin",
                       {"u": name, "v": user["v"]}, PASSWORD_DAYS * 86400)


def _new_user(role, password):
    return {"role": role, "password": generate_password_hash(password), "v": secrets.token_hex(8),
            "code": "", "code_step": 0, "handle": secrets.token_hex(16), "passkeys": []}


@bp.post("/auth/login")
def login():
    b = _body()
    name = str(b.get("username") or "").strip().lower()[:40]
    limits = (("name:" + name, PER_NAME), ("from:" + str(request.remote_addr), PER_ADDRESS))
    if _blocked(*limits):
        return _say("Too many tries. Wait 15 minutes", 429)
    with _lock:
        data = _load()
        user = data["users"].get(name)
        ok = check_password_hash(user["password"] if user else _NO_ONE, str(b.get("password") or "")) and user
        if ok and user["code"]:
            if not b.get("code"):
                return jsonify({"success": False, "code": True, "reason": "Type the code from your authenticator app"})
            step = _code_step(user["code"], b["code"], user["code_step"])
            ok = step is not None
            if ok:
                user["code_step"] = step
                _save(data)
        if not ok:
            _failed(*(k for k, _ in limits))
            print(f"[sign-in] failed for {name!r} from {request.remote_addr}")
            return _say("That username, password or code did not work", 401)
        return _signed_in(data, name)


@bp.post("/auth/logout")
def logout():
    r = jsonify({"success": True})
    r.delete_cookie(COOKIE)
    return r


# ── My account ───────────────────────────────────────────────────────────────

@bp.get("/auth/me")
def me():
    person = who()
    if person and not person["sso"]:
        user = _load()["users"][person["name"]]
        person["code"] = bool(user["code"])
        person["passkeys"] = [{k: x[k] for k in ("id", "name", "origin", "added")} for x in user["passkeys"]]
    return jsonify({"enabled": enabled(), "me": person, "passkeys": bool(webauthn)})


def _my_user(data, b):
    """(name, user, error). Changing your account needs your password again."""
    person = who()
    if not person or person["sso"]:
        return None, None, _say("Your account lives in your single sign-on", 400)
    name, user = person["name"], data["users"][person["name"]]
    if _blocked(("name:" + name, PER_NAME)):
        return None, None, _say("Too many tries. Wait 15 minutes", 429)
    if not check_password_hash(user["password"], str(b.get("password") or "")):
        _failed("name:" + name)
        return None, None, _say("That is not your current password", 401)
    return name, user, None


@bp.post("/auth/password")
def change_password():
    b = _body()
    with _lock:
        data = _load()
        name, user, error = _my_user(data, b)
        problem = error or ((p := _password_problem(b.get("new"))) and _say(p))
        if problem:
            return problem
        user.update(password=generate_password_hash(b["new"]), v=secrets.token_hex(8))   # signs out elsewhere
        _save(data)
        return _signed_in(data, name)


@bp.post("/auth/code")
def change_code():
    """No secret: make one. With secret and code: turn it on. With off: turn it off."""
    b = _body()
    with _lock:
        data = _load()
        name, user, error = _my_user(data, b)
        if error:
            return error
        if b.get("off"):
            user.update(code="", code_step=0)
        elif not b.get("secret"):
            secret = base64.b32encode(secrets.token_bytes(20)).decode()
            return jsonify({"success": True, "secret": secret, "link":
                            f"otpauth://totp/Kellex:{name}?secret={secret}&issuer=Kellex"})
        else:
            secret = str(b["secret"])
            if not re.fullmatch(r"[A-Z2-7]{32}", secret):
                return _say("Start again")
            step = _code_step(secret, b.get("code"), 0)
            if step is None:
                return _say("That code did not match. Check the phone's clock and try the newest code", 401)
            user.update(code=secret, code_step=step)
        _save(data)
        return jsonify({"success": True})


# ── Passkeys ─────────────────────────────────────────────────────────────────

_asked: dict = {}       # challenge -> (whose, when). Each works once


def _ask(whose):
    challenge = secrets.token_bytes(32)
    with _lock:
        for c in [c for c, (_, at) in _asked.items() if time.time() - at > 300]:
            del _asked[c]
        if len(_asked) >= 1000:
            del _asked[next(iter(_asked))]
        _asked[challenge] = (whose, time.time())
    return challenge


def _answered(credential, whose):
    """The challenge this answer is for, if it was asked of `whose` and not used yet."""
    try:
        said = json.loads(base64url_to_bytes(credential["response"]["clientDataJSON"]))
        challenge = base64url_to_bytes(said["challenge"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    with _lock:
        asked = _asked.pop(challenge, None)
    return challenge if asked and asked[0] == whose and time.time() - asked[1] <= 300 else None


def _origin():
    """The page's own address, which gate() has checked. A passkey only works at the one it was made on."""
    origin = request.headers.get("Origin", "")
    u = urllib.parse.urlsplit(origin)
    named = u.hostname and not re.fullmatch(r"[\d.]+|.*:.*", u.hostname)
    return (origin, u.hostname) if named and (u.scheme == "https" or u.hostname == "localhost") else (None, None)


def _options(options):
    return jsonify({"success": True, "options": json.loads(webauthn.options_to_json(options))})


def _no_passkeys():
    if not webauthn:
        return _say("Passkeys need one more part. On the manager's computer, run: python -m pip install webauthn")
    if not _origin()[0]:
        return _say("Passkeys need the manager's https:// name, not a number address")
    return None


@bp.post("/auth/passkey/new")
def passkey_new():
    problem = _no_passkeys()
    if problem:
        return problem
    with _lock:
        name, user, error = _my_user(_load(), _body())
    if error:
        return error
    return _options(webauthn.generate_registration_options(
        rp_id=_origin()[1], rp_name=core_v10.get_site_name(), user_name=name, user_id=bytes.fromhex(user["handle"]),
        challenge=_ask("new:" + name),
        exclude_credentials=[structs.PublicKeyCredentialDescriptor(id=base64url_to_bytes(x["id"])) for x in user["passkeys"]],
        authenticator_selection=structs.AuthenticatorSelectionCriteria(
            resident_key=structs.ResidentKeyRequirement.REQUIRED,
            user_verification=structs.UserVerificationRequirement.REQUIRED)))


@bp.post("/auth/passkey/add")
def passkey_add():
    problem = _no_passkeys()
    if problem:
        return problem
    b, person, (origin, host) = _body(), who(), _origin()
    if not person or person["sso"]:
        return _say("Your account lives in your single sign-on")
    credential = b.get("credential")
    challenge = _answered(credential, "new:" + person["name"])
    if not challenge:
        return _say("That took too long. Try again")
    try:
        new = webauthn.verify_registration_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=host, expected_origin=origin,
            require_user_verification=True)
    except (WebAuthnException, ValueError, KeyError, TypeError):
        return _say("That passkey did not work")
    with _lock:
        data = _load()
        if any(x["id"] == bytes_to_base64url(new.credential_id) for u in data["users"].values() for x in u["passkeys"]):
            return _say("That passkey is already here")
        data["users"][person["name"]]["passkeys"].append({
            "id": bytes_to_base64url(new.credential_id), "key": bytes_to_base64url(new.credential_public_key),
            "count": new.sign_count, "origin": origin, "name": str(b.get("name") or "").strip()[:40] or "Passkey",
            "added": datetime.date.today().isoformat()})
        _save(data)
    return jsonify({"success": True})


@bp.post("/auth/passkey/remove")
def passkey_remove():
    b = _body()
    with _lock:
        data = _load()
        name, user, error = _my_user(data, b)
        if error:
            return error
        user["passkeys"] = [x for x in user["passkeys"] if x["id"] != b.get("id")]
        user["v"] = secrets.token_hex(8)        # a lost phone must not stay signed in
        _save(data)
        return _signed_in(data, name)


@bp.post("/auth/passkey/ask")
def passkey_ask():
    return _no_passkeys() or _options(webauthn.generate_authentication_options(
        rp_id=_origin()[1], challenge=_ask("login"),
        user_verification=structs.UserVerificationRequirement.REQUIRED))


@bp.post("/auth/passkey/login")
def passkey_login():
    """No authenticator code is asked: a passkey already proves the device and its owner's face, finger or PIN."""
    problem = _no_passkeys()
    if problem:
        return problem
    address = "from:" + str(request.remote_addr)
    if _blocked((address, PER_ADDRESS)):
        return _say("Too many tries. Wait 15 minutes", 429)
    credential, origin = _body().get("credential"), _origin()[0]
    challenge = _answered(credential, "login")
    with _lock:
        data = _load()
        name, key = next(((n, x) for n, u in data["users"].items() for x in u["passkeys"]
                          if challenge and x["id"] == credential.get("id") and x["origin"] == origin), (None, None))
        try:
            if not key:
                raise ValueError("unknown passkey")
            done = webauthn.verify_authentication_response(
                credential=credential, expected_challenge=challenge, expected_rp_id=_origin()[1], expected_origin=origin,
                credential_public_key=base64url_to_bytes(key["key"]), credential_current_sign_count=key["count"],
                require_user_verification=True)
        except (WebAuthnException, ValueError, KeyError, TypeError):
            _failed(address)
            return _say("That passkey did not work here", 401)
        key["count"] = done.new_sign_count
        _save(data)
        return _signed_in(data, name)


# ── Everyone's accounts (admins; gate() enforces it) ─────────────────────────

@bp.get("/auth/users")
def users():
    data = _load()
    sso = {k: v for k, v in data["sso"].items() if k not in ("client_secret", "v")}
    return jsonify({"users": [{"name": n, "role": u["role"], "code": bool(u["code"])}
                              for n, u in sorted(data["users"].items())],
                    "sso": sso, "sso_secret_saved": bool(data["sso"].get("client_secret")),
                    "keys": [{"id": i, **{k: x[k] for k in ("name", "role", "added")}}
                             for i, x in sorted(data["keys"].items(), key=lambda x: x[1]["name"].lower())]})


@bp.post("/auth/users")
def save_user():
    """Make an account, or change one's role or password. The very first one turns sign-in on."""
    b = _body()
    name, role = str(b.get("username") or "").strip().lower(), b.get("role")
    with _lock:
        data = _load()
        first, user = not data["users"], data["users"].get(name)
        if first:
            address = "from:" + str(request.remote_addr)
            if REQUIRED:
                if _blocked((address, PER_ADDRESS)):
                    return _say("Too many tries. Wait 15 minutes", 429)
                if not hmac.compare_digest(str(b.get("setup") or "").strip().lower().encode(), setup_code().encode()):
                    _failed(address)
                    return _say("That is not the setup code", 401)
            role = "admin"
            data["key"] = secrets.token_urlsafe(48)
        if role not in ROLES:
            return _say("Pick admin or viewer")
        if not user and not USERNAME.fullmatch(name):
            return _say("Username: 2 to 32 letters, numbers, dots, dashes or underscores")
        if b.get("new") and user:
            return _say("That username is taken")
        if not user or b.get("password"):
            problem = _password_problem(b.get("password"))
            if problem:
                return _say(problem)
        if user and user["role"] == "admin" and role != "admin" and _admins(data) == [name]:
            return _say("This is the only admin. Make another one first")
        if not user or b.get("password"):
            data["users"][name] = _new_user(role, b["password"])
        else:
            user["role"] = role
        _save(data)
        if first and os.path.exists(SETUP_FILE):
            os.remove(SETUP_FILE)
        me_ = None if first else who()
        if first or (me_ is None and b.get("password")):    # signed in as the account just changed
            return _signed_in(data, name)
        return jsonify({"success": True})


def _admins(data):
    return [n for n, u in data["users"].items() if u["role"] == "admin"]


@bp.post("/auth/users/remove")
def remove_user():
    name = str(_body().get("username") or "")
    with _lock:
        data = _load()
        if name not in data["users"]:
            return _say("There is no such account")
        if _admins(data) == [name]:
            return _say("This is the only admin. Make another one first")
        del data["users"][name]
        _save(data)
    return jsonify({"success": True})


# ── Keys for other programs ──────────────────────────────────────────────────

def _key_hash(key):
    return hashlib.sha256(key.encode()).hexdigest()     # a key is long and random, so this is enough


def key_role(key):
    """What this key may do, or None if there is no such key."""
    found = _load()["keys"].get(key.split("_")[1] if re.fullmatch(r"ksm_[0-9a-f]{8}_[\w-]{43}", key) else "")
    return found["role"] if found and hmac.compare_digest(found["hash"], _key_hash(key)) else None


@bp.post("/auth/keys")
def add_key():
    """Make a key. This is the only time it can be read: only its hash is saved."""
    b = _body()
    name = " ".join(str(b.get("name") or "").split())[:40]
    if not name:
        return _say("Say which program it is for")
    if b.get("role") not in api_v1.SCOPES:
        return _say("Pick what the key may do")
    with _lock:
        data = _load()
        if not data["users"]:
            return _say("Turn on sign-in first. Without it, no key is needed")
        i = secrets.token_hex(4)
        key = f"ksm_{i}_{secrets.token_urlsafe(32)}"
        data["keys"][i] = {"name": name, "role": b["role"], "hash": _key_hash(key), "added": datetime.date.today().isoformat()}
        _save(data)
    return jsonify({"success": True, "key": key})


@bp.post("/auth/keys/remove")
def remove_key():
    with _lock:
        data = _load()
        if data["keys"].pop(str(_body().get("id") or ""), None) is None:
            return _say("There is no such key")
        _save(data)
    return jsonify({"success": True})


# ── Single sign-on (OpenID Connect) ──────────────────────────────────────────

class SsoError(Exception):
    """A message for the person signing in."""


def _secure_url(url):
    u = urllib.parse.urlsplit(str(url or ""))
    return u.scheme == "https" and u.netloc or u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):      # a redirect could carry the secret elsewhere
        return None


def _fetch(url, form=None, headers=None):
    if not _secure_url(url):
        raise SsoError(f"The sign-on service must use https: {url}")
    q = urllib.request.Request(url, urllib.parse.urlencode(form).encode() if form else None,
                               {"Accept": "application/json", "User-Agent": "KellexServerManager/1.0", **(headers or {})})
    try:
        with urllib.request.build_opener(_NoRedirect).open(q, timeout=15) as r:
            return json.loads(r.read(1 << 20))
    except urllib.error.HTTPError as e:
        raise SsoError(f"The sign-on service answered with error {e.code}") from e
    except (OSError, ValueError) as e:
        raise SsoError(f"Could not reach the sign-on service: {e}") from e


def _discover(issuer):
    found = _fetch(issuer.rstrip("/") + "/.well-known/openid-configuration")
    if str(found.get("issuer", "")).rstrip("/") != issuer.rstrip("/"):
        raise SsoError(f"The sign-on service calls itself {found.get('issuer')}. Use that as the address")
    for k in ("authorization_endpoint", "token_endpoint"):
        if not _secure_url(found.get(k)):
            raise SsoError("The sign-on service must use https")
    return found


@bp.post("/auth/sso/settings")
def save_sso():
    b = _body()
    with _lock:
        data = _load()
        if not data["users"]:
            return _say("Make an admin account first. It is your way in if single sign-on breaks")
        if b.get("off"):
            data["sso"] = {}
            _save(data)
            return jsonify({"success": True})
        old = data["sso"]
        sso = {k: str(b.get(k) or "").strip() for k in ("issuer", "client_id", "client_secret", "url", "admins", "viewers")}
        sso["url"] = sso["url"].rstrip("/")
        if not sso["client_secret"] and sso["issuer"] == old.get("issuer"):
            sso["client_secret"] = old.get("client_secret", "")
        if not sso["issuer"] or not sso["client_id"]:
            return _say("The address and client ID are needed")
        if urllib.parse.urlsplit(sso["url"]).scheme not in ("http", "https"):
            return _say("Type this manager's own address, starting with https://")
        if not sso["admins"] and not sso["viewers"]:
            return _say("Say who may sign in, or nobody can")
        if "*" in _names(sso["admins"]):
            return _say("* is only for viewers. Name your admins")
        try:
            _discover(sso["issuer"])
        except SsoError as e:
            return _say(str(e))
        sso["v"] = secrets.token_hex(8)     # signs out everyone who came through the old settings
        data["sso"] = sso
        _save(data)
    return jsonify({"success": True})


def _names(text):
    return {x.strip().lower() for x in re.split(r"[,\n]", text) if x.strip()}


def _role_for(sso, claims):
    """The role from a verified email or a group. A username alone is not trusted: people can change it."""
    mine = claims.get("groups") or []
    mine = {str(g).lower() for g in ([mine] if isinstance(mine, str) else mine)}
    if claims.get("email") and claims.get("email_verified") in (True, "true"):
        mine.add(str(claims["email"]).lower())
    if mine & _names(sso["admins"]):
        return "admin"
    viewers = _names(sso["viewers"])
    return "viewer" if "*" in viewers or mine & viewers else None


@bp.get("/auth/sso")
def sso_start():
    data = _load()
    sso = data["sso"]
    if not sso:
        return redirect("/login")
    try:
        found = _discover(sso["issuer"])
    except SsoError as e:
        return _login_page(str(e))
    trip = {"state": secrets.token_urlsafe(24), "nonce": secrets.token_urlsafe(24), "check": secrets.token_urlsafe(48)}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(trip["check"].encode()).digest()).rstrip(b"=").decode()
    url = found["authorization_endpoint"]
    query = urllib.parse.urlencode({
        "response_type": "code", "client_id": sso["client_id"], "redirect_uri": sso["url"] + "/auth/sso/callback",
        "scope": "openid email profile" + (" groups" if "groups" in found.get("scopes_supported", []) else ""),
        "state": trip["state"], "nonce": trip["nonce"], "code_challenge": challenge, "code_challenge_method": "S256"})
    return _set_cookie(redirect(url + ("&" if "?" in url else "?") + query), SSO_COOKIE, data, "sso", trip, 600)


def _claims(sso, trip, code):
    found = _discover(sso["issuer"])
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": sso["url"] + "/auth/sso/callback",
            "client_id": sso["client_id"], "code_verifier": trip["check"]}
    headers = {}
    if sso["client_secret"]:
        if "client_secret_basic" in found.get("token_endpoint_auth_methods_supported", ["client_secret_basic"]):
            pair = ":".join(urllib.parse.quote(sso[k], safe="") for k in ("client_id", "client_secret"))
            headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
        else:
            form["client_secret"] = sso["client_secret"]
    got = _fetch(found["token_endpoint"], form, headers)
    try:
        middle = got["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(middle + "=" * (-len(middle) % 4)))
        # The signature is not checked, and need not be: the token came straight from
        # the service over https (OpenID Connect Core 3.1.3.7, rule 6).
        audience = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
        good = (claims["iss"] == found["issuer"] and sso["client_id"] in audience
                and claims.get("azp", sso["client_id"]) == sso["client_id"] and claims["exp"] > time.time() - 60
                and hmac.compare_digest(str(claims["nonce"]), trip["nonce"]) and claims["sub"])
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as e:
        raise SsoError("The sign-on service sent an answer the manager cannot read") from e
    if not good:
        raise SsoError("The sign-on service's answer was not meant for this sign-in. Try again")
    if found.get("userinfo_endpoint") and got.get("access_token"):
        more = _fetch(found["userinfo_endpoint"], headers={"Authorization": "Bearer " + got["access_token"]})
        if more.get("sub") == claims["sub"]:
            claims = {**more, **claims}
    return claims


@bp.get("/auth/sso/callback")
def sso_callback():
    data = _load()
    sso = data["sso"]
    try:
        if not sso:
            raise SsoError("Single sign-on is off")
        try:
            trip = _signer(data, "sso").loads(request.cookies.get(SSO_COOKIE, ""), max_age=600)
        except BadData:
            raise SsoError("That took too long. Try again") from None
        if not hmac.compare_digest(request.args.get("state", ""), trip["state"]):
            raise SsoError("That sign-in was not started here. Try again")
        if not request.args.get("code"):
            raise SsoError("The sign-on service said no: " + request.args.get("error", "no reason given")[:80])
        claims = _claims(sso, trip, request.args["code"])
        role = _role_for(sso, claims)
        if not role:
            raise SsoError("You signed in, but your account is not on the list for this manager. "
                           "It needs a listed group, or a listed email the service marks as verified")
    except SsoError as e:
        response = _login_page(str(e))
    else:
        name = str(claims.get("preferred_username") or claims.get("name") or claims.get("email") or claims["sub"])[:60]
        response = _set_cookie(redirect("/"), COOKIE, data, "signin",
                               {"u": name, "sso": True, "role": role, "v": sso["v"], "at": int(time.time())},
                               SSO_HOURS * 3600)
    response.delete_cookie(SSO_COOKIE)
    return response


# ── Pages ────────────────────────────────────────────────────────────────────

def _page(name, **values):
    r = make_response(render_template_string(PAGE, page=name, site_name=core_v10.get_site_name(), me=who(), **values))
    r.headers["X-Frame-Options"] = "SAMEORIGIN"      # Settings > Sign-in shows them in a frame
    r.headers["Cache-Control"] = "no-store"
    return r


def _login_page(problem=""):
    data = _load()
    host = urllib.parse.urlsplit("//" + (request.headers.get("X-Forwarded-Host") or request.host)).netloc
    passkeys = webauthn and any(urllib.parse.urlsplit(x["origin"]).netloc == host
                                for u in data["users"].values() for x in u["passkeys"])
    return _page("login", problem=problem, sso=bool(data["sso"]), passkeys=passkeys)


@bp.get("/login")
def login_page():
    return redirect("/") if who() or not enabled() else _login_page()


@bp.get("/account")
def account_page():
    return _page("account") if who() else redirect("/accounts")      # nobody has one until sign-in is on


@bp.get("/accounts")
def accounts_page():
    if REQUIRED and not enabled():
        setup_code()        # after a reset there is none yet
    return _page("accounts", enabled=enabled(), required=REQUIRED, setup_file=SETUP_FILE)


def view_page():
    return _page("view")


@bp.get("/api/view")
def view():
    """All a viewer may know. No addresses, paths, console or settings."""
    out, week = [], {}
    first_day = (datetime.date.today() - datetime.timedelta(days=6)).isoformat()
    for p in core_v10.list_profiles_ordered():
        running = core_v10.get_v10_server_status(p["id"])["state"] == "running"
        backups = core_v10.list_v10_backups(p["id"])
        since = dict(core_v10._v10_open_sessions.get(p["id"], {}))
        version = (p.get("runtime") or {}).get("mc_version") or ""
        out.append({"name": p["name"], "running": running,
                    "kind": f"{server_types.LOADERS.get(server_types.loader_of(p), 'Bedrock')} {version}".strip(),
                    "players": [{"name": n, "since": since.get(n, "")[:5]}
                                for n in core_v10.get_v10_online_players(p["id"])] if running else [],
                    "room": core_v10.get_v10_server_properties(p["id"])["props"].get("max-players"),
                    "last_backup": backups[0]["mtime_iso"] if backups else None})
        for name, h in core_v10._v10_load_player_history(p["id"]).items():
            minutes = sum(s.get("minutes", 0) for s in h.get("sessions", []) if s.get("date", "") >= first_day)
            if minutes:
                week[name] = week.get(name, 0) + minutes
    return jsonify({"servers": out, "week": [{"name": n, "minutes": m}
                                             for n, m in sorted(week.items(), key=lambda x: (-x[1], x[0]))]})


def reset():
    """Forget every account. The servers and worlds are not touched."""
    if os.path.exists(AUTH_FILE):
        os.replace(AUTH_FILE, AUTH_FILE + ".old")
    print("Sign-in is off. Open the manager and make a new admin account now:\n"
          "until you do, anyone who can reach it can use it.\n"
          f"If it asks for a setup code, open its page first. The code is then in {SETUP_FILE}")


if __name__ == "__main__":
    if sys.argv[1:] != ["reset"]:
        sys.exit(__doc__)
    reset()
