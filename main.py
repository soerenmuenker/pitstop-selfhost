"""
PitStop - a small, self-hosted bike maintenance tracker.

This file contains the whole web API plus the code that serves the frontend.
Run it with:   uvicorn main:app --reload
Then open:     http://localhost:8000

PitStop is single-user: there is exactly one login, created on first start
from PITSTOP_USERNAME / PITSTOP_PASSWORD in .env (see database.py), and its
password can be reset from the shell with set_password.py. Every route still
scopes data to the signed-in account (see get_owned_bike_or_404 and friends
below), so nothing is reachable without logging in first.
"""

from datetime import datetime
import json
import threading
import time

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
import os

import httpx

import auth
import database
import strava
from models import (
    BikeCreate,
    BikeUpdate,
    ComponentCreate,
    ComponentUpdate,
    LoginRequest,
    PasswordChangeRequest,
    RideCreate,
    StravaGearLink,
    StravaSyncRequest,
    TaskCompleteRequest,
    TaskCreate,
    TaskUpdate,
)

app = FastAPI(title="PitStop")

# Folder that holds the frontend (index.html).
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# Make everything in /static reachable in the browser under /static/...
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Create the database file and its tables on startup (when this file is imported
# by uvicorn). It is safe to run every time - existing data is left untouched.
database.init_db()
# Creates the single account on first start, and upgrades databases from
# older versions - safe to run every time, see database.migrate_existing_data.
database.migrate_existing_data(auth.hash_password)


@app.get("/")
def serve_index():
    """
    Serve the single-page frontend when you open http://localhost:8000.
    Stays unauthenticated on purpose - the page itself calls /api/auth/me
    and shows a login screen when that comes back 401, so this route has to
    load before anyone is signed in.
    """
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

# Failed-login throttle. PitStop is meant to be reachable from the internet
# (e.g. through a Cloudflare Tunnel), so guessing the one password shouldn't
# be free: after LOGIN_MAX_FAILURES wrong attempts from the same client
# address within LOGIN_WINDOW_SECONDS, further attempts are refused until the
# window has passed. Kept in memory only - a restart clears it, which is fine.
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 15 * 60
_login_failures = {}
_login_failures_lock = threading.Lock()


def _client_address(request: Request):
    # Behind Cloudflare the real visitor is in CF-Connecting-IP; uvicorn's
    # --proxy-headers already rewrites request.client from X-Forwarded-For.
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "unknown")


def _recent_failures(address, now):
    attempts = [t for t in _login_failures.get(address, []) if now - t < LOGIN_WINDOW_SECONDS]
    if attempts:
        _login_failures[address] = attempts
    else:
        _login_failures.pop(address, None)
    return attempts


@app.post("/api/auth/login")
def login(credentials: LoginRequest, request: Request, response: Response):
    """
    Check the username and password and, if they're right, start a session:
    the browser gets a cookie back, and every /api/* call after this is
    "you" until you log out or the session expires (see auth.py).
    """
    address = _client_address(request)
    now = time.time()
    with _login_failures_lock:
        if len(_recent_failures(address, now)) >= LOGIN_MAX_FAILURES:
            raise HTTPException(
                status_code=429, detail="Too many failed attempts. Please wait a few minutes and try again."
            )

    connection = database.get_connection()
    user = auth.authenticate_user(connection, credentials.username, credentials.password)
    if user is None:
        connection.close()
        with _login_failures_lock:
            _login_failures.setdefault(address, []).append(now)
        raise HTTPException(status_code=401, detail="Incorrect username or password.")

    with _login_failures_lock:
        _login_failures.pop(address, None)

    token = auth.create_session(connection, user["id"])
    auth.mark_login(connection, user["id"])
    connection.close()

    auth.set_session_cookie(response, request, token)
    return {"username": user["username"]}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    """Log the current session out. Safe to call even if you're already logged out."""
    token = request.cookies.get(auth.SESSION_COOKIE)
    if token:
        connection = database.get_connection()
        auth.delete_session(connection, token)
        connection.close()

    auth.clear_session_cookie(response)
    return {"logged_out": True}


@app.get("/api/auth/me")
def me(user: dict = Depends(auth.get_current_user)):
    """
    Who's logged in, if anyone. The frontend calls this once on load to
    decide whether to show the app or the login screen.
    """
    return {"username": user["username"]}


@app.post("/api/auth/change-password")
def change_own_password(
    update: PasswordChangeRequest, request: Request, user: dict = Depends(auth.get_current_user)
):
    """
    Change your own password. Requires your current password as
    confirmation, so someone who grabs your unlocked phone can't silently
    lock you out of your own account. Every other session you're logged
    into gets signed out afterwards (this one stays valid) - useful if
    you're changing it because you suspect someone else has your old one.
    """
    if len(update.new_password) < 8:
        raise HTTPException(status_code=400, detail="New password must be at least 8 characters.")

    if not auth.verify_password(update.current_password, user["password_hash"], user["password_salt"]):
        raise HTTPException(status_code=400, detail="Current password is incorrect.")

    connection = database.get_connection()
    current_token = request.cookies.get(auth.SESSION_COOKIE)
    auth.change_password(connection, user["id"], update.new_password, keep_session_token=current_token)
    connection.close()

    return {"changed": True}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def get_owned_bike_or_404(connection, bike_id, user_id):
    """
    Look up one bike by id, but only if it belongs to `user_id`. Raises a
    404 either way when it doesn't - not a 403 - so an id that isn't yours
    is indistinguishable from one that doesn't exist.
    """
    row = connection.execute(
        "SELECT * FROM bikes WHERE id = ? AND user_id = ?", (bike_id, user_id)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Bike {bike_id} not found")
    return row


def get_owned_component_or_404(connection, component_id, user_id):
    """
    Same idea as get_owned_bike_or_404, one level down: a component has no
    owner of its own, so ownership is checked by joining through the bike
    it belongs to.
    """
    row = connection.execute(
        """SELECT components.* FROM components
             JOIN bikes ON bikes.id = components.bike_id
            WHERE components.id = ? AND bikes.user_id = ?""",
        (component_id, user_id),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Component {component_id} not found")
    return row


def get_owned_task_or_404(connection, task_id, user_id):
    """
    Same idea again, one level further down: a task is owned through its
    component's bike. The bike's id comes back with it (as `bike_id`) because
    every usage calculation needs it - that bike's rides are what age the task.
    """
    row = connection.execute(
        """SELECT tasks.*, bikes.id AS bike_id FROM tasks
             JOIN components ON components.id = tasks.component_id
             JOIN bikes ON bikes.id = components.bike_id
            WHERE tasks.id = ? AND bikes.user_id = ?""",
        (task_id, user_id),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Task {task_id} not found")
    return row


def load_task(connection, bike_id, task_id):
    """One task straight from the database, with its computed fields attached."""
    row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return add_task_status(connection, bike_id, database.row_to_dict(row))


def load_component(connection, bike_id, component_id):
    """One component with its tasks and rolled-up status - what every component route returns."""
    row = connection.execute("SELECT * FROM components WHERE id = ?", (component_id,)).fetchone()
    component = database.row_to_dict(row)
    return add_component_status(component, load_tasks(connection, bike_id, component_id))


# Columns a task's schedule is made of, in the order insert_task writes them.
TASK_COLUMNS = (
    "name", "interval_km", "interval_hours", "interval_rides", "interval_months",
    "condition_based", "avg_cost_eur", "last_done_date",
)


def check_task_schedule(fields, connection=None):
    """
    Enforce the one rule a task has to obey: it is either scheduled (at least
    one positive interval) or condition-based (no intervals at all), never
    both and never neither. A task with neither would silently become
    "monitor" and quietly stop reminding you about the thing you asked to be
    reminded about, so it's rejected outright.

    `connection` is closed before raising when given, so the callers - all of
    which validate mid-request with a connection open - don't leak it.
    """
    intervals = [fields.get(column) for column, _ in INTERVAL_KINDS]
    has_interval = any(value is not None and value > 0 for value in intervals)
    condition_based = bool(fields.get("condition_based"))

    if any(value is not None and value <= 0 for value in intervals):
        message = "Intervals must be greater than 0 - leave one out instead of setting it to 0."
    elif condition_based and has_interval:
        message = ("A condition-based task is one you do when the part looks like it needs it, "
                   "so it can't also have an interval.")
    elif not condition_based and not has_interval:
        message = ("Give the task at least one interval (km, hours, rides or months), "
                   "or mark it condition-based.")
    else:
        return

    if connection is not None:
        connection.close()
    raise HTTPException(status_code=400, detail=message)


def task_fields_from_dict(data, connection=None):
    """
    Turn a plain dict of task fields into the column dict insert_task writes,
    raising a 400 if the schedule doesn't make sense. Shared by clean_task_fields
    (a TaskCreate body, one task at a time) and apply_bike_template (a whole
    template's worth of tasks read from JSON) so both are validated identically.

    Unknown keys are ignored rather than rejected - a template's `note` (a
    human-readable hint shown in the picker preview, see
    static/index.html's templateTaskNote) rides along in the same dict without
    needing special-casing here.
    """
    name = (data.get("name") or "").strip()
    if not name:
        if connection is not None:
            connection.close()
        raise HTTPException(status_code=400, detail="Task name can't be empty.")

    fields = {
        "name": name,
        "interval_km": data.get("interval_km"),
        "interval_hours": data.get("interval_hours"),
        "interval_rides": data.get("interval_rides"),
        "interval_months": data.get("interval_months"),
        "condition_based": 1 if data.get("condition_based") else 0,
        "avg_cost_eur": data.get("avg_cost_eur"),
        "last_done_date": data.get("last_done_date"),
    }
    check_task_schedule(fields, connection)
    return fields


def clean_task_fields(task, connection=None):
    """Validate a TaskCreate body - the single-task version of task_fields_from_dict."""
    return task_fields_from_dict(task.dict(), connection)


def insert_task(connection, component_id, fields):
    """Write one task row and return its new id. Does not commit."""
    columns = ", ".join(TASK_COLUMNS)
    placeholders = ", ".join("?" for _ in TASK_COLUMNS)
    cursor = connection.execute(
        f"INSERT INTO tasks (component_id, {columns}) VALUES (?, {placeholders})",
        (component_id, *(fields[column] for column in TASK_COLUMNS)),
    )
    return cursor.lastrowid


# ---------------------------------------------------------------------------
# Wear and due-status
#
# Nothing below is stored in the database: every number a task shows is
# derived from the rides table and the task's last-done date on each read, so
# it can never go stale - no matter when a task was added (rides logged before
# it existed still count) or when its last-done date is corrected afterwards.
# ---------------------------------------------------------------------------

# A task falls due on whichever of its intervals is reached first, so each of
# these is measured separately and the closest one wins (see add_task_status).
# The tuple is (column on `tasks`, key in the computed usage dict).
INTERVAL_KINDS = (
    ("interval_km", "km"),
    ("interval_hours", "hours"),
    ("interval_rides", "rides"),
    ("interval_months", "months"),
)

# The due_soon threshold: late enough not to nag, early enough that you can
# still order the part before the ride that finishes it off.
DUE_SOON_PERCENT = 80

# How bad each status is, for picking the worst one when several tasks roll up
# into a component (or several components into a bike). Condition-based tasks
# ("monitor") sit above ok - they're a nudge to look at the part - but below a
# task that is actually approaching its interval.
STATUS_SEVERITY = {"ok": 0, "monitor": 1, "due_soon": 2, "overdue": 3}

# Calendar intervals are given in months, but rides are dated in days, so we
# need a month length. The average Gregorian month is 30.44 days - close
# enough that "every 6 months" never drifts into the wrong week.
DAYS_PER_MONTH = 30.44


def ride_usage_since(connection, bike_id, since):
    """
    How much riding a bike has done since `since` (a date string), or over its
    whole life when `since` is None: distance, moving time and a plain ride
    count, which is everything the usage-based interval types need.

    Rides with no `moving_time_hours` (typed in by hand, or imported before we
    started recording it) contribute 0 hours rather than breaking the sum, so
    an hours-based task only ever under-counts - it will nag late, not early.
    """
    sql = """SELECT COALESCE(SUM(distance_km), 0) AS km,
                    COALESCE(SUM(moving_time_hours), 0) AS hours,
                    COUNT(*) AS rides
               FROM rides WHERE bike_id = ?"""
    parameters = [bike_id]
    if since:
        sql += " AND date >= ?"
        parameters.append(since)

    row = connection.execute(sql, parameters).fetchone()
    return {"km": row["km"], "hours": row["hours"], "rides": row["rides"]}


def months_since(date_string):
    """
    How many months have passed since a date, as a fraction. Returns 0 for a
    date we can't read or one in the future, so a typo in a date can never
    make a task look overdue by decades.
    """
    if not date_string:
        return 0.0
    try:
        # Dates arrive either as "2026-03-01" (from the date picker) or as
        # "2026-03-01 09:15:00" (from datetime('now')) - the day is all we need.
        started = datetime.strptime(date_string[:10], "%Y-%m-%d")
    except ValueError:
        return 0.0

    days = (datetime.now() - started).days
    return max(days, 0) / DAYS_PER_MONTH


def compute_task_usage(connection, bike_id, task):
    """
    Everything one task has accumulated since it was last done. Usage counts
    from `last_done_date`, or from the very first ride if the task has never
    been done - the same "all the wear applies" rule components have always
    used. Calendar time falls back to when the task was created instead,
    since a task can't be older than that.
    """
    usage = ride_usage_since(connection, bike_id, task["last_done_date"])
    usage["months"] = months_since(task["last_done_date"] or task["created_at"])
    return usage


def status_for_percent(percent_used):
    """Turn a percentage of an interval into the status the UI colours by."""
    if percent_used < DUE_SOON_PERCENT:
        return "ok"
    if percent_used < 100:
        return "due_soon"
    return "overdue"


def add_task_status(connection, bike_id, task):
    """
    Add the calculated fields the frontend draws a task with:

      usage        : what it has accumulated per interval type since last done
      progress     : one entry per interval type the task actually uses, each
                     with its limit, usage, percent and what's remaining
      percent_used : the highest of those percentages - the interval that will
                     be reached first, which is what "due" means for a task
                     with several of them (None for condition-based tasks)
      limiting     : which progress entry that was, so the UI can say *why*
                     something is due ("40 km left" vs "2 weeks left")
      status       : "ok" / "due_soon" / "overdue", or "monitor" for a
                     condition-based task

    A condition-based task has no schedule to be measured against, so it never
    goes overdue: it gets "monitor" and no percentage, and the UI lists it for
    periodic inspection instead of drawing a progress bar. A task that somehow
    ends up with no usable interval at all (all cleared, but not marked
    condition-based) is treated the same way rather than crashing.
    """
    usage = compute_task_usage(connection, bike_id, task)
    task["usage"] = {kind: round(value, 2) for kind, value in usage.items()}

    progress = []
    for column, kind in INTERVAL_KINDS:
        limit = task[column]
        # A missing interval is NULL; 0 or a negative one would mean "due
        # every no distance at all", so both are treated as "not set".
        if limit is None or limit <= 0:
            continue
        used = usage[kind]
        progress.append({
            "kind": kind,
            "limit": limit,
            "used": round(used, 2),
            "remaining": round(limit - used, 2),
            "percent_used": round(used / limit * 100, 1),
        })

    task["progress"] = progress
    task["condition_based"] = bool(task["condition_based"])

    if task["condition_based"] or not progress:
        task["condition_based"] = True
        task["percent_used"] = None
        task["limiting"] = None
        task["status"] = "monitor"
        return task

    limiting = max(progress, key=lambda entry: entry["percent_used"])
    task["percent_used"] = limiting["percent_used"]
    task["limiting"] = limiting
    task["status"] = status_for_percent(limiting["percent_used"])
    return task


def load_tasks(connection, bike_id, component_id):
    """Every task of one component, each with its computed usage and status."""
    rows = connection.execute(
        "SELECT * FROM tasks WHERE component_id = ? ORDER BY id", (component_id,)
    ).fetchall()
    return [
        add_task_status(connection, bike_id, task)
        for task in database.rows_to_list(rows)
    ]


def worst_status(statuses):
    """The most urgent of several statuses, or None if there are none at all."""
    if not statuses:
        return None
    return max(statuses, key=lambda status: STATUS_SEVERITY[status])


def add_component_status(component, tasks):
    """
    Roll a component's tasks up into the single badge the part list shows.

    The badge is the *worst* task rather than an average: brakes whose pads
    are fine but whose fluid is two years old still need a workshop trip, and
    averaging would hide exactly that. `percent_used` is the worst schedulable
    task's, ignoring condition-based ones (they have no percentage), so the
    progress bar still has something to draw.
    """
    component["tasks"] = tasks
    component["task_count"] = len(tasks)
    component["attention_count"] = sum(1 for task in tasks if task["status"] != "ok")
    component["overdue_count"] = sum(1 for task in tasks if task["status"] == "overdue")
    component["monitor_count"] = sum(1 for task in tasks if task["status"] == "monitor")

    component["status"] = worst_status([task["status"] for task in tasks])

    percentages = [task["percent_used"] for task in tasks if task["percent_used"] is not None]
    component["percent_used"] = max(percentages) if percentages else 0.0

    # Which task earned the badge - the UI shows its name so you know what
    # actually needs doing without opening the part.
    ranked = [task for task in tasks if task["status"] == component["status"]]
    component["worst_task_name"] = ranked[0]["name"] if ranked else None

    return component


def load_components(connection, bike_id):
    """Every component of one bike, with its tasks and rolled-up status attached."""
    rows = connection.execute(
        "SELECT * FROM components WHERE bike_id = ? ORDER BY id",
        (bike_id,),
    ).fetchall()
    return [
        add_component_status(component, load_tasks(connection, bike_id, component["id"]))
        for component in database.rows_to_list(rows)
    ]


def summarize_bike(connection, bike_row):
    """
    A bike plus the at-a-glance numbers the garage overview shows, so drawing
    the whole garage takes one request instead of one per bike.

    The headline health figure is the *worst* component rather than an
    average: a bike with one shot chain and nine fresh parts still needs a
    workshop trip, and averaging would hide exactly that.
    """
    bike = database.row_to_dict(bike_row)

    totals = connection.execute(
        """SELECT COUNT(*) AS ride_count,
                  COALESCE(SUM(distance_km), 0) AS total_km,
                  MAX(date) AS last_ride_date
             FROM rides WHERE bike_id = ?""",
        (bike["id"],),
    ).fetchone()

    bike["ride_count"] = totals["ride_count"]
    bike["total_km"] = round(totals["total_km"], 1)
    bike["last_ride_date"] = totals["last_ride_date"]

    components = load_components(connection, bike["id"])
    # A component with no tasks yet has no status at all - it can't be
    # healthy or unhealthy - so it stays out of every count below.
    rated = [c for c in components if c["status"] is not None]

    bike["component_count"] = len(components)
    bike["task_count"] = sum(c["task_count"] for c in components)
    bike["attention_count"] = sum(1 for c in rated if c["status"] != "ok")
    bike["overdue_count"] = sum(1 for c in rated if c["status"] == "overdue")
    bike["monitor_count"] = sum(c["monitor_count"] for c in components)

    if rated:
        worst = max(
            rated,
            key=lambda component: (
                STATUS_SEVERITY[component["status"]],
                component["percent_used"],
            ),
        )
        bike["worst_status"] = worst["status"]
        bike["worst_percent"] = worst["percent_used"]
        bike["worst_name"] = worst["name"]
        bike["worst_task_name"] = worst["worst_task_name"]
    else:
        # No parts tracked yet, so there is nothing to be healthy or unhealthy.
        bike["worst_status"] = None
        bike["worst_percent"] = 0.0
        bike["worst_name"] = None
        bike["worst_task_name"] = None

    return bike


# ---------------------------------------------------------------------------
# Bike templates
#
# A template is a JSON file in templates/ describing a typical bike's whole
# component/task set - see templates/README.md for the schema. Choosing one
# when you add a bike is what saves typing "Chain: replace every 2000 km" by
# hand for a dozen parts; every task it creates is a completely normal task
# afterwards; edit or delete it exactly like one you added yourself.
# ---------------------------------------------------------------------------

TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")


def load_bike_templates():
    """
    Every bike template, read fresh from templates/*.json on each call. There
    are only a handful of small files, and reading fresh means editing one on
    disk (or dropping in a new one) takes effect without restarting the
    server. A file that fails to parse or is missing a required field is
    skipped rather than taking the whole list down - see _read_template_file.
    """
    if not os.path.isdir(TEMPLATES_DIR):
        return []
    templates = []
    for filename in sorted(os.listdir(TEMPLATES_DIR)):
        if filename.endswith(".json"):
            template = _read_template_file(os.path.join(TEMPLATES_DIR, filename))
            if template is not None:
                templates.append(template)
    return templates


def _read_template_file(path):
    try:
        with open(path, encoding="utf-8") as file:
            template = json.load(file)
    except (OSError, json.JSONDecodeError):
        return None
    if not template.get("id") or not template.get("label") or not template.get("components"):
        return None
    return template


def get_bike_template_or_404(template_id, connection=None):
    for template in load_bike_templates():
        if template["id"] == template_id:
            return template
    if connection is not None:
        connection.close()
    raise HTTPException(status_code=400, detail=f"Unknown bike template '{template_id}'.")


@app.get("/api/bike-templates")
def list_bike_templates(user: dict = Depends(auth.get_current_user)):
    """
    Every available bike-type template, for the "choose your bike type" step
    when adding a bike. Returned as-is (id, label, description, components
    with their tasks) - the frontend renders the same preview from this that
    it renders for a single-component preset.
    """
    return load_bike_templates()


def bike_template_component_fields(template, connection=None):
    """
    Validate every task in a template up front and return
    [(component_name, [task_fields, ...]), ...] - so a broken template file
    fails loudly before any row is written, the same guarantee
    create_component gives a hand-typed component with several tasks.
    """
    return [
        (
            (component.get("name") or "").strip(),
            [task_fields_from_dict(task, connection) for task in component.get("tasks", [])],
        )
        for component in template["components"]
    ]


# The fixed set of bike-type icons a bike's `icon` column may hold - offered
# as buttons in the "Edit bike" form (see BIKE_ICON_CHOICES in
# static/index.html, kept in sync with this by hand) rather than typed in,
# so anything else PATCH /api/bikes/{id} receives is rejected outright. A
# template's own `icon` field is looked up against this same set when a bike
# is created from one - see create_bike.
BIKE_ICON_CHOICES = {
    "mountain-bike.png": "Mountain",
    "gravel_road_bike.png": "Gravel / Road",
    "citybike.png": "City",
}


def validate_bike_icon(icon, connection=None):
    if icon is not None and icon not in BIKE_ICON_CHOICES:
        if connection is not None:
            connection.close()
        raise HTTPException(status_code=400, detail=f"Unknown bike icon '{icon}'.")


# ---------------------------------------------------------------------------
# Bikes
# ---------------------------------------------------------------------------

@app.get("/api/bikes")
def list_bikes(user: dict = Depends(auth.get_current_user)):
    """
    Return your bikes, newest first, each with its health summary (total km,
    how many parts need attention, worst part). This is what the garage
    overview draws, and it doubles as the plain bike list everywhere else.
    """
    connection = database.get_connection()
    rows = connection.execute(
        "SELECT * FROM bikes WHERE user_id = ? ORDER BY id DESC", (user["id"],)
    ).fetchall()
    bikes = [summarize_bike(connection, row) for row in rows]
    connection.close()
    return bikes


@app.post("/api/bikes")
def create_bike(bike: BikeCreate, user: dict = Depends(auth.get_current_user)):
    """
    Create a new bike owned by you from {name, brand?}.

    `template_id` is optional: pass one from GET /api/bike-templates and the
    new bike comes pre-populated with that bike type's whole set of
    components and tasks (a full-suspension MTB's chain, brakes, fork, rear
    shock, ...), instead of starting empty. Every task in the template is
    validated the same way a hand-typed one is (see clean_task_fields) before
    anything is written, so a bad template can't leave a half-built bike behind.

    `last_serviced_date` (also only meaningful with a template) becomes the
    "last done" date every one of those new tasks starts counting from -
    typically when you bought the bike, or last had it fully gone over. Tasks
    still get tracked individually from there on, so if one of them was
    actually done more recently (or longer ago), correct just that task
    afterwards - this is only a shared starting point, not a permanent link.
    """
    connection = database.get_connection()

    component_fields = None
    icon = None
    if bike.template_id:
        template = get_bike_template_or_404(bike.template_id, connection)
        component_fields = bike_template_component_fields(template, connection)
        if bike.last_serviced_date:
            for _, task_fields in component_fields:
                for fields in task_fields:
                    if fields["last_done_date"] is None:
                        fields["last_done_date"] = bike.last_serviced_date
        # Only adopt the template's icon if it's one of the fixed choices the
        # "Edit bike" picker offers - a template is free to reference a
        # different file for its own preview without that leaking onto the
        # bike it creates.
        icon = template.get("icon") if template.get("icon") in BIKE_ICON_CHOICES else None

    cursor = connection.execute(
        "INSERT INTO bikes (user_id, name, brand, icon) VALUES (?, ?, ?, ?)",
        (user["id"], bike.name, bike.brand, icon),
    )
    bike_id = cursor.lastrowid

    for name, task_fields in component_fields or []:
        if not name:
            continue
        component_cursor = connection.execute(
            "INSERT INTO components (bike_id, name) VALUES (?, ?)", (bike_id, name)
        )
        component_id = component_cursor.lastrowid
        for fields in task_fields:
            insert_task(connection, component_id, fields)

    connection.commit()

    new_row = connection.execute("SELECT * FROM bikes WHERE id = ?", (bike_id,)).fetchone()
    new_bike = summarize_bike(connection, new_row)
    connection.close()
    return new_bike


@app.patch("/api/bikes/{bike_id}")
def update_bike(bike_id: int, update: BikeUpdate, user: dict = Depends(auth.get_current_user)):
    """
    Edit a bike's name, brand and/or icon. Only the fields actually sent are
    touched. This is the only way to give an icon to a bike that predates the
    `icon` column, or to correct/add one on a "Custom" bike that was never
    built from a template in the first place.
    """
    connection = database.get_connection()
    get_owned_bike_or_404(connection, bike_id, user["id"])

    fields = update.dict(exclude_unset=True)

    if "name" in fields and not (fields["name"] or "").strip():
        connection.close()
        raise HTTPException(status_code=400, detail="Bike name can't be empty.")
    if "icon" in fields:
        validate_bike_icon(fields["icon"], connection)

    if fields:
        assignments = ", ".join(f"{column} = ?" for column in fields)
        connection.execute(
            f"UPDATE bikes SET {assignments} WHERE id = ?",
            (*fields.values(), bike_id),
        )
        connection.commit()

    updated_row = connection.execute("SELECT * FROM bikes WHERE id = ?", (bike_id,)).fetchone()
    updated_bike = summarize_bike(connection, updated_row)
    connection.close()
    return updated_bike


@app.delete("/api/bikes/{bike_id}")
def delete_bike(bike_id: int, user: dict = Depends(auth.get_current_user)):
    """
    Permanently remove a bike along with everything that belongs to it: its
    components, their tasks and each task's history, and its logged rides
    (including imported ones - re-syncing the same period afterwards brings
    them back, since Strava is asked again from scratch). There is no undo,
    so the frontend confirms before ever calling this.
    """
    connection = database.get_connection()
    get_owned_bike_or_404(connection, bike_id, user["id"])

    database.delete_bike_data(connection, bike_id)
    connection.execute("DELETE FROM bikes WHERE id = ?", (bike_id,))
    connection.commit()
    connection.close()

    return {"deleted": True, "id": bike_id}


# ---------------------------------------------------------------------------
# Components
# ---------------------------------------------------------------------------

@app.get("/api/bikes/{bike_id}/components")
def list_components(bike_id: int, user: dict = Depends(auth.get_current_user)):
    """
    Return all components of one of your bikes, each enriched with the
    calculated wear fields (km_remaining, percent_used, status).
    """
    connection = database.get_connection()
    get_owned_bike_or_404(connection, bike_id, user["id"])
    components = load_components(connection, bike_id)
    connection.close()
    return components


@app.post("/api/bikes/{bike_id}/components")
def create_component(bike_id: int, component: ComponentCreate, user: dict = Depends(auth.get_current_user)):
    """
    Add a new part (chain, brakes, fork, ...) to one of your bikes, optionally
    with its first maintenance tasks in the same request.

    A task with no last-done date starts counting from every ride ever logged
    on this bike (it has never been done, so all of that wear applies) - not
    from 0, even though the part itself was just added.
    """
    if not component.name.strip():
        raise HTTPException(status_code=400, detail="Component name can't be empty.")

    connection = database.get_connection()
    get_owned_bike_or_404(connection, bike_id, user["id"])

    # Validate every task before writing anything, so a bad second task can't
    # leave a half-built component behind.
    task_fields = [clean_task_fields(task, connection) for task in (component.tasks or [])]

    spec = (component.spec or "").strip() or None
    cursor = connection.execute(
        "INSERT INTO components (bike_id, name, spec) VALUES (?, ?, ?)",
        (bike_id, component.name.strip(), spec),
    )
    component_id = cursor.lastrowid
    for fields in task_fields:
        insert_task(connection, component_id, fields)
    connection.commit()

    new_component = load_component(connection, bike_id, component_id)
    connection.close()
    return new_component


@app.patch("/api/components/{component_id}")
def update_component(component_id: int, update: ComponentUpdate, user: dict = Depends(auth.get_current_user)):
    """
    Rename a component and/or set its spec. That is all a component has of
    its own these days - intervals, costs and history belong to its tasks
    (see PATCH /api/tasks/{id}).
    """
    connection = database.get_connection()
    existing = get_owned_component_or_404(connection, component_id, user["id"])

    fields = update.dict(exclude_unset=True)
    if "name" in fields:
        if not (fields["name"] or "").strip():
            connection.close()
            raise HTTPException(status_code=400, detail="Component name can't be empty.")
        fields["name"] = fields["name"].strip()
    if "spec" in fields:
        # Blank means "no spec recorded" - store null rather than an empty string.
        fields["spec"] = (fields["spec"] or "").strip() or None

    if fields:
        assignments = ", ".join(f"{column} = ?" for column in fields)
        connection.execute(
            f"UPDATE components SET {assignments} WHERE id = ?",
            (*fields.values(), component_id),
        )
        connection.commit()

    updated = load_component(connection, existing["bike_id"], component_id)
    connection.close()
    return updated


@app.delete("/api/components/{component_id}")
def delete_component(component_id: int, user: dict = Depends(auth.get_current_user)):
    """
    Permanently remove a component along with all of its tasks and their
    history. Rides are left untouched - they belong to the bike, not to any
    one part.
    """
    connection = database.get_connection()
    get_owned_component_or_404(connection, component_id, user["id"])

    database.delete_component_tasks(connection, component_id)
    connection.execute("DELETE FROM components WHERE id = ?", (component_id,))
    connection.commit()
    connection.close()

    return {"deleted": True, "id": component_id}


# ---------------------------------------------------------------------------
# Tasks
#
# The actual maintenance jobs: one component usually has several (brakes get
# bled, their pads checked and their rotors measured, all on different
# schedules). Everything that used to live on a component - interval, typical
# cost, when it was last done, its history - lives here now.
# ---------------------------------------------------------------------------

@app.get("/api/components/{component_id}/tasks")
def list_tasks(component_id: int, user: dict = Depends(auth.get_current_user)):
    """Every task of one of your components, with its computed usage and status."""
    connection = database.get_connection()
    component = get_owned_component_or_404(connection, component_id, user["id"])
    tasks = load_tasks(connection, component["bike_id"], component_id)
    connection.close()
    return tasks


@app.post("/api/components/{component_id}/tasks")
def create_task(component_id: int, task: TaskCreate, user: dict = Depends(auth.get_current_user)):
    """Add a maintenance job to a component ("Bleed", "Check pad wear", ...)."""
    connection = database.get_connection()
    component = get_owned_component_or_404(connection, component_id, user["id"])

    fields = clean_task_fields(task, connection)
    task_id = insert_task(connection, component_id, fields)
    connection.commit()

    new_task = load_task(connection, component["bike_id"], task_id)
    connection.close()
    return new_task


@app.patch("/api/tasks/{task_id}")
def update_task(task_id: int, update: TaskUpdate, user: dict = Depends(auth.get_current_user)):
    """
    Edit a task: its name, any of its intervals, its typical cost and/or its
    last-done date. Send only the fields you want to change; send an interval
    as null to drop that interval type ("stop tracking months, km is enough").

    This is separate from POST .../complete on purpose: it never writes a
    history entry, it just edits the fields you send. Usage is always
    recomputed from the rides table (see compute_task_usage), so changing
    last_done_date here immediately changes how much wear counts towards the
    task too - exactly what you want when fixing bad data.
    """
    connection = database.get_connection()
    task = get_owned_task_or_404(connection, task_id, user["id"])

    # Only the fields actually present in the request body - so leaving a
    # field out means "don't touch it", while sending it as null means "clear it".
    fields = update.dict(exclude_unset=True)

    if "name" in fields:
        if not (fields["name"] or "").strip():
            connection.close()
            raise HTTPException(status_code=400, detail="Task name can't be empty.")
        fields["name"] = fields["name"].strip()

    if "condition_based" in fields:
        fields["condition_based"] = 1 if fields["condition_based"] else 0

    # What the task would look like once these changes are applied - the
    # "must have an interval or be condition-based" rule has to hold for the
    # result, not just for what was sent.
    merged = dict(task)
    merged.update(fields)
    check_task_schedule(merged, connection)

    if fields:
        assignments = ", ".join(f"{column} = ?" for column in fields)
        connection.execute(
            f"UPDATE tasks SET {assignments} WHERE id = ?",
            (*fields.values(), task_id),
        )
        connection.commit()

    updated = load_task(connection, task["bike_id"], task_id)
    connection.close()
    return updated


@app.delete("/api/tasks/{task_id}")
def delete_task(task_id: int, user: dict = Depends(auth.get_current_user)):
    """Permanently remove one task and its history. The component it belonged to stays."""
    connection = database.get_connection()
    get_owned_task_or_404(connection, task_id, user["id"])

    connection.execute("DELETE FROM task_log WHERE task_id = ?", (task_id,))
    connection.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    connection.commit()
    connection.close()

    return {"deleted": True, "id": task_id}


@app.get("/api/tasks/{task_id}/log")
def task_history(task_id: int, user: dict = Depends(auth.get_current_user)):
    """Everything logged against one task, newest first."""
    connection = database.get_connection()
    get_owned_task_or_404(connection, task_id, user["id"])
    rows = connection.execute(
        "SELECT * FROM task_log WHERE task_id = ? ORDER BY completed_at DESC, id DESC",
        (task_id,),
    ).fetchall()
    connection.close()
    return database.rows_to_list(rows)


# ---------------------------------------------------------------------------
# Rides
# ---------------------------------------------------------------------------

@app.get("/api/rides")
def list_rides(bike_id: int = None, user: dict = Depends(auth.get_current_user)):
    """
    Every ride across your bikes, newest first, each carrying the name of
    the bike it was ridden on so the list can be read without a bike picker.

    Pass ?bike_id=3 to get just one of your bikes' rides.
    """
    connection = database.get_connection()

    sql = """SELECT rides.*, bikes.name AS bike_name, bikes.brand AS bike_brand
               FROM rides
               JOIN bikes ON bikes.id = rides.bike_id
              WHERE bikes.user_id = ?"""
    parameters = [user["id"]]

    if bike_id is not None:
        get_owned_bike_or_404(connection, bike_id, user["id"])
        sql += " AND rides.bike_id = ?"
        parameters.append(bike_id)

    sql += " ORDER BY rides.date DESC, rides.id DESC"

    rows = connection.execute(sql, parameters).fetchall()
    connection.close()
    return database.rows_to_list(rows)


@app.post("/api/bikes/{bike_id}/rides")
def create_ride(bike_id: int, ride: RideCreate, user: dict = Depends(auth.get_current_user)):
    """
    Log a ride for one of your bikes. This is the heart of the app: every
    task's usage is computed on the fly from its bike's rides since the task
    was last done (see compute_task_usage), so simply adding the ride row
    here is enough to age every task on that bike - including ones that get
    added later, or whose last-done date gets edited afterwards.
    """
    connection = database.get_connection()
    get_owned_bike_or_404(connection, bike_id, user["id"])

    if ride.date:
        # The user picked a date in the form.
        cursor = connection.execute(
            """INSERT INTO rides (bike_id, distance_km, moving_time_hours, trail_name, date)
               VALUES (?, ?, ?, ?, ?)""",
            (bike_id, ride.distance_km, ride.moving_time_hours, ride.trail_name, ride.date),
        )
    else:
        # No date given - leave the column out so SQLite fills in datetime('now').
        cursor = connection.execute(
            """INSERT INTO rides (bike_id, distance_km, moving_time_hours, trail_name)
               VALUES (?, ?, ?, ?)""",
            (bike_id, ride.distance_km, ride.moving_time_hours, ride.trail_name),
        )
    connection.commit()

    new_row = connection.execute(
        "SELECT * FROM rides WHERE id = ?", (cursor.lastrowid,)
    ).fetchone()
    connection.close()
    return database.row_to_dict(new_row)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

@app.post("/api/tasks/{task_id}/complete")
def complete_task(task_id: int, done: TaskCompleteRequest, user: dict = Depends(auth.get_current_user)):
    """
    Tick a maintenance task off:
      - remember now as the last-done date (every one of its intervals then
        recomputes to ~0, since they all measure from that moment onwards)
      - write a row into task_log so you keep a maintenance history

    Condition-based tasks can be completed too - it just records that you
    looked at the part and dealt with it, which is what resets their
    "inspected recently" date.
    """
    connection = database.get_connection()
    task = get_owned_task_or_404(connection, task_id, user["id"])

    connection.execute(
        "UPDATE tasks SET last_done_date = datetime('now') WHERE id = ?", (task_id,)
    )
    connection.execute(
        "INSERT INTO task_log (task_id, cost_eur, notes) VALUES (?, ?, ?)",
        (task_id, done.cost_eur, done.notes),
    )
    connection.commit()

    updated = load_task(connection, task["bike_id"], task_id)
    connection.close()
    return updated


# ---------------------------------------------------------------------------
# Strava
#
# The flow, end to end:
#   1. You put your API credentials in .env         -> /api/strava/status says "configured"
#   2. You click "Connect"                          -> /api/strava/connect  (off to Strava)
#   3. Strava sends the browser back with a code    -> /api/strava/callback (we store tokens)
#   4. You match each Strava bike to a PitStop bike -> /api/bikes/{id}/strava-gear
#   5. You click "Sync"                             -> /api/strava/sync
#
# You register your own Strava API app (STRAVA_CLIENT_ID/SECRET in .env) and
# connect your Strava account to it. What ties that connection to the PitStop
# account that started it is the
# `state` parameter threaded through steps 2 and 3 (see auth.create_oauth_state).
# ---------------------------------------------------------------------------

def strava_call(function, *args, **kwargs):
    """
    Run something that talks to Strava and turn its failures into clean HTTP
    errors, so the frontend gets a readable message instead of a stack trace.
    """
    try:
        return function(*args, **kwargs)
    except strava.StravaNotConnected:
        raise HTTPException(status_code=400, detail="Strava is not connected yet.")
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 401:
            raise HTTPException(
                status_code=401,
                detail="Strava rejected the stored token. Please disconnect and connect again.",
            )
        if error.response.status_code == 429:
            raise HTTPException(
                status_code=429,
                detail="Strava's rate limit is reached. Please try again in about 15 minutes.",
            )
        raise HTTPException(
            status_code=502, detail=f"Strava returned an error ({error.response.status_code})."
        )
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Could not reach Strava. Are you online?")


@app.get("/api/strava/status")
def strava_status(user: dict = Depends(auth.get_current_user)):
    """
    What the frontend needs to decide which Strava panel to draw:
    do we have credentials, are you connected, and when did you last sync?
    """
    connection = database.get_connection()
    auth_row = strava.load_auth(connection, user["id"])
    connection.close()

    return {
        "configured": strava.is_configured(),
        "connected": auth_row is not None,
        "athlete_name": auth_row["athlete_name"] if auth_row else None,
        "last_synced_at": auth_row["last_synced_at"] if auth_row else None,
        "last_activity_date": auth_row["last_activity_date"] if auth_row else None,
    }


@app.get("/api/strava/connect")
def strava_connect(request: Request, user: dict = Depends(auth.get_current_user)):
    """
    Send the browser to Strava's authorization page. Mints a one-time state
    token first (see auth.create_oauth_state) so /api/strava/callback knows
    it's you when Strava redirects back.
    """
    if not strava.is_configured():
        raise HTTPException(
            status_code=400,
            detail="No Strava credentials found. Put STRAVA_CLIENT_ID and "
                   "STRAVA_CLIENT_SECRET in your .env file and restart the server.",
        )

    connection = database.get_connection()
    state = auth.create_oauth_state(connection, user["id"])
    connection.close()

    # Build the callback URL from the address you are actually using, so this
    # works on any host/port. `strava_callback` is the name of the function below.
    redirect_uri = str(request.url_for("strava_callback"))
    return RedirectResponse(strava.build_authorize_url(redirect_uri, state))


@app.get("/api/strava/callback")
def strava_callback(code: str = None, scope: str = "", error: str = None, state: str = None):
    """
    Where Strava sends the browser back after you click Authorize.

    Not behind auth.get_current_user - this is a plain top-level navigation
    Strava controls, not a fetch call from the page - so instead of relying
    on cookies, we recover which PitStop account started this from `state`
    (see auth.resolve_oauth_state). We swap the one-time `code` for tokens,
    store them against that account, and redirect to the frontend with a
    little flag in the URL so it can show the outcome.
    """
    if error or not code:
        # You hit "Cancel" on Strava's page.
        return RedirectResponse("/?strava=denied")

    # Strava lets you untick individual permissions. Without activity:read_all
    # we could connect but never read a single ride, so catch that early.
    if "activity:read_all" not in scope:
        return RedirectResponse("/?strava=missing_scope")

    connection = database.get_connection()
    user_id = auth.resolve_oauth_state(connection, state) if state else None
    if user_id is None:
        connection.close()
        # The state token was missing, already used, or too old - most
        # likely you took a long time on Strava's page, or opened the
        # authorize link twice. Just try connecting again.
        return RedirectResponse("/?strava=invalid_state")

    token_response = strava_call(strava.exchange_code_for_tokens, code)

    athlete = token_response.get("athlete") or {}
    athlete_name = " ".join(
        part for part in [athlete.get("firstname"), athlete.get("lastname")] if part
    ) or None

    strava.save_tokens(connection, user_id, token_response, athlete_name)
    connection.close()

    return RedirectResponse("/?strava=connected")


@app.post("/api/strava/disconnect")
def strava_disconnect(user: dict = Depends(auth.get_current_user)):
    """
    Forget your stored tokens. Your imported rides stay - only the connection
    goes away. To also revoke PitStop's access on Strava's side, remove it
    under Settings -> My Apps on strava.com.
    """
    connection = database.get_connection()
    connection.execute("DELETE FROM strava_auth WHERE user_id = ?", (user["id"],))
    connection.commit()
    connection.close()
    return {"connected": False}


@app.get("/api/strava/gear")
def strava_gear(user: dict = Depends(auth.get_current_user)):
    """
    List the bikes in your Strava gear locker, each with the PitStop bike it
    is currently linked to (or null). This is what the mapping UI draws.
    """
    connection = database.get_connection()

    access_token = strava_call(strava.get_access_token, connection, user["id"])
    athlete = strava_call(strava.fetch_athlete, access_token)

    # Which of your PitStop bikes claims which gear id.
    links = {
        row["strava_gear_id"]: row["id"]
        for row in connection.execute(
            "SELECT id, strava_gear_id FROM bikes WHERE user_id = ? AND strava_gear_id IS NOT NULL",
            (user["id"],),
        ).fetchall()
    }
    connection.close()

    return [
        {
            "strava_gear_id": gear.get("id"),
            "name": gear.get("name"),
            # Strava reports lifetime gear distance in metres.
            "distance_km": round(gear.get("distance", 0) / 1000.0, 1),
            "bike_id": links.get(gear.get("id")),
        }
        for gear in athlete.get("bikes", [])
    ]


@app.post("/api/bikes/{bike_id}/strava-gear")
def link_strava_gear(bike_id: int, link: StravaGearLink, user: dict = Depends(auth.get_current_user)):
    """
    Link one of your bikes to a Strava bike (or unlink it by sending null).

    A Strava bike can only belong to one of your PitStop bikes, otherwise a
    single activity would age two sets of components - so we clear the id
    from any other bike of yours first.

    Every ride already imported under that gear (see rides.strava_gear_id)
    moves over to `bike_id` too, not just what gets synced from now on - so
    replacing a bike with a new one and re-pointing its Strava gear at the
    replacement brings that gear's whole ride history with it, the way
    you'd expect "this is now that bike" to work. Unlinking (`strava_gear_id`
    sent as null) leaves existing rides exactly where they are - there's no
    new bike to move them to.
    """
    connection = database.get_connection()
    get_owned_bike_or_404(connection, bike_id, user["id"])

    if link.strava_gear_id:
        connection.execute(
            "UPDATE bikes SET strava_gear_id = NULL WHERE strava_gear_id = ? AND user_id = ?",
            (link.strava_gear_id, user["id"]),
        )

    connection.execute(
        "UPDATE bikes SET strava_gear_id = ? WHERE id = ?",
        (link.strava_gear_id or None, bike_id),
    )

    if link.strava_gear_id:
        connection.execute(
            """UPDATE rides SET bike_id = ?
                WHERE strava_gear_id = ? AND bike_id != ?
                  AND bike_id IN (SELECT id FROM bikes WHERE user_id = ?)""",
            (bike_id, link.strava_gear_id, bike_id, user["id"]),
        )

    connection.commit()

    updated_row = connection.execute("SELECT * FROM bikes WHERE id = ?", (bike_id,)).fetchone()
    connection.close()
    return database.row_to_dict(updated_row)


@app.post("/api/strava/sync")
def strava_sync(request: StravaSyncRequest, user: dict = Depends(auth.get_current_user)):
    """
    Import your Strava rides from `since` onwards and age the components of
    every bike they belong to. Returns a small report of what happened.

    Re-running this is safe: activities already imported are recognised by
    their Strava id and skipped, so no ride is ever counted twice.
    """
    connection = database.get_connection()
    try:
        result = strava_call(strava.sync_activities, connection, user["id"], request.since)
    finally:
        connection.close()
    return result
