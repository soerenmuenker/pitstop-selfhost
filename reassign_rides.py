"""
Move a bike's ride history to a different bike.

Normally this never needs doing by hand: pointing a Strava gear at a
different PitStop bike (Settings > Strava > gear mapping) automatically
brings that gear's whole ride history with it - see main.py's
link_strava_gear. This script is the manual fallback for rides that are
already stuck on the wrong bike because they were imported *before*
rides.strava_gear_id existed to make that automatic - the relink has
nothing to match against for them, so they never move on their own no
matter how many times you redo the mapping.

Usage:
    python reassign_rides.py <from-bike> <to-bike> [--all]

<from-bike> and <to-bike> are bike names (case-sensitive - must match
exactly one bike each) or ids; use an id if two bikes share a name. By
default only Strava-imported rides move - manually logged ones are left
alone. Pass --all to move every ride regardless of source, e.g. you're
retiring <from-bike> outright and want its whole history to follow.

Once deployed in Docker, run it inside the running container instead:
    docker compose exec app python reassign_rides.py <from-bike> <to-bike>

Asks for confirmation before changing anything, and only ever touches
rides.bike_id - components, tasks and their history are untouched (a task's
usage is always computed fresh from the rides table, so it re-dates itself
against whichever bike its rides now belong to).
"""

import sys

import database


def find_bike(connection, identifier):
    if identifier.isdigit():
        row = connection.execute("SELECT * FROM bikes WHERE id = ?", (int(identifier),)).fetchone()
        if row is None:
            print(f"No bike with id {identifier}.")
            sys.exit(1)
        return row

    rows = connection.execute("SELECT * FROM bikes WHERE name = ?", (identifier,)).fetchall()
    if not rows:
        print(f'No bike named "{identifier}" - names are case-sensitive, check the exact '
              "spelling shown in the app.")
        sys.exit(1)
    if len(rows) > 1:
        print(f'More than one bike is named "{identifier}":')
        for row in rows:
            print(f"  id {row['id']}, owned by user_id {row['user_id']}")
        print("Re-run with the id instead of the name to pick one.")
        sys.exit(1)
    return rows[0]


def main():
    move_all = "--all" in sys.argv[1:]
    args = [a for a in sys.argv[1:] if a != "--all"]
    if len(args) != 2:
        print("Usage: python reassign_rides.py <from-bike> <to-bike> [--all]")
        sys.exit(1)

    connection = database.get_connection()
    try:
        from_bike = find_bike(connection, args[0])
        to_bike = find_bike(connection, args[1])

        if from_bike["id"] == to_bike["id"]:
            print("Those are the same bike.")
            sys.exit(1)

        source_clause = "" if move_all else "AND source = 'strava'"
        count, total_km = connection.execute(
            f"SELECT COUNT(*), COALESCE(SUM(distance_km), 0) FROM rides "
            f"WHERE bike_id = ? {source_clause}",
            (from_bike["id"],),
        ).fetchone()

        kind = "ride(s)" if move_all else "Strava-imported ride(s)"
        if count == 0:
            print(f'"{from_bike["name"]}" has no {kind} to move.')
            sys.exit(0)

        print(
            f'Moving {count} {kind} totaling {round(total_km, 1)} km '
            f'from "{from_bike["name"]}" (id {from_bike["id"]}) '
            f'to "{to_bike["name"]}" (id {to_bike["id"]}).'
        )
        if input("Type yes to continue: ").strip().lower() != "yes":
            print("Cancelled - nothing changed.")
            sys.exit(0)

        connection.execute(
            f"UPDATE rides SET bike_id = ? WHERE bike_id = ? {source_clause}",
            (to_bike["id"], from_bike["id"]),
        )
        connection.commit()
        print(f'Done - "{to_bike["name"]}" now carries that ride history.')
    finally:
        connection.close()


if __name__ == "__main__":
    main()
