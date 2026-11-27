"""
Pydantic models describing the JSON bodies the API accepts.

FastAPI uses these to automatically validate incoming requests: if the browser
sends a ride without `distance_km`, FastAPI rejects it before our code runs.

`Optional[...] = None` means "this field may be left out".
"""

from typing import List, Optional
from pydantic import BaseModel


class LoginRequest(BaseModel):
    """Body for POST /api/auth/login."""
    username: str
    password: str


class PasswordChangeRequest(BaseModel):
    """Body for POST /api/auth/change-password. `current_password` is required as confirmation."""
    current_password: str
    new_password: str


class BikeCreate(BaseModel):
    """
    Body for POST /api/bikes.

    `template_id` is optional: pass the `id` of one of GET /api/bike-templates'
    entries ("full_suspension_mtb", "gravel", ...) to pre-populate the new bike
    with that bike type's usual components and tasks. Leave it out for an
    empty bike, same as before templates existed.

    `last_serviced_date` is the date you bought the bike, or last had it fully
    serviced - it's only useful alongside `template_id`, since it becomes the
    starting "last done" date for every task the template creates (a task the
    template itself already dates is left alone). There's nothing per-task to
    apply it to on an empty bike.
    """
    name: str
    brand: Optional[str] = None
    template_id: Optional[str] = None
    last_serviced_date: Optional[str] = None


class BikeUpdate(BaseModel):
    """
    Body for PATCH /api/bikes/{bike_id}. Only the fields actually sent are
    touched. `icon` must be one of main.py's BIKE_ICON_CHOICES (or null, to
    fall back to the generic icon) - it's picked from a fixed set of buttons
    in the UI, never typed in, so anything else is rejected.
    """
    name: Optional[str] = None
    brand: Optional[str] = None
    icon: Optional[str] = None


class TaskCreate(BaseModel):
    """
    Body for POST /api/components/{component_id}/tasks - one maintenance job
    on a part ("Bleed", "Check pad wear", "Measure rotor thickness").

    Set as many `interval_*` fields as apply and the task falls due on
    whichever is reached first: brakes might want bleeding every 6 months
    *or* every 60 riding hours. Set none of them and pass
    `condition_based: true` instead for the jobs that have no schedule -
    those are flagged for inspection rather than ever going overdue.

    `last_done_date` lets you record when the job was *actually* last done
    when you first add it (e.g. "2026-03-01"), instead of it counting as
    never done.
    """
    name: str
    interval_km: Optional[float] = None
    interval_hours: Optional[float] = None
    interval_rides: Optional[int] = None
    interval_months: Optional[float] = None
    condition_based: Optional[bool] = False
    avg_cost_eur: Optional[float] = None
    last_done_date: Optional[str] = None


class TaskUpdate(BaseModel):
    """
    Body for PATCH /api/tasks/{task_id}. Every field is optional - send only
    the ones you want to change, the rest are left alone (we use
    `.dict(exclude_unset=True)` in main.py to tell "not sent" apart from
    "sent as null").

    Unlike POST .../complete (which resets the baseline to "now" and writes a
    history entry), this never touches the history - it just edits the fields
    you send. That makes it safe for both fixing a typo in the name and
    correcting a wrong last-done date.

    Any `interval_*` may be sent as null to drop that interval type from the
    task; so may `last_done_date` and `avg_cost_eur`, clearing them back to
    "never done" / "no typical cost set".
    """
    name: Optional[str] = None
    interval_km: Optional[float] = None
    interval_hours: Optional[float] = None
    interval_rides: Optional[int] = None
    interval_months: Optional[float] = None
    condition_based: Optional[bool] = None
    avg_cost_eur: Optional[float] = None
    last_done_date: Optional[str] = None


class ComponentCreate(BaseModel):
    """
    Body for POST /api/bikes/{bike_id}/components.

    `tasks` is optional: a component with no tasks yet is perfectly valid
    (it just has nothing to be due), but the add-a-part form usually knows
    the first job already, so it can send it in the same request.

    `spec` is optional free text for the exact manufacturer, model and
    version of the part ("Shimano GRX400", "RockShox Pike Ultimate 2023") -
    handy the day you need to order a matching spare and can't remember
    which version you're running.
    """
    name: str
    spec: Optional[str] = None
    tasks: Optional[List[TaskCreate]] = None


class ComponentUpdate(BaseModel):
    """
    Body for PATCH /api/components/{component_id}. A component is only a name
    and an optional spec these days - everything schedulable about it lives
    on its tasks. Send `spec` as an empty string or null to clear it.
    """
    name: Optional[str] = None
    spec: Optional[str] = None


class RideCreate(BaseModel):
    """
    Body for POST /api/bikes/{bike_id}/rides.
    `date` is a plain string (e.g. "2026-08-04"); if left out we use the current time.
    `moving_time_hours` is optional and only matters if you track any
    hours-based tasks (suspension service, typically).
    """
    distance_km: float
    moving_time_hours: Optional[float] = None
    trail_name: Optional[str] = None
    date: Optional[str] = None


class TaskCompleteRequest(BaseModel):
    """
    Body for POST /api/tasks/{task_id}/complete.
    Everything is optional - you can just tick a task off with an empty body.
    """
    cost_eur: Optional[float] = None
    notes: Optional[str] = None


class StravaGearLink(BaseModel):
    """
    Body for POST /api/bikes/{bike_id}/strava-gear.
    `strava_gear_id` is the id of a bike in your Strava gear list (e.g. "b1234567").
    Send null to unlink the bike again.
    """
    strava_gear_id: Optional[str] = None


class StravaSyncRequest(BaseModel):
    """
    Body for POST /api/strava/sync.
    `since` is a plain date string ("2026-08-01"): only activities from that
    day onwards are looked at.
    """
    since: str
