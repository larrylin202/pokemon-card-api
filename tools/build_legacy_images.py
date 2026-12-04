"""One-time: builds legacy_images.json from the pre-TCGdex data in git history.

TCGdex has no image for some cards (mostly promos and subsets). The old
pokemontcg.io data has one for most of them. This script matches those cards
across the two sources and records the old image URLs, which
pokemon_card_api.py then uses whenever TCGdex has no image.

Usage (from the repo root):
  python tools/build_legacy_images.py [old_commit]   # default: last pokemontcg.io data commit
"""

import json
import os
import re
import subprocess
import sys

OLD_COMMIT = sys.argv[1] if len(sys.argv) > 1 else "3ce93c4"
OUT_FILE = "legacy_images.json"


def norm_number(number):
    """'025' == '25', 'SV001' == 'SV1', 'GG01' == 'GG1'."""
    return re.sub(r"(?<!\d)0+(?=\d)", "", str(number)).lower()


def norm_name(name):
    """Compare names loosely: 'Basic Grass Energy' == 'Grass Energy'."""
    return re.sub(r"[^a-z0-9]", "", name.lower().replace("é", "e").replace("basic", ""))


def git_json(path):
    try:
        out = subprocess.run(["git", "show", f"{OLD_COMMIT}:{path}"], capture_output=True, check=True).stdout
        return json.loads(out)
    except (subprocess.CalledProcessError, ValueError):
        return None


def main():
    migration = json.load(open("api_data/id_migration.json"))
    old_sets_by_new = {}
    for old_id, new_id in migration.items():
        old_sets_by_new.setdefault(new_id, []).append(old_id)

    legacy, unmatched = {}, 0
    for name in sorted(os.listdir("api_data/sets")):
        new_set = name[: -len(".json")]
        cards = json.load(open(f"api_data/sets/{name}"))
        # Cards without a TCGdex image (including ones already filled from pokemontcg.io)
        missing = [c for c in cards if not c["images"]["small"] or "pokemontcg.io" in c["images"]["small"]]
        if not missing:
            continue

        old_by_number, old_by_name = {}, {}
        for old_set in old_sets_by_new.get(new_set, []):
            for old in git_json(f"api_data/sets/{old_set}.json") or []:
                images = old.get("images") or {}
                if images.get("small"):
                    urls = [images["small"], images.get("large") or images["small"]]
                    old_by_number.setdefault(norm_number(old["number"]), (old.get("name", ""), urls))
                    old_by_name.setdefault(norm_name(old.get("name", "")), []).append((norm_number(old["number"]), urls))

        leftovers = []
        for card in missing:
            match = old_by_number.get(norm_number(card["number"]))
            # Same number AND same name, so a renumbered set can never get the wrong picture
            if match and norm_name(match[0]) == norm_name(card["name"]):
                legacy[card["id"]] = match[1]
            else:
                leftovers.append(card)

        # Name-only fallback for sets numbered differently by the two sources
        # (e.g. Celebrations Classic Collection: old "15_A1", TCGdex "CC003"). Used only
        # when the name is unique on both sides AND the old card's number doesn't exist
        # in the new set: if it does, the old card is a different printing TCGdex already
        # lists (e.g. two Feraligatr promos), not a renumbering of this one.
        new_numbers = {norm_number(c["number"]) for c in cards}
        leftover_names = {}
        for card in leftovers:
            leftover_names.setdefault(norm_name(card["name"]), []).append(card)
        for card in leftovers:
            key = norm_name(card["name"])
            candidates = old_by_name.get(key, [])
            if len(candidates) == 1 and len(leftover_names[key]) == 1 and candidates[0][0] not in new_numbers:
                legacy[card["id"]] = candidates[0][1]
            else:
                unmatched += 1

    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(legacy, f, indent=0, sort_keys=True)
    print(f"{OUT_FILE}: {len(legacy)} images found, {unmatched} cards still without an image")


if __name__ == "__main__":
    main()
