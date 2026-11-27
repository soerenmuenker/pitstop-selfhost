"""
Login, sessions, and the Strava OAuth handoff - everything that needs to
know who's using the app. Like strava.py, the logic lives here so main.py
stays a readable list of routes.

PitStop has a single account, created on first start from PITSTOP_USERNAME /
PITSTOP_PASSWORD (see database.py) or with set_password.py. There is no
self-service signup. Logging in gets you a long-lived session cookie rather than
a JWT - simplest thing that works for a same-origin, fetch-based single
page, and it means "log this session out" is just deleting a database row.
"""

import hashlib
import hmac
import secrets

from fastapi import HTTPException, Request

import database

# How long a login lasts before you have to sign in again.
SESSION_LIFETIME_DAYS = 90

# How long an in-flight "connect to Strava" click has to complete the OAuth
# redirect round trip before its state token stops being accepted.
OAUTH_STATE_LIFETIME_MINUTES = 10

SESSION_COOKIE = "pitstop_session"

# PBKDF2 iteration count. 200k is comfortably above OWASP's current
# recommendation for PBKDF2-SHA256 while still being fast enough for a
# Raspberry Pi to hash a login in well under a second.
PBKDF2_ITERATIONS = 200_000


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------

def hash_password(password):
    """
    Turn a plain-text password into a (hash, salt) pair to store - using
    PBKDF2 from the standard library, so there's no extra dependency and
    nothing that needs to be compiled when deploying to an ARM device.
    """
    salt = secrets.token_hex(16)
    return _pbkdf2(password, salt), salt


def verify_password(password, password_hash, password_salt):
    """True if `password` hashes to the stored (password_hash, password_salt)."""
    # Constant-time comparison, so a timing side-channel can't leak how many
    # characters of the hash matched.
    return hmac.compare_digest(_pbkdf2(password, password_salt), password_hash)


def _pbkdf2(password, salt):
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ITERATIONS
    ).hex()


def change_password(connection, user_id, new_password, keep_session_token=None):
    """
    Set a new password for a user, then sign out every *other* session of
    theirs - handy if you're changing it because you suspect someone else
    has your old one. Pass the token of the session making this request as
    `keep_session_token` so changing your own password doesn't also log you
    out.
    """
    password_hash, password_salt = hash_password(new_password)
    connection.execute(
        "UPDATE users SET password_hash = ?, password_salt = ? WHERE id = ?",
        (password_hash, password_salt, user_id),
    )
    if keep_session_token:
        connection.execute(
            "DELETE FROM sessions WHERE user_id = ? AND token != ?",
            (user_id, keep_session_token),
        )
    else:
        connection.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    connection.commit()


def authenticate_user(connection, username, password):
    """Look up a user by username and check their password. None if either is wrong."""
    user = connection.execute(
        "SELECT * FROM users WHERE username = ?", (username,)
    ).fetchone()
    if user is None:
        # Still do the (slow) hash so a wrong username takes as long as a
        # wrong password - otherwise response timing reveals the username.
        _pbkdf2(password, "0" * 32)
        return None
    if not verify_password(password, user["password_hash"], user["password_salt"]):
        return None
    return database.row_to_dict(user)


def mark_login(connection, user_id):
    """
    Stamp `last_login_at` = now. Called right after every successful login
    (see main.py). Nothing reads it; it's just there for your own curiosity.
    """
    connection.execute(
        "UPDATE users SET last_login_at = datetime('now') WHERE id = ?", (user_id,)
    )
    connection.commit()


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def create_session(connection, user_id):
    """Start a new login session for a user and return the token to put in their cookie."""
    token = secrets.token_urlsafe(32)
    connection.execute(
        """INSERT INTO sessions (token, user_id, expires_at)
           VALUES (?, ?, datetime('now', ?))""",
        (token, user_id, f"+{SESSION_LIFETIME_DAYS} days"),
    )
    connection.commit()
    return token


def delete_session(connection, token):
    """Log a session out. Safe to call with a token that's already gone."""
    connection.execute("DELETE FROM sessions WHERE token = ?", (token,))
    connection.commit()


def get_current_user(request: Request):
    """
    FastAPI dependency: resolves the logged-in user from the session cookie,
    or raises 401 if there isn't a valid one. Add `user: dict =
    Depends(auth.get_current_user)` to any route that needs a logged-in
    user - which is nearly all of them; the exceptions are /api/auth/login,
    and the Strava connect/callback pair, which authenticate via the OAuth
    state instead (see create_oauth_state/resolve_oauth_state below).
    """
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(status_code=401, detail="Not logged in.")

    connection = database.get_connection()
    try:
        row = connection.execute(
            """SELECT users.* FROM sessions
                 JOIN users ON users.id = sessions.user_id
                WHERE sessions.token = ? AND sessions.expires_at > datetime('now')""",
            (token,),
        ).fetchone()
    finally:
        connection.close()

    if row is None:
        raise HTTPException(status_code=401, detail="Session expired, please log in again.")

    return database.row_to_dict(row)


def set_session_cookie(response, request, token):
    """
    Attach a session cookie to a response.

    `secure` is only set when the request itself arrived over HTTPS, so
    local `http://localhost` development keeps working. In production this
    app sits behind the Cloudflare Tunnel, which talks plain HTTP to the
    container but sets `X-Forwarded-Proto: https` - uvicorn needs to be
    started with `--proxy-headers` (see the Dockerfile) for
    `request.url.scheme` to reflect that correctly instead of always
    reading "http".
    """
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        max_age=SESSION_LIFETIME_DAYS * 24 * 60 * 60,
        path="/",
    )


def clear_session_cookie(response):
    response.delete_cookie(SESSION_COOKIE, path="/")


# ---------------------------------------------------------------------------
# Strava OAuth handoff
#
# Strava's redirect back to us (see /api/strava/callback in main.py) is a
# plain top-level browser navigation it controls, not a fetch call we make -
# so rather than lean on cookies being present at that point, we thread
# "which PitStop user started this" through the OAuth `state` parameter,
# which is also the standard mechanism for preventing a forged callback.
# ---------------------------------------------------------------------------

def create_oauth_state(connection, user_id):
    """Mint a one-time token identifying who just clicked "Connect with Strava"."""
    state = secrets.token_urlsafe(24)
    connection.execute(
        "INSERT INTO oauth_states (state, user_id) VALUES (?, ?)",
        (state, user_id),
    )
    connection.commit()
    return state


def resolve_oauth_state(connection, state):
    """
    Look up and consume a state token from create_oauth_state. Returns the
    user_id it belongs to, or None if it's unknown, already used, or older
    than OAUTH_STATE_LIFETIME_MINUTES.
    """
    row = connection.execute(
        """SELECT user_id FROM oauth_states
            WHERE state = ? AND created_at > datetime('now', ?)""",
        (state, f"-{OAUTH_STATE_LIFETIME_MINUTES} minutes"),
    ).fetchone()

    # Single-use: delete it regardless of whether it matched, so a replayed
    # or expired state can never be accepted on a second attempt.
    connection.execute("DELETE FROM oauth_states WHERE state = ?", (state,))
    connection.commit()

    return row["user_id"] if row else None
