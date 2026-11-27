# PitStop

PitStop tracks the wear on your bicycle parts and tells you when they need servicing.
You add your bikes, list the parts that wear out (chain, brakes, fork, ...), and give
each part the jobs it actually needs - brakes get bled, their pads checked, their
rotors measured - then log your rides.

Every job carries its own schedule, and a schedule can combine as many of these as
make sense:

| Interval type | Counts | Example |
| --- | --- | --- |
| Distance | km ridden | replace the chain every 2 000 km |
| Ride hours | moving time | fork lower-leg service every 50 hours |
| Rides | number of rides | wipe the stanchions every 3 rides |
| Calendar | months | bleed the brakes every 12 months |
| *(none)* | nothing - you judge by eye | replace the pads when they look thin |

A job with several intervals falls due on **whichever is reached first**, so a fork
service set to "50 hours or 6 months" comes up in spring whether you rode all winter
or not. A job with no interval at all never goes overdue - it gets the blue
**Monitor** badge and stays on your inspection list instead.

Every logged ride ages every job on that bike, so the app can show you at a glance -
as coloured progress bars - what is still fine, what is due soon and what is overdue.
Marking a job done resets all of its intervals at once and records it (with optional
cost and notes) in that job's history. A part shows a single badge: the worst of its
jobs, named, so you know what to actually do.

This is a **small, self-hosted, single-user tool**: you run your own copy, on your
own machine or a Raspberry Pi, with one password-protected login (see "Account"
below). There's no signup, no admin panel and no cloud service behind it - your
data stays in one SQLite file on your server.

## The interface

A dark, phone-shaped single page with three tabs along the bottom:

| Tab | What it's for |
| --- | --- |
| **Garage** | Every bike with its health at a glance. Tap a bike for its parts, a part for its tasks, a task for its detail view |
| **Rides** | The ride history across all bikes, newest first, filterable by bike and period. Imported rides carry a ⚡; typed ones a 🚵 |
| **Settings** | The Strava connection, bike-to-gear matching, and your bike list |

The Garage is a drill-down rather than a bike picker: **all bikes → one bike's
parts → one part's tasks → one task**. Each level's back button steps up exactly
one, and tapping the Garage tab always returns to the top. A bike's screen also
lists every job that needs doing across all its parts, worst first, so you don't
have to open each part to find them. Because nothing anywhere is
scoped to a "currently selected bike", the Rides tab can show every bike at once.

The page never reloads - it re-fetches and redraws whenever something changes, so what
you see always comes from the database rather than from local guesswork.

## Setup

You need Python 3.9 or newer. From inside the project folder:

```bash
# 1. Create a virtual environment (a private folder for this project's packages)
python3 -m venv venv

# 2. Activate it
source venv/bin/activate        # macOS / Linux
# venv\Scripts\activate         # Windows

# 3. Install the dependencies
pip install -r requirements.txt
```

## Running it

```bash
uvicorn main:app --reload
```

Then open **http://localhost:8000** in your browser.

`--reload` means the server restarts automatically whenever you edit a file - handy
while tinkering. The database file `pitstop.db` is created automatically on first
start; it is gitignored, so your ride data stays out of git. To start over from
scratch, just delete `pitstop.db` and restart.

## Account

PitStop has **exactly one login**. Before the first start, copy `.env.example`
to `.env` and set:

```
PITSTOP_USERNAME=you
PITSTOP_PASSWORD=at-least-8-characters
```

On first start the account is created from these two values; after that they're
ignored (you can blank the password out of `.env` again). There's no register
form - nobody else can create an account on your instance.

To create the account without `.env`, or to **reset a forgotten password**:

```bash
python set_password.py <username>   # creates the account if none exists yet
python set_password.py              # resets the password of the existing account
```

It prompts for the password (hidden as you type). A reset signs out every
existing session. You can also change your password from the Settings tab.

After 5 wrong passwords from the same address, logins from it are refused for
15 minutes, so the one password can't be brute-forced cheaply.

## Strava sync

Instead of typing every ride in by hand, PitStop can pull them from Strava.

### One-time setup

You register your own (free) Strava API application, then click **Connect with
Strava** in the Settings tab to authorize your account, the same way you'd
connect any app.

1. Go to **https://www.strava.com/settings/api** and create an API application.
   Any name and website will do.
2. Set **Authorization Callback Domain** to exactly the host the app is
   reachable on right now (no `http://`, no port) - `localhost` for local dev,
   or the current Cloudflare Tunnel hostname once it's deployed (see "Running
   on a Raspberry Pi" below). This is the one field people usually get wrong,
   and the one thing you'll need to update if that hostname ever changes.
3. Copy `.env.example` to `.env` and paste in the **Client ID** and
   **Client Secret** that Strava shows you:

   ```bash
   cp .env.example .env
   ```

   ```
   STRAVA_CLIENT_ID=123456
   STRAVA_CLIENT_SECRET=your-secret-here
   ```

4. Restart the server. The Strava card on the page now offers a
   **Connect with Strava** button.

`.env` is gitignored, so your secret never lands in git.

### Using it

- **Connect** sends you to Strava, where you approve access. Leave the activity
  checkboxes ticked - without them PitStop can't read a single ride.
- **Match your bikes** maps each bike in your Strava gear locker to a PitStop
  bike. This is what tells the sync which components a ride should wear out.
  A Strava bike you don't match is simply ignored.
- **Sync now** imports every ride since the date you pick. The first time,
  pick a date that makes sense for your components - typically the day you last
  serviced them. Afterwards the date box starts where the last sync ended, so
  you don't get gaps.

Things worth knowing:

- **Syncing twice is safe.** Each imported ride stores its Strava activity id in
  a `UNIQUE` column, so a ride can never be counted twice - re-syncing the same
  period just reports "already imported".
- **Indoor and trainer rides are skipped.** A Zwift session wears your chain but
  not your tires or brake pads, so counting it would overstate your wear.
- **Only bike activities count.** Runs, hikes and swims are ignored.
- **Disconnecting keeps your rides.** It only forgets the stored tokens. To also
  revoke PitStop's access on Strava's side, remove it under *Settings → My Apps*
  on strava.com.

### Replacing a bike

Got rid of the old bike and want its history to follow the replacement? Point
the *same* Strava gear at the new PitStop bike instead (Settings → Strava →
match your bikes) - every ride already imported under that gear moves over
automatically, not just what syncs from then on, so the new bike inherits the
old one's whole Strava history in one step. The old bike is left empty and
un-linked; delete it once you've checked the move looks right.

This only works for rides imported *after upgrading to this version* - older
imports never had their Strava gear recorded, so there's nothing for the
relink to match against. `database.migrate_existing_data` backfills what it
can guess (whichever gear a bike is linked to *right now*) the moment you
upgrade, so a bike whose gear mapping hasn't changed recovers automatically.
If you already relinked a gear *before* upgrading, though, that guess no
longer holds - the fix can't retroactively know what it used to be. For that
one-time situation, move the stuck rides by hand instead:
```bash
python reassign_rides.py <old-bike-name> <new-bike-name>
```
(`docker compose exec app python reassign_rides.py ...` if you're running in
Docker.) It shows you what would move and asks for confirmation first.

## Data model

Nine SQLite tables (created automatically by `database.py`):

- **users** - the single account (username, password hash+salt,
  `last_login_at`, and an unused `is_admin` column kept for schema
  compatibility). Created by the `PITSTOP_USERNAME`/`PITSTOP_PASSWORD`
  bootstrap or by `set_password.py`.
- **sessions** - one row per logged-in browser. The cookie holds the token;
  deleting the row (logout, or letting it expire) ends that session.
- **oauth_states** - short-lived, single-use tokens that carry "this login
  clicked Connect" across the redirect to Strava and back.
- **bikes** - one row per bicycle (name, brand), owned by the account.
  `strava_gear_id` links it to a bike in your Strava gear locker.
- **components** - the parts, each belonging to one bike (ownership follows the
  bike - there's no separate owner column here). Just a name: everything
  schedulable lives on its tasks.
- **tasks** - the maintenance jobs, one or more per component. Holds the four
  interval columns (`interval_km`, `interval_hours`, `interval_rides`,
  `interval_months` - any combination may be set), the `condition_based` flag
  for jobs with no schedule, a typical cost, and `last_done_date`, which is the
  baseline every interval measures from.
- **rides** - one row per ride, belonging to one bike. Logging a ride ages every
  task on that bike. `moving_time_hours` is what hours-based tasks count (Strava
  fills it in; it's optional when typing a ride by hand). `source` is `manual` or
  `strava`, and `strava_activity_id` is what makes re-syncing safe.
  `strava_gear_id` (Strava rides only) is which Strava bike the activity was
  actually recorded under - independent of `bike_id`, which is just whichever
  PitStop bike that gear currently maps to - so that relinking the gear to a
  different bike (see "Replacing a bike") can find every ride that belongs to
  it and move the whole history, not just what syncs from then on.
- **task_log** - the maintenance history: one row per completion of a task, with
  optional cost and notes.
- **strava_auth** - at most one row, holding your Strava OAuth tokens.

So the shape is: **users → bikes → components → tasks**, and **bikes → rides**,
with **tasks → task_log** as the history.

Nothing about wear is stored. Usage, percentages and the `ok` / `due_soon` /
`overdue` / `monitor` status are all calculated per request from the rides table
and each task's `last_done_date` (see `add_task_status` in `main.py`), so they
can never get out of sync - and correcting a last-done date immediately
recalculates everything that depends on it. Each interval a task has is measured
separately and the one closest to its limit decides the status: `due_soon` at 80%
of that interval, `overdue` at 100%. A task with no intervals is `monitor` and
has no percentage at all. A component's badge is the worst of its tasks, and a
bike's is the worst of its components.

Upgrading an older install is automatic. `database._migrate_components_to_tasks`
turns each old single-interval component into a component plus one task named
"Service" carrying its interval, cost and service date, and copies its
`service_log` rows into `task_log`. Component ids are preserved and the step is a
no-op once it has run, so it's safe on every start. `database._backfill_ride_gear_ids`
does the equivalent for older Strava imports, stamping each one with whichever
gear its bike is currently linked to (see "Replacing a bike" above for the one
case that can't recover automatically).

## Running on a Raspberry Pi

The app is packaged as a Docker container, so it runs the same way anywhere
Docker does - a Pi you already have is a genuinely free place to start, kept
reachable from the internet through a Cloudflare Tunnel rather than opening
a port on your router (which plenty of home ISPs block outright via CGNAT -
the tunnel makes an *outbound* connection instead, so it works regardless).

This walkthrough assumes you already have a domain added to a (free)
Cloudflare account, and sets up a **named tunnel** - a permanent hostname
that survives reboots and restarts. If you don't have a domain yet and just
want to try PitStop out first, skip to "A permanent URL" below for the
zero-setup alternative.

1. **Install Docker** on Raspberry Pi OS, if you haven't already:
   ```bash
   curl -fsSL https://get.docker.com | sh
   ```
2. **Copy the project onto the Pi** (`git clone`, `scp`, whatever's easiest),
   and create `.env` there from `.env.example` - fill in `PITSTOP_USERNAME`,
   `PITSTOP_PASSWORD`, and your Strava credentials once you have them (step 5).
3. **Connect the tunnel to your domain** - a one-time setup. It creates the
   tunnel's identity (an account certificate plus per-tunnel credentials) in
   `./cloudflared/`, which `docker-compose.yml` mounts into the
   `cloudflared` service - it's gitignored, and as sensitive as an API key,
   so it stays on the Pi and never goes near git.

   The commands below run as `--user root` and mount into
   `/root/.cloudflared` - `cloudflared` looks up whichever user it's
   actually running as in the system's user database to find its home
   directory (it doesn't read `$HOME`), so which path applies depends on
   which user runs it. `--user root` makes that `/root`, and also means
   the container can read/write `./cloudflared` regardless of which uid
   owns it on your Pi:
   ```bash
   mkdir -p cloudflared
   docker run -it --rm --user root -v "$(pwd)/cloudflared:/root/.cloudflared" \
     cloudflare/cloudflared:latest tunnel login
   ```
   This prints a URL - open it in a browser on your phone or laptop (not
   the Pi itself), log into Cloudflare, and pick the domain to authorize.
   Check `ls cloudflared/` afterwards for a `cert.pem` before continuing -
   if it's not there, the login didn't actually persist and needs redoing.
   Then create the tunnel and point a subdomain at it (swap `pitstop` and
   the hostname below for your own if you're naming things differently):
   ```bash
   docker run -it --rm --user root -v "$(pwd)/cloudflared:/root/.cloudflared" \
     cloudflare/cloudflared:latest tunnel create pitstop
   docker run -it --rm --user root -v "$(pwd)/cloudflared:/root/.cloudflared" \
     cloudflare/cloudflared:latest tunnel route dns pitstop pitstop.yourdomain.tld
   ```
   `tunnel create` prints a **Tunnel ID** (a UUID) - copy it into
   `cloudflared/config.yml`:
   ```bash
   cat > cloudflared/config.yml <<EOF
   tunnel: <TUNNEL-ID>
   credentials-file: /root/.cloudflared/<TUNNEL-ID>.json
   ingress:
     - hostname: pitstop.yourdomain.tld
       service: http://app:8000
     - service: http_status:404
   EOF
   ```
4. **Start everything**:
   ```bash
   docker compose up -d --build
   ```
   This builds the image right on the Pi (its arm64 CPU pulls the matching
   base image automatically - no cross-compiling needed) and starts both the
   app and the tunnel. Confirm the app itself is up first, from another
   device on your home network: `http://<pi's-lan-ip>:8000`. Then confirm
   your domain loads too - ideally from your phone on cellular, not home
   WiFi, to prove it's genuinely reachable from outside the house.
5. **Point Strava at it**: put your domain into the Strava API
   application's **Authorization Callback Domain** (see "Strava sync"
   above), then connect your account from the Settings tab as usual.

**Before you put it on the internet:** if your instance is publicly reachable,
any legal requirements that apply to running a website where you live (for
example a legal notice or privacy policy) are your responsibility. PitStop
doesn't ship one.

### Deploying updates later

```bash
git pull
docker compose up -d --build app
```

Scoping to `app` rebuilds and restarts only the app container. With a named
tunnel this is mostly a courtesy rather than a necessity (see below) - but
there's still no reason to restart `cloudflared` when nothing about it
changed.

### A permanent URL

Set up as above, `cloudflared` reads its identity from
`./cloudflared/config.yml` and a real domain, so its hostname is
permanent - restarting the container for any reason (a Pi reboot, a crash,
an unscoped `docker compose up -d --build`) reconnects the exact same
tunnel at the exact same URL. No updating Strava's callback domain after the
fact.

If you don't have a domain yet and just want to try PitStop out first,
`cloudflared` also works with **zero setup** via Cloudflare's free quick
tunnel: skip step 3 above, and swap `cloudflared`'s `command:` in
`docker-compose.yml` for `tunnel --url http://app:8000`. The trade-off is
right there in the name - its `https://xxxx.trycloudflare.com` hostname is
randomly generated and changes every time the container restarts, so
you'd need to re-check `docker compose logs cloudflared` and update
Strava's callback domain each time that happens. In that mode, *do* always
scope updates to `docker compose up -d --build app` - restarting
`cloudflared` unscoped is exactly what breaks the URL. When you're ready
for something permanent, buying a cheap domain and following the numbered
steps above is the whole upgrade - no code changes either way.

## Files

| File | What's in it |
| --- | --- |
| `main.py` | The FastAPI app and all API endpoints |
| `database.py` | SQLite connection helper, the table definitions, first-start account creation, and schema upgrades |
| `auth.py` | Login sessions, password hashing, and the Strava OAuth state handoff |
| `set_password.py` | Command-line script to create the login or reset its password |
| `reassign_rides.py` | Command-line script to move a bike's ride history onto a different bike (see "Replacing a bike") |
| `models.py` | Pydantic models describing the accepted request bodies |
| `strava.py` | The Strava OAuth dance and the ride import logic |
| `static/index.html` | The whole frontend: HTML, CSS and vanilla JavaScript in one file |
| `static/icons/` | Part and bike-type icons (thin white line art, transparent background) - see `ICONS`/`iconFor` in `static/index.html` for the name-to-icon matching |
| `.env.example` | Template for your Strava API credentials and login - copy to `.env` |
| `Dockerfile` / `docker-compose.yml` / `.dockerignore` | Packaging for running the app in Docker (see "Running on a Raspberry Pi") |
| `icon.png` | App icon, uploaded to Strava when creating the API application |
| `icon.svg` | Editable source of the icon |

## License

MIT - see [LICENSE](LICENSE).
