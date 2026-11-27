"""
Everything that talks to Strava.

Two jobs live in this file:

  1. OAuth - the dance that gets PitStop permission to read your activities.
     You send the browser to Strava, Strava sends it back with a `code`,
     and we swap that code for an access token that we store in the database.

  2. Syncing - asking Strava for your recent rides and turning them into
     PitStop rides (which is what ages your components).

The endpoints that the browser calls live in `main.py`; this file only holds
the logic, so `main.py` stays a readable list of routes.
"""

import os
import sqlite3
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv

import database

# Read the .env file sitting next to this code, so STRAVA_CLIENT_ID and
# STRAVA_CLIENT_SECRET become available via os.getenv(). Missing file = no error.
load_dotenv()

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

AUTHORIZE_URL = "https://www.strava.com/oauth/authorize"
TOKEN_URL = "https://www.strava.com/oauth/token"
API_BASE = "https://www.strava.com/api/v3"

# Strava checks the *domain* of the callback URL against the "Authorization
# Callback Domain" of your API application, which should be set to exactly:
#   localhost
# The port and path are not checked, so we build the full callback URL from
# whatever address you actually opened the app on (see main.py). That way it
# keeps working if you ever run uvicorn on a port other than 8000.

# What we ask permission for:
#   activity:read_all - read your activities, including the private ones
#   profile:read_all  - read your profile, which is where the bike list lives
SCOPES = "activity:read_all,profile:read_all"

# Which Strava activity types count as "riding this bike". A hike or a run
# should obviously not wear out your brake pads.
RIDE_TYPES = {
    "Ride",
    "MountainBikeRide",
    "GravelRide",
    "EBikeRide",
    "EMountainBikeRide",
    "VirtualRide",
}

# Indoor rides on a trainer wear the chain but not the tires or brakes, and
# counting them would quietly overstate your wear. We skip them.
INDOOR_TYPES = {"VirtualRide"}


def get_client_id():
    return os.getenv("STRAVA_CLIENT_ID")


def get_client_secret():
    return os.getenv("STRAVA_CLIENT_SECRET")


def is_configured():
    """True once you have put your Strava API credentials into the .env file."""
    return bool(get_client_id() and get_client_secret())


def build_authorize_url(redirect_uri, state):
    """
    The Strava page we send the browser to so you can grant access. `state`
    is opaque to Strava - it just echoes it back on the callback - but it's
    how PitStop knows which of its users started this connection (see
    auth.create_oauth_state) and doubles as the standard OAuth CSRF check.
    """
    params = {
        "client_id": get_client_id(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        # "auto" = don't nag you again once you have already authorized.
        "approval_prompt": "auto",
        "scope": SCOPES,
        "state": state,
    }
    return str(httpx.URL(AUTHORIZE_URL, params=params))


# ---------------------------------------------------------------------------
# Token storage
#
# Strava access tokens expire after ~6 hours. Along with each access token we
# get a refresh token, which never expires and can be traded for a fresh access
# token. So we store both plus the expiry timestamp, and refresh on demand.
# ---------------------------------------------------------------------------

def load_auth(connection, user_id):
    """Return one user's stored Strava connection as a dict, or None if not connected."""
    row = connection.execute(
        "SELECT * FROM strava_auth WHERE user_id = ?", (user_id,)
    ).fetchone()
    return database.row_to_dict(row)


def save_tokens(connection, user_id, token_response, athlete_name=None):
    """
    Write the tokens from a Strava token response into the database, for one
    user. There's at most one row per user, so we overwrite whatever was
    there before for them. When we are only refreshing an expired token,
    `athlete_name` is None and we keep the name that is already stored.
    """
    connection.execute(
        """INSERT INTO strava_auth (user_id, access_token, refresh_token, expires_at, athlete_name)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(user_id) DO UPDATE SET
               access_token  = excluded.access_token,
               refresh_token = excluded.refresh_token,
               expires_at    = excluded.expires_at,
               athlete_name  = COALESCE(excluded.athlete_name, strava_auth.athlete_name)""",
        (
            user_id,
            token_response["access_token"],
            token_response["refresh_token"],
            token_response["expires_at"],
            athlete_name,
        ),
    )
    connection.commit()


def exchange_code_for_tokens(code):
    """
    Step 2 of OAuth: swap the one-time `code` Strava put in the callback URL
    for a real access token. Returns Strava's raw JSON response.
    """
    response = httpx.post(
        TOKEN_URL,
        data={
            "client_id": get_client_id(),
            "client_secret": get_client_secret(),
            "code": code,
            "grant_type": "authorization_code",
        },
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def refresh_tokens(refresh_token):
    """Trade a refresh token for a fresh access token."""
    response = httpx.post(
        TOKEN_URL,
        data={
            "client_id": get_client_id(),
            "client_secret": get_client_secret(),
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def get_access_token(connection, user_id):
    """
    Return a currently valid access token for one user, refreshing it first
    if it is about to expire. Raises StravaNotConnected if they have never
    connected.

    Every call into the Strava API goes through here, so token refreshing is
    something the rest of the code never has to think about.
    """
    user_auth = load_auth(connection, user_id)
    if user_auth is None:
        raise StravaNotConnected()

    now = datetime.now(timezone.utc).timestamp()

    # Refresh a minute early so a token can't expire mid-request.
    if user_auth["expires_at"] <= now + 60:
        fresh = refresh_tokens(user_auth["refresh_token"])
        save_tokens(connection, user_id, fresh)
        return fresh["access_token"]

    return user_auth["access_token"]


class StravaNotConnected(Exception):
    """Raised when we need a token but you haven't connected your account yet."""


# ---------------------------------------------------------------------------
# Reading from the Strava API
# ---------------------------------------------------------------------------

def api_get(access_token, path, params=None):
    """GET one Strava API endpoint and return the parsed JSON."""
    response = httpx.get(
        API_BASE + path,
        headers={"Authorization": "Bearer " + access_token},
        params=params,
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def fetch_athlete(access_token):
    """Your Strava profile. Contains the `bikes` list we use for gear mapping."""
    return api_get(access_token, "/athlete")


def fetch_activities_since(access_token, after_epoch):
    """
    Fetch every activity newer than `after_epoch` (seconds since 1970).

    Strava returns activities one page at a time, so we keep asking for the
    next page until it hands us an empty one.
    """
    activities = []
    page = 1

    while True:
        batch = api_get(
            access_token,
            "/athlete/activities",
            params={"after": after_epoch, "per_page": 200, "page": page},
        )
        if not batch:
            break

        activities.extend(batch)
        page += 1

        # A safety net so a surprise from the API can never spin forever.
        if page > 50:
            break

    return activities


# ---------------------------------------------------------------------------
# Turning Strava activities into PitStop rides
# ---------------------------------------------------------------------------

def date_to_epoch(date_string):
    """Turn a 'YYYY-MM-DD' string from the date picker into a UTC timestamp."""
    parsed = datetime.strptime(date_string, "%Y-%m-%d")
    return int(parsed.replace(tzinfo=timezone.utc).timestamp())


def activity_sport(activity):
    """
    The activity's type. Newer activities have `sport_type` (more specific);
    older ones only have `type`.
    """
    return activity.get("sport_type") or activity.get("type") or ""


def sync_activities(connection, user_id, since_date):
    """
    Import every ride since `since_date` ('YYYY-MM-DD') into this user's
    PitStop bikes.

    An activity only becomes a PitStop ride if all of these hold:
      - it is a bike ride (not a run, hike, swim, ...)
      - it is not an indoor / virtual ride
      - its Strava gear is mapped to one of this user's PitStop bikes
      - we haven't imported it before (rides.strava_activity_id is UNIQUE)

    Everything that gets skipped is counted and reported back, so the UI can
    tell you *why* nothing came in rather than just showing "0 rides".
    """
    access_token = get_access_token(connection, user_id)
    activities = fetch_activities_since(access_token, date_to_epoch(since_date))

    # Map every Strava gear id to the PitStop bike it belongs to, in one query.
    gear_to_bike = {
        row["strava_gear_id"]: row["id"]
        for row in connection.execute(
            "SELECT id, strava_gear_id FROM bikes WHERE user_id = ? AND strava_gear_id IS NOT NULL",
            (user_id,),
        ).fetchall()
    }

    result = {
        "imported": 0,
        "imported_km": 0.0,
        "already_known": 0,
        "not_a_ride": 0,
        "no_gear": 0,
        "unmapped_gear": 0,
        "indoor": 0,
        "unmapped_gear_names": [],
        "latest_date": None,
        "bikes_touched": [],
    }

    touched = set()
    unmapped = set()

    for activity in activities:
        sport = activity_sport(activity)

        if sport not in RIDE_TYPES:
            result["not_a_ride"] += 1
            continue

        if sport in INDOOR_TYPES or activity.get("trainer"):
            result["indoor"] += 1
            continue

        gear_id = activity.get("gear_id")
        if not gear_id:
            result["no_gear"] += 1
            continue

        bike_id = gear_to_bike.get(gear_id)
        if bike_id is None:
            result["unmapped_gear"] += 1
            unmapped.add(gear_id)
            continue

        # Strava reports distance in metres.
        distance_km = round(activity.get("distance", 0) / 1000.0, 2)
        # ...and moving time in seconds. Hours are what suspension services
        # are scheduled by, so we keep them alongside the distance.
        moving_time_hours = round(activity.get("moving_time", 0) / 3600.0, 2)
        # "2026-08-04T17:31:12Z" -> "2026-08-04"
        ride_date = (activity.get("start_date_local") or "")[:10]

        added = add_strava_ride(
            connection,
            bike_id=bike_id,
            distance_km=distance_km,
            moving_time_hours=moving_time_hours,
            trail_name=activity.get("name"),
            date=ride_date,
            strava_activity_id=str(activity["id"]),
            strava_gear_id=gear_id,
        )

        if not added:
            result["already_known"] += 1
            continue

        result["imported"] += 1
        result["imported_km"] += distance_km
        touched.add(bike_id)

        if result["latest_date"] is None or ride_date > result["latest_date"]:
            result["latest_date"] = ride_date

    connection.commit()

    result["imported_km"] = round(result["imported_km"], 1)
    result["bikes_touched"] = sorted(touched)
    result["unmapped_gear_names"] = sorted(unmapped)

    # Remember when we last looked, so the next sync can start from there.
    connection.execute(
        "UPDATE strava_auth SET last_synced_at = datetime('now') WHERE user_id = ?",
        (user_id,),
    )
    if result["latest_date"]:
        connection.execute(
            "UPDATE strava_auth SET last_activity_date = ? WHERE user_id = ?",
            (result["latest_date"], user_id),
        )
    connection.commit()

    return result


def add_strava_ride(connection, bike_id, distance_km, moving_time_hours, trail_name, date,
                    strava_activity_id, strava_gear_id):
    """
    Insert one imported ride. Every task's usage is computed on the fly from
    the rides table (see compute_task_usage in main.py), so inserting the ride
    row is all that's needed to age this bike's maintenance tasks.

    `strava_gear_id` is which Strava bike the activity was actually recorded
    under - kept alongside `bike_id` (which PitStop bike it's mapped to
    *right now*) so that if you later point that gear at a different PitStop
    bike, main.py's link_strava_gear can find every ride that belongs to it
    and move the whole history over, not just rides synced from then on.

    Returns False (and changes nothing) if this activity was already imported.
    We rely on the UNIQUE constraint on rides.strava_activity_id for that,
    which means a double-click on "Sync" can never double-count a ride.
    """
    try:
        connection.execute(
            """INSERT INTO rides
                   (bike_id, distance_km, moving_time_hours, trail_name, date,
                    source, strava_activity_id, strava_gear_id)
               VALUES (?, ?, ?, ?, ?, 'strava', ?, ?)""",
            (bike_id, distance_km, moving_time_hours, trail_name, date,
             strava_activity_id, strava_gear_id),
        )
    except sqlite3.IntegrityError:
        return False

    return True
