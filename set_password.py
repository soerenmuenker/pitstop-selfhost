"""
Create the PitStop login, or reset its password.

PitStop has exactly one account. This script is the shell-side way to manage
it - useful if you didn't set PITSTOP_USERNAME / PITSTOP_PASSWORD in .env
before the first start, or if you've forgotten your password.

Usage:
    python set_password.py              # reset the password of the existing account
    python set_password.py <username>   # create the account (only if none exists yet),
                                        # or reset its password if <username> matches it

Once deployed in Docker, run it inside the running container instead:
    docker compose exec app python set_password.py

You'll be prompted for the new password (typed input is hidden). Resetting
the password signs out every existing session.
"""

import getpass
import sys

import auth
import database


def prompt_password():
    password = getpass.getpass("New password: ")
    if len(password) < 8:
        print("Please use a password of at least 8 characters.")
        sys.exit(1)
    if password != getpass.getpass("New password again: "):
        print("Passwords didn't match.")
        sys.exit(1)
    return password


def main():
    if len(sys.argv) > 2:
        print("Usage: python set_password.py [<username>]")
        sys.exit(1)
    requested = sys.argv[1].strip() if len(sys.argv) == 2 else None

    # Safe to run even if the tables already exist - see database.init_db.
    database.init_db()
    database.migrate_existing_data(auth.hash_password)

    connection = database.get_connection()
    try:
        existing = connection.execute("SELECT id, username FROM users ORDER BY id LIMIT 1").fetchone()

        if existing is None:
            if not requested:
                print("No account exists yet. Run: python set_password.py <username>")
                sys.exit(1)
            password = prompt_password()
            password_hash, password_salt = auth.hash_password(password)
            connection.execute(
                "INSERT INTO users (username, password_hash, password_salt) VALUES (?, ?, ?)",
                (requested, password_hash, password_salt),
            )
            connection.commit()
            # Attach any data that predates the account to it.
            database.migrate_existing_data(auth.hash_password)
            print(f'Created account "{requested}". You can log in now.')
            return

        if requested and requested != existing["username"]:
            print(
                f'PitStop is single-user and already has the account "{existing["username"]}". '
                "Run without a username to reset its password."
            )
            sys.exit(1)

        password = prompt_password()
        auth.change_password(connection, existing["id"], password)
        print(f'Password for "{existing["username"]}" changed. All sessions were signed out.')
    finally:
        connection.close()


if __name__ == "__main__":
    main()
