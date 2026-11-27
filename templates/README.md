# Bike templates

Each `.json` file here is one entry in the "choose your bike type" step of
Add a bike. Picking one pre-populates the new bike with a typical component
and task set for that kind of riding - you edit, add to, or delete any of it
afterwards exactly like a part you typed in by hand. It's a starting point,
not a permanent link back to the template: nothing here is referenced again
once the bike is created.

`main.py`'s `load_bike_templates()` reads every `*.json` file in this folder
fresh on each request - drop in a new file (or edit one) and it shows up
without restarting the server. A file that fails to parse, or is missing
`id`/`label`/`components`, is silently skipped rather than crashing the list.

## Shape

```jsonc
{
  "id": "gravel",                 // stable slug - stays constant across edits, used by POST /api/bikes
  "label": "Gravel",              // shown in the bike-type picker
  "icon": "gravel_road_bike.png",  // filename under static/icons/, shown next to the label in the preview
  "description": "...",           // one line, shown under the label
  "source": "...",                // optional attribution/footnote, shown in small print
  "components": [
    {
      "name": "Chain",            // becomes a component, exactly like one you'd type into "Add a component"
      "tasks": [
        {
          "name": "Clean and re-lube",   // becomes a task on that component
          "interval_km": 150,            // any combination of the four interval fields below
          "interval_hours": null,        //   may be set at once - the task falls due on
          "interval_rides": null,        //   whichever is reached first (see add_task_status
          "interval_months": null,       //   in main.py)
          "condition_based": false,      // true = no interval at all, just an inspection reminder
          "avg_cost_eur": null,          // optional typical cost
          "note": "Sooner after wet or muddy rides."   // optional, UI-only - see below
        }
      ]
    }
  ]
}
```

Omit any interval field you don't need rather than setting it to `null` or
`0` - it comes out the same (see `task_fields_from_dict` in `main.py`), but
an omitted field is easier to read. A task needs **either** at least one
interval **or** `"condition_based": true` - never both, never neither; that's
the same rule the "Add a task" form enforces, checked identically here (see
`check_task_schedule`).

`note` is the one field that isn't part of Pitstop's task model - there's
nowhere on a task to store free text like this once it's created. It's kept
only for the picker's preview (`renderPresetTasks`-style "Comes with:" list
in `static/index.html`) so you can see *why* an interval is what it is before
committing to it; it is never written to the database. Everything else in a
task object maps straight onto a column in the `tasks` table.

## Adding your own

Copy the shape above, give it an `id` that isn't already taken, and drop the
file in this folder. There's no registration step - the next `GET
/api/bike-templates` picks it up.
