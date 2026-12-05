"""Create the demo accounts in Supabase Auth (free-tier deployment). Idempotent.

    uv run python scripts/seed_supabase_users.py

Reads SUPABASE_URL and SUPABASE_SECRET_KEY from the environment (.env), plus:
    AF_DEMO_PASSWORD      password of amira, mateo and robert
    AF_ADVISOR_PASSWORD   password of the `advisor` account (group `advisor`)
Passwords are never printed and never stored in the repository.
"""

from __future__ import annotations

import os
import sys

from fastapi import HTTPException

from alphaforge import (
    auth_supabase,
    config,  # noqa: F401  (loads .env)
)

ACCOUNTS = [
    ("amira", "AF_DEMO_PASSWORD", []),
    ("mateo", "AF_DEMO_PASSWORD", []),
    ("robert", "AF_DEMO_PASSWORD", []),
    ("advisor", "AF_ADVISOR_PASSWORD", ["advisor"]),
]


def main() -> int:
    missing = [env for _, env, _ in ACCOUNTS if not os.getenv(env)]
    if missing:
        print(f"missing environment variable(s): {sorted(set(missing))}")
        return 1
    for username, env, groups in ACCOUNTS:
        try:
            auth_supabase.create_user(username, os.environ[env], groups=groups)
            print(f"created  {username} {groups or ''}")
        except HTTPException as e:
            if e.status_code == 409:
                print(f"exists   {username}")
            else:
                print(f"FAILED   {username}: {e.detail}")
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
