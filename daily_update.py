"""Daily refresh: re-syncs cards and prices for the newest sets only.

The full catalog is rebuilt monthly by pokemon_card_api.py.
"""

import sys

import pokemon_card_api as api

RECENT_SET_COUNT = 25
DAILY_MAX_AGE_HOURS = 20  # lets a same-day rerun skip sets that already succeeded

if __name__ == "__main__":
    force = "--force" in sys.argv
    manifest, raw_sets, tracker = api.prepare()

    recent = [s["id"] for s in manifest[-RECENT_SET_COUNT:]]
    print(f"Refreshing {len(recent)} newest sets: {', '.join(recent)}")
    failures = api.run(recent, raw_sets, tracker, manifest, None if force else DAILY_MAX_AGE_HOURS)
    sys.exit(1 if len(failures) > len(recent) // 2 else 0)
