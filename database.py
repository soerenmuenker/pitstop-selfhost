"""
Database helpers for PitStop.

We use Python's built-in `sqlite3` module with plain SQL - no ORM, nothing to learn
beyond regular SQL. Everything lives in a single file called `pitstop.db` that sits
next to this Python file by default (see DB_PATH below for how to move it).
"""

import sqlite3
import os

from dotenv import load_dotenv

# Read .env here too (strava.py also does this) rather than relying on it
# having been loaded first: DB_PATH below is computed the moment this module
# is imported, which can happen before strava.py if something else imports
# database.py first (see auth.py) - without this, a PITSTOP_DB_PATH set only
# in .env would silently be ignored.
load_dotenv()

# Absolute path to the database file. PITSTOP_DB_PATH lets a deployment point
# this at a mounted volume (e.g. Docker) instead; if it's not set we fall
# back to the file sitting next to this code, same as before.
DB_PATH = os.getenv("PITSTOP_DB_PATH") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "pitstop.db"
)


def get_connection():
    """
    Open a new connection to the SQLite database file.

    `row_factory = sqlite3.Row` makes query results behave like dictionaries,
    so we can write row["name"] instead of row[1]. That makes the rest of the
    code much easier to read.

    Remember to close the connection when you're done (see `main.py`).
    """
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def row_to_dict(row):
    """Convert a single sqlite3.Row into a plain dict (which FastAPI can turn into JSON)."""
    return dict(row) if row is not None else None


def rows_to_list(rows):
    """Convert a list of sqlite3.Row objects into a list of plain dicts."""
    return [dict(row) for row in rows]


def delete_bike_data(connection, bike_id):
    """
    Remove everything that hangs off one bike - its components (with their
    maintenance tasks and each task's history) and its rides - but not the
    bike row itself. Used by main.py's delete_bike; the caller deletes the
    `bikes` row and commits once it's done. Does not commit.
    """
    component_ids = [
        row["id"]
        for row in connection.execute(
            "SELECT id FROM components WHERE bike_id = ?", (bike_id,)
        ).fetchall()
    ]
    for component_id in component_ids:
        delete_component_tasks(connection, component_id)
    connection.execute("DELETE FROM components WHERE bike_id = ?", (bike_id,))
    connection.execute("DELETE FROM rides WHERE bike_id = ?", (bike_id,))


def delete_component_tasks(connection, component_id):
    """
    Remove one component's maintenance tasks and everything logged against
    them. Used both when deleting a single component and when deleting a
    whole bike (above). Does not commit - the caller decides when.
    """
    task_ids = [
        row["id"]
        for row in connection.execute(
            "SELECT id FROM tasks WHERE component_id = ?", (component_id,)
        ).fetchall()
    ]
    for task_id in task_ids:
        connection.execute("DELETE FROM task_log WHERE task_id = ?", (task_id,))
    connection.execute("DELETE FROM tasks WHERE component_id = ?", (component_id,))


# strava_auth used to be a singleton table (`CHECK (id = 1)`) because the app
# only ever talked to one Strava account. It's now keyed by user_id instead -
# pulled out as its own constant so both a fresh install
# (via SCHEMA_SQL below) and an upgrade from the old shape (via
# _migrate_strava_auth_shape) create the exact same table.

# One row per part on a bike (chain, brakes, fork, ...). Ownership follows the
# bike it belongs to - there is no components.user_id.
#
# A component is now just a name to group tasks under: it used to carry the
# maintenance details itself (one interval_km, one last_serviced_date), which
# meant a part could only ever have a single maintenance action - no way to say
# brakes need bleeding on one schedule and their pads checked on another. Those
# details moved to `tasks` below, and a component's status is simply the worst
# of its tasks' (see component_status in main.py).
#
# `spec` is a free-text field for the exact manufacturer, model and version of
# the part ("Shimano GRX400", "RockShox Pike Ultimate 2023") - optional,
# because plenty of parts are unremarkable enough that no one will ever look
# it up, but priceless the day you need to order the right brake pads or
# service kit and can't remember which version you're actually running.
#
# Pulled out as its own constant for the same reason STRAVA_AUTH_TABLE_SQL is:
# a fresh install (via SCHEMA_SQL) and an upgrade from the old shape (via
# _migrate_components_to_tasks) must build exactly the same table.
COMPONENTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS components (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bike_id INTEGER NOT NULL REFERENCES bikes(id),
    name TEXT NOT NULL,
    spec TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

STRAVA_AUTH_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS strava_auth (
    user_id INTEGER PRIMARY KEY REFERENCES users(id),
    access_token TEXT NOT NULL,
    refresh_token TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    athlete_name TEXT,
    connected_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_synced_at TEXT,
    last_activity_date TEXT
);
"""

# The whole database schema in one string. `CREATE TABLE IF NOT EXISTS` means
# running this again on an existing database is harmless - it just does nothing.
SCHEMA_SQL = """
-- The single PitStop account, created on first start from
-- PITSTOP_USERNAME / PITSTOP_PASSWORD (see _bootstrap_user below) or with
-- set_password.py. `is_admin` is unused and only kept so older databases
-- stay schema-compatible. `last_login_at` is stamped by auth.mark_login on
-- every successful login; nothing reads it.
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    password_salt TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    last_login_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Login sessions. The browser holds `token` in a cookie; we look it up here
-- on every request (see auth.get_current_user). Deleting a row logs that
-- session out immediately.
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL
);

-- Short-lived, single-use tokens that carry "which user started this Strava
-- connect flow" across the redirect to Strava and back (see
-- auth.create_oauth_state / resolve_oauth_state). This is the standard
-- OAuth `state` parameter, used here for CSRF protection and to avoid
-- depending on cookie behaviour during the redirect itself.
CREATE TABLE IF NOT EXISTS oauth_states (
    state TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- One row per bicycle, owned by whoever added it.
-- `strava_gear_id` links this bike to a bike in your Strava gear list (e.g. "b1234567"),
-- which is how the sync knows which PitStop bike an imported activity belongs to.
-- `icon` is one of main.py's BIKE_ICON_CHOICES (a filename under
-- static/icons/) - set automatically from the bike-type template you picked
-- at creation, or null for a "Custom" bike / one made before this column
-- existed. Null falls back to a generic icon in the UI rather than showing
-- nothing; editable afterwards regardless of how the bike was created.
CREATE TABLE IF NOT EXISTS bikes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id),
    name TEXT NOT NULL,
    brand TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    strava_gear_id TEXT,
    icon TEXT
);

-- One row per ride. Riding ages every task on that bike.
-- Ownership follows the bike, same as components.
-- `source` is 'manual' for rides you typed in and 'strava' for imported ones.
-- `strava_activity_id` is UNIQUE, which is what stops the sync from ever
-- importing the same activity (and its km) twice.
-- `moving_time_hours` is what hours-based tasks (fork/shock service) count;
-- it's nullable because rides logged by hand often don't have it and
-- pre-existing rides never did - see main.py's ride_usage_since for how a
-- missing value is handled.
-- `strava_gear_id` (only ever set for source = 'strava') is which Strava
-- bike the activity was actually recorded under, independent of
-- `bike_id` - see main.py's link_strava_gear, which uses it to re-home a
-- gear's whole ride history when you point that gear at a different
-- PitStop bike (replacing one bike with another, or fixing a wrong
-- mapping), not just what gets synced from then on.
CREATE TABLE IF NOT EXISTS rides (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bike_id INTEGER NOT NULL REFERENCES bikes(id),
    distance_km REAL NOT NULL,
    moving_time_hours REAL,
    trail_name TEXT,
    date TEXT NOT NULL DEFAULT (datetime('now')),
    source TEXT NOT NULL DEFAULT 'manual',
    strava_activity_id TEXT UNIQUE,
    strava_gear_id TEXT
);

-- One row per maintenance job on a component: "bleed", "check pad wear",
-- "measure rotor thickness". A component (the brakes) usually has several.
--
-- An interval_* column set to a positive number means "this task is due once
-- that much use has happened since it was last done". Any combination may be
-- set at once, and whichever is reached *first* decides the status (see
-- add_task_status in main.py) - so a fork service can be due after 100 hours
-- or 12 months, whichever comes round sooner.
--
-- `condition_based = 1` is the other kind of task: one with no schedule at
-- all, done when the part looks like it needs it ("replace pads when thin").
-- Those never go overdue - they get the "monitor" status instead, so they
-- show up on the inspection list without pretending to have a due date.
-- Exactly one of the two shapes is valid, which the API enforces (see
-- clean_task_fields in main.py).
--
-- `last_done_date` is the baseline everything is measured from; NULL means
-- never done, in which case usage counts from the first ride ever (matching
-- how km always behaved) and calendar time from `created_at`.
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    component_id INTEGER NOT NULL REFERENCES components(id),
    name TEXT NOT NULL,
    interval_km REAL,
    interval_hours REAL,
    interval_rides INTEGER,
    interval_months REAL,
    condition_based INTEGER NOT NULL DEFAULT 0,
    avg_cost_eur REAL,
    last_done_date TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- History: every time you tick a task off, we keep a record here (with
-- optional cost and notes). Replaces the old per-component `service_log`.
CREATE TABLE IF NOT EXISTS task_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    completed_at TEXT NOT NULL DEFAULT (datetime('now')),
    cost_eur REAL,
    notes TEXT
);

""" + COMPONENTS_TABLE_SQL + STRAVA_AUTH_TABLE_SQL


def init_db():
    """
    Create all tables if they don't exist yet.

    This is called once when the FastAPI app starts up (see `main.py`), so you
    never have to set the database up by hand. Safe to run every time -
    existing data is left untouched.
    """
    connection = get_connection()
    # executescript() can run several SQL statements separated by semicolons.
    connection.executescript(SCHEMA_SQL)
    connection.commit()
    connection.close()


# ---------------------------------------------------------------------------
# Startup: create the single account, and upgrade databases from older
# versions of PitStop.
#
# init_db() only ever *adds* tables that don't exist yet, so on an existing
# database it leaves older table shapes exactly as they were. The steps below
# add missing columns, convert old shapes, and attach any unowned data to the
# one account, so nothing already tracked gets lost.
#
# Every step here is safe to run again - on a database that's already been
# migrated, each check is a no-op.
# ---------------------------------------------------------------------------

def migrate_existing_data(hash_password):
    """
    Run once at startup, right after init_db(). `hash_password` is passed in
    (rather than imported) so this file - which is otherwise just SQL - never
    has to import the auth module; main.py wires the two together.
    """
    connection = get_connection()
    try:
        _add_column_if_missing(connection, "bikes", "user_id", "INTEGER REFERENCES users(id)")
        _add_column_if_missing(connection, "bikes", "icon", "TEXT")
        _add_column_if_missing(connection, "users", "is_admin", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(connection, "users", "last_login_at", "TEXT")
        _add_column_if_missing(connection, "rides", "moving_time_hours", "REAL")
        _add_column_if_missing(connection, "rides", "strava_gear_id", "TEXT")
        _backfill_ride_gear_ids(connection)
        _migrate_strava_auth_shape(connection)
        _migrate_components_to_tasks(connection)
        _add_column_if_missing(connection, "components", "spec", "TEXT")

        owner_id = _bootstrap_user(connection, hash_password)
        if owner_id is None:
            # Nothing to bootstrap (already done, or PITSTOP_USERNAME /
            # PITSTOP_PASSWORD not set yet) - if the account already exists,
            # backfill against it so old data still finds a home.
            first_user = connection.execute(
                "SELECT id FROM users ORDER BY id LIMIT 1"
            ).fetchone()
            owner_id = first_user["id"] if first_user else None

        if owner_id is not None:
            _backfill_owner(connection, owner_id)

        connection.commit()
    finally:
        connection.close()


def _table_exists(connection, name):
    row = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _has_column(connection, table, column):
    columns = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row["name"] == column for row in columns)


def _add_column_if_missing(connection, table, column, ddl_type):
    if not _has_column(connection, table, column):
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")


def _backfill_ride_gear_ids(connection):
    """
    One-time backfill for rides imported before rides.strava_gear_id existed:
    stamp each Strava-sourced ride still missing one with whichever gear is
    *currently* linked to the bike it's sitting on - the only guess
    available, since the gear mapping active at import time was never
    recorded. Only touches rows that are still NULL, so it's a no-op on a
    database that's already been through this, and never overwrites a real
    value written by a sync since strava_gear_id started being recorded.
    """
    connection.execute(
        """UPDATE rides
              SET strava_gear_id = (
                  SELECT bikes.strava_gear_id FROM bikes WHERE bikes.id = rides.bike_id
              )
            WHERE rides.source = 'strava'
              AND rides.strava_gear_id IS NULL
              AND EXISTS (
                  SELECT 1 FROM bikes
                   WHERE bikes.id = rides.bike_id AND bikes.strava_gear_id IS NOT NULL
              )"""
    )


def _migrate_strava_auth_shape(connection):
    """
    If `strava_auth` still has the old single-row shape (an `id` column
    instead of `user_id`), move it out of the way under a temporary name and
    let init_db()'s normal `CREATE TABLE IF NOT EXISTS` build the new
    per-user one. The one connection the old table held (if any) is carried
    over to the PitStop account in _backfill_owner, right after that account
    is created.
    """
    if not _table_exists(connection, "strava_auth"):
        return
    if _has_column(connection, "strava_auth", "user_id"):
        return  # already the new shape

    connection.execute("ALTER TABLE strava_auth RENAME TO strava_auth_legacy")
    connection.execute(STRAVA_AUTH_TABLE_SQL)


def _migrate_components_to_tasks(connection):
    """
    Move databases from the old one-interval-per-component shape onto
    Component -> Task -> log.

    Old `components` rows carried the maintenance details directly
    (interval_km, last_serviced_date, avg_cost_eur) and `service_log` pointed
    at the component. Each of those becomes a component that keeps only its
    name, plus exactly one task called "Service" holding what the component
    used to hold - so an upgraded install looks and behaves the same as
    before, and you can then add the second and third task to a part.

    Component ids are preserved, which keeps the old service history pointing
    at the right part and means nothing else in the database needs rewriting.
    """
    if not _table_exists(connection, "components"):
        return
    if not _has_column(connection, "components", "interval_km"):
        return  # already the new shape

    connection.execute("ALTER TABLE components RENAME TO components_legacy")
    connection.execute(COMPONENTS_TABLE_SQL)

    legacy_components = connection.execute("SELECT * FROM components_legacy").fetchall()
    for old in legacy_components:
        connection.execute(
            "INSERT INTO components (id, bike_id, name) VALUES (?, ?, ?)",
            (old["id"], old["bike_id"], old["name"]),
        )
        cursor = connection.execute(
            """INSERT INTO tasks (component_id, name, interval_km, avg_cost_eur, last_done_date)
               VALUES (?, 'Service', ?, ?, ?)""",
            (old["id"], old["interval_km"], old["avg_cost_eur"], old["last_serviced_date"]),
        )
        task_id = cursor.lastrowid

        # Carry that component's service history over to its new task. Old
        # installs from before this table existed simply have nothing to copy.
        if _table_exists(connection, "service_log"):
            connection.execute(
                """INSERT INTO task_log (task_id, completed_at, cost_eur, notes)
                   SELECT ?, serviced_at, cost_eur, notes
                     FROM service_log WHERE component_id = ?""",
                (task_id, old["id"]),
            )

    connection.execute("DROP TABLE components_legacy")
    if _table_exists(connection, "service_log"):
        connection.execute("DROP TABLE service_log")


def _bootstrap_user(connection, hash_password):
    """
    First start: if there is no account yet and PITSTOP_USERNAME /
    PITSTOP_PASSWORD are set in .env, create the single PitStop account.
    Returns its id, or None if there was nothing to do. Once the account
    exists these two settings are ignored - use set_password.py to change
    the password later.
    """
    existing = connection.execute("SELECT COUNT(*) AS n FROM users").fetchone()
    if existing["n"] > 0:
        return None

    username = (os.getenv("PITSTOP_USERNAME") or "").strip()
    password = os.getenv("PITSTOP_PASSWORD")
    if not username or not password:
        return None
    if len(password) < 8:
        print("PITSTOP_PASSWORD must be at least 8 characters - account not created.")
        return None

    password_hash, password_salt = hash_password(password)
    cursor = connection.execute(
        "INSERT INTO users (username, password_hash, password_salt) VALUES (?, ?, ?)",
        (username, password_hash, password_salt),
    )
    return cursor.lastrowid


def _backfill_owner(connection, user_id):
    """
    Attach every bike that doesn't have an owner yet to `user_id`, and - if
    an old-shape Strava connection was set aside by _migrate_strava_auth_shape -
    carry it over to that same account, then drop the leftover table.
    """
    connection.execute("UPDATE bikes SET user_id = ? WHERE user_id IS NULL", (user_id,))

    if _table_exists(connection, "strava_auth_legacy"):
        old_row = connection.execute("SELECT * FROM strava_auth_legacy WHERE id = 1").fetchone()
        if old_row is not None:
            connection.execute(
                """INSERT OR IGNORE INTO strava_auth
                       (user_id, access_token, refresh_token, expires_at,
                        athlete_name, connected_at, last_synced_at, last_activity_date)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    user_id,
                    old_row["access_token"],
                    old_row["refresh_token"],
                    old_row["expires_at"],
                    old_row["athlete_name"],
                    old_row["connected_at"],
                    old_row["last_synced_at"],
                    old_row["last_activity_date"],
                ),
            )
        connection.execute("DROP TABLE strava_auth_legacy")
