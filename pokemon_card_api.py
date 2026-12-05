"""Builds the static card API (api_data/) from TCGdex (https://tcgdex.dev).

Output files keep the shape the iOS app already decodes:
  sets_manifest.json        [{id, name, printedTotal, total, releaseDate "YYYY/MM/DD"}]
  sets/{setId}.json         [{id, name, number, images{small, large}, availableVariants,
                              variantDetails?: [{type, subtype?, size?, stamp?, foil?}]}]
  prices/{setId}_prices.json {number: {variantKey: marketPriceUSD}}
  search_index.json         [{i: cardId, n: name, u: number, s: setId, m: smallImage}]
  id_migration.json         {oldPokemontcgSetId: tcgdexSetId}  (built once)

Usage:
  python pokemon_card_api.py            # full catalog; skips sets synced in the last 25 days
  python pokemon_card_api.py --force    # full catalog, ignore the tracker
"""

import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests

BASE_URL = "https://api.tcgdex.net/v2/en"
OUTPUT_DIR = "api_data"
SETS_DIR = f"{OUTPUT_DIR}/sets"
PRICES_DIR = f"{OUTPUT_DIR}/prices"
MANIFEST_FILE = f"{OUTPUT_DIR}/sets_manifest.json"
TRACKER_FILE = f"{OUTPUT_DIR}/sync_tracker_tcgdex.json"
LEGACY_TRACKER_FILE = f"{OUTPUT_DIR}/sync_tracker.json"  # pokemontcg.io era
INDEX_FILE = f"{OUTPUT_DIR}/search_index.json"
MIGRATION_FILE = f"{OUTPUT_DIR}/id_migration.json"
# Old pokemontcg.io image URLs for cards TCGdex has no image for (built by tools/build_legacy_images.py)
LEGACY_IMAGES_FILE = "legacy_images.json"

# Bump when the set file format changes, so every set is rebuilt on the next run.
# 2: cards carry variantDetails
SCHEMA_VERSION = 2

# Pokémon TCG Pocket is a digital-only game; this API covers physical cards.
EXCLUDED_SERIES = {"tcgp"}

FULL_SYNC_MAX_AGE_HOURS = 24 * 25
WORKERS = 8

HEADERS = {"User-Agent": "PokemonCardScanner/1.0", "Accept": "application/json"}

# TCGdex variant flags -> variant keys the app understands
VARIANT_KEYS = {
    "normal": "normal",
    "holo": "holofoil",
    "reverse": "reverseHolofoil",
    "firstEdition": "1stEditionHolofoil",
}
VARIANT_ORDER = ["normal", "holofoil", "reverseHolofoil", "1stEditionHolofoil"]

# TCGplayer price keys from TCGdex ("reverse-holofoil") -> app variant keys
def price_key(raw):
    k = raw.replace("-", "").replace("_", "").lower()
    return {
        "normal": "normal",
        "holofoil": "holofoil",
        "reverseholofoil": "reverseHolofoil",
        "1steditionholofoil": "1stEditionHolofoil",
        "1stedition": "1stEditionHolofoil",
    }.get(k)


_session = requests.Session()
_session.headers.update(HEADERS)


def get_json(url, attempts=8):
    """GET with retry/backoff. Returns parsed JSON or None; never raises."""
    backoff = 1.0
    for attempt in range(1, attempts + 1):
        try:
            res = _session.get(url, timeout=20)
            if res.status_code == 200:
                return res.json()
            if res.status_code == 404:
                return None
            if res.status_code not in (429, 500, 502, 503, 504):
                print(f"HTTP {res.status_code} for {url}")
                return None
        except (requests.exceptions.RequestException, ValueError) as e:
            if attempt == attempts:
                print(f"Giving up on {url}: {type(e).__name__}")
        time.sleep(backoff)
        backoff = min(backoff * 1.7, 30)
    return None


# ---------- tracker / io helpers ----------

def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, data, pretty=False):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        if pretty:
            json.dump(data, f, indent=2, ensure_ascii=False)
        else:
            json.dump(data, f, separators=(",", ":"), ensure_ascii=False)
    os.replace(tmp, path)


def is_fresh(set_id, tracker, max_age_hours):
    if not (os.path.exists(f"{SETS_DIR}/{set_id}.json") and os.path.exists(f"{PRICES_DIR}/{set_id}_prices.json")):
        return False
    try:
        entry = tracker[set_id]
        if not isinstance(entry, dict) or entry.get("schema") != SCHEMA_VERSION:
            return False  # built by an older version of this script
        last = datetime.fromisoformat(entry["at"])
        return (datetime.now(timezone.utc) - last).total_seconds() < max_age_hours * 3600
    except Exception:
        return False


# ---------- sets ----------

def fetch_set_details():
    """Returns [{id, name, printedTotal, total, releaseDate}] for every set, oldest first."""
    print("Fetching set list from TCGdex...")
    summaries = get_json(f"{BASE_URL}/sets")
    if not summaries:
        raise RuntimeError("Could not fetch the TCGdex set list")

    def detail(summary):
        return get_json(f"{BASE_URL}/sets/{summary['id']}")

    with ThreadPoolExecutor(WORKERS) as pool:
        details = list(pool.map(detail, summaries))

    manifest = []
    raw_sets = {}
    for summary, d in zip(summaries, details):
        if not d:
            print(f"Warning: no details for set {summary['id']}, skipping")
            continue
        if (d.get("serie") or {}).get("id") in EXCLUDED_SERIES:
            continue
        if not d.get("cards"):
            # TCGdex lists some sets (e.g. jumbo, wp) without any card data
            print(f"Skipping {d['id']}: TCGdex has no cards for it")
            continue
        counts = d.get("cardCount") or {}
        manifest.append({
            "id": d["id"],
            "name": d.get("name", d["id"]),
            "printedTotal": counts.get("official", 0) or 0,
            "total": counts.get("total", 0) or 0,
            "releaseDate": (d.get("releaseDate") or "").replace("-", "/"),
        })
        raw_sets[d["id"]] = d
    manifest.sort(key=lambda s: (s["releaseDate"], s["id"]))
    print(f"Found {len(manifest)} sets.")
    return manifest, raw_sets


# ---------- cards / prices ----------

def variant_details(raw):
    """Compact copy of TCGdex `variants_detailed`: every printing (stamps, foils, jumbos...)."""
    out = []
    for v in raw or []:
        if not isinstance(v, dict) or v.get("type") not in ("normal", "reverse", "holo"):
            continue
        item = {"type": v["type"]}
        if v.get("subtype"):
            item["subtype"] = v["subtype"]
        if v.get("size") and v["size"] != "standard":
            item["size"] = v["size"]
        stamps = v.get("stamp")
        if isinstance(stamps, str):
            stamps = [stamps]
        if stamps:
            item["stamp"] = [str(x) for x in stamps]
        if v.get("foil"):
            item["foil"] = v["foil"]
        if item not in out:
            out.append(item)
    return out

def image_urls(base):
    if not base:
        return {"small": "", "large": ""}
    return {"small": f"{base}/low.png", "large": f"{base}/high.png"}


def build_set(set_id, raw_set):
    """Fetches every card in a set; returns (cards, price_map)."""
    stubs = raw_set.get("cards") or []
    with ThreadPoolExecutor(WORKERS) as pool:
        details = list(pool.map(lambda c: get_json(f"{BASE_URL}/cards/{c['id']}"), stubs))

    cards, price_map, missing = [], {}, 0
    for stub, d in zip(stubs, details):
        d = d or {}
        if not d:
            missing += 1
        number = d.get("localId") or stub.get("localId", "")

        prices = {}
        tcg = (d.get("pricing") or {}).get("tcgplayer") or {}
        for raw_key, value in tcg.items():
            key = price_key(raw_key)
            if key and isinstance(value, dict) and value.get("marketPrice") is not None:
                prices[key] = value["marketPrice"]

        flags = d.get("variants") or {}
        variants = {VARIANT_KEYS[k] for k, v in flags.items() if v and k in VARIANT_KEYS}
        variants |= set(prices)  # trust priced variants even if flags are missing
        if not variants:
            variants = {"normal"}

        card = {
            "id": stub["id"],
            "name": d.get("name") or stub.get("name", ""),
            "number": number,
            "images": image_urls(d.get("image") or stub.get("image")),
            "availableVariants": [v for v in VARIANT_ORDER if v in variants],
        }
        details = variant_details(d.get("variants_detailed"))
        if details:
            card["variantDetails"] = details
        cards.append(card)
        if prices:
            price_map[number] = prices

    if missing:
        print(f"  {set_id}: {missing} card(s) had no detail response (kept with defaults)")
    return cards, price_map


def sync_set(set_id, raw_set, tracker):
    cards, price_map = build_set(set_id, raw_set)
    if not cards:
        print(f"  {set_id}: no cards, skipping write")
        return False
    write_json(f"{SETS_DIR}/{set_id}.json", cards)
    write_json(f"{PRICES_DIR}/{set_id}_prices.json", price_map)
    tracker[set_id] = {"at": datetime.now(timezone.utc).isoformat(), "schema": SCHEMA_VERSION}
    write_json(TRACKER_FILE, tracker, pretty=True)
    print(f"  {set_id}: {len(cards)} cards, {len(price_map)} priced")
    return True


# ---------- derived files ----------

def apply_legacy_images(manifest):
    """Fills cards that have no TCGdex image with the old pokemontcg.io image, where one exists."""
    legacy = load_json(LEGACY_IMAGES_FILE, {})
    if not legacy:
        return
    filled = 0
    for s in manifest:
        path = f"{SETS_DIR}/{s['id']}.json"
        cards = load_json(path, None)
        if not cards:
            continue
        changed = False
        for c in cards:
            urls = legacy.get(c["id"])
            if urls and not c["images"]["small"]:
                c["images"] = {"small": urls[0], "large": urls[1]}
                changed = True
                filled += 1
        if changed:
            write_json(path, cards)
    if filled:
        print(f"Filled {filled} missing image(s) from legacy pokemontcg.io URLs.")


TCGPLAYER_CDN = "https://tcgplayer-cdn.tcgplayer.com/product"


def _image_exists(url):
    for attempt in range(3):
        try:
            res = _session.head(url, timeout=15, allow_redirects=True)
            if res.status_code == 200:
                return True
            if res.status_code not in (429, 500, 502, 503, 504):
                return False
        except requests.exceptions.RequestException:
            pass
        time.sleep(1 + attempt)
    return False


def _tcgplayer_images(card_id):
    """TCGplayer product photo for a card, via the productId TCGdex lists in its prices."""
    detail = get_json(f"{BASE_URL}/cards/{card_id}") or {}
    tcg = (detail.get("pricing") or {}).get("tcgplayer") or {}
    product_ids = []
    for value in tcg.values():
        if isinstance(value, dict) and value.get("productId") and value["productId"] not in product_ids:
            product_ids.append(value["productId"])
    for pid in product_ids:
        # Most products have a 400px card-shaped photo; some old ones only have 200px.
        for small in (f"{TCGPLAYER_CDN}/{pid}_400w.jpg", f"{TCGPLAYER_CDN}/{pid}_200w.jpg"):
            if _image_exists(small):
                return {"small": small, "large": f"{TCGPLAYER_CDN}/{pid}_in_1000x1000.jpg"}
    return None


def fill_tcgplayer_images(set_ids):
    """Last resort for cards with no TCGdex or legacy image: TCGplayer's product photo.

    Runs after apply_legacy_images, so the old pokemontcg.io image is preferred.
    TCGplayer blocks some products (403); those cards stay without an image.
    """
    targets = []
    for set_id in set_ids:
        cards = load_json(f"{SETS_DIR}/{set_id}.json", None) or []
        targets += [(set_id, c["id"]) for c in cards if not c["images"]["small"]]
    if not targets:
        return

    with ThreadPoolExecutor(WORKERS) as pool:
        found = dict(zip(targets, pool.map(lambda t: _tcgplayer_images(t[1]), targets)))

    filled = 0
    for set_id in {s for s, _ in targets}:
        path = f"{SETS_DIR}/{set_id}.json"
        cards = load_json(path, [])
        changed = False
        for c in cards:
            images = found.get((set_id, c["id"]))
            if images and not c["images"]["small"]:
                c["images"] = images
                changed = True
                filled += 1
        if changed:
            write_json(path, cards)
    print(f"TCGplayer images: filled {filled} of {len(targets)} card(s) still missing one.")


def write_search_index(manifest):
    index = []
    for s in manifest:
        for c in load_json(f"{SETS_DIR}/{s['id']}.json", []):
            index.append({"i": c["id"], "n": c["name"], "u": c["number"], "s": s["id"], "m": c["images"]["small"]})
    write_json(INDEX_FILE, index)
    print(f"Search index: {len(index)} cards.")


def _norm_id(set_id):
    s = set_id.lower().replace("pt", ".")
    return re.sub(r"(?<=[a-z])0+(?=\d)", "", s)


def _norm_name(name):
    return re.sub(r"[^a-z0-9]", "", name.lower().replace("set", ""))


def build_id_migration(old_manifest, new_manifest):
    """Maps pokemontcg.io set ids to TCGdex ids. Only run while the old manifest exists."""
    by_norm_id = {_norm_id(s["id"]): s["id"] for s in new_manifest}
    by_name_total = {(_norm_name(s["name"]), s["total"]): s["id"] for s in new_manifest}
    by_date_total = {}
    for s in new_manifest:
        by_date_total.setdefault((s["releaseDate"], s["printedTotal"]), []).append(s["id"])

    mapping, unmatched = {}, []
    for old in old_manifest:
        oid = old["id"]
        new_id = (
            by_norm_id.get(_norm_id(oid))
            or by_name_total.get((_norm_name(old["name"]), old["total"]))
        )
        if not new_id:
            candidates = by_date_total.get((old.get("releaseDate", ""), old.get("printedTotal")), [])
            new_id = candidates[0] if len(candidates) == 1 else None
        if new_id:
            mapping[oid] = new_id
        else:
            unmatched.append(f"{oid} ({old['name']})")
    print(f"id_migration: {len(mapping)} mapped, {len(unmatched)} unmatched")
    if unmatched:
        print("  Unmatched: " + ", ".join(unmatched))
    return mapping


def remove_stale_files(manifest):
    keep = {s["id"] for s in manifest}
    removed = 0
    for folder, suffix in ((SETS_DIR, ".json"), (PRICES_DIR, "_prices.json")):
        for name in os.listdir(folder):
            if name.endswith(suffix) and name[: -len(suffix)] not in keep:
                os.remove(os.path.join(folder, name))
                removed += 1
    if removed:
        print(f"Removed {removed} file(s) for sets no longer in the manifest.")


def prepare():
    os.makedirs(SETS_DIR, exist_ok=True)
    os.makedirs(PRICES_DIR, exist_ok=True)
    manifest, raw_sets = fetch_set_details()

    # One-time: map old pokemontcg ids before the old manifest is overwritten
    if os.path.exists(LEGACY_TRACKER_FILE):
        if not os.path.exists(MIGRATION_FILE):
            old_manifest = load_json(MANIFEST_FILE, [])
            if old_manifest:
                write_json(MIGRATION_FILE, build_id_migration(old_manifest, manifest), pretty=True)
        # Old data shares some ids with TCGdex (e.g. base1) but has the old format,
        # so nothing from the legacy tracker may count as fresh.
        os.remove(LEGACY_TRACKER_FILE)

    write_json(MANIFEST_FILE, manifest, pretty=True)
    tracker = load_json(TRACKER_FILE, {})
    tracker = {k: v for k, v in tracker.items() if k in raw_sets}
    return manifest, raw_sets, tracker


def run(set_ids, raw_sets, tracker, manifest, max_age_hours):
    failures = []
    for set_id in set_ids:
        if max_age_hours and is_fresh(set_id, tracker, max_age_hours):
            continue
        print(f"Syncing {set_id}...")
        try:
            if not sync_set(set_id, raw_sets[set_id], tracker):
                failures.append(set_id)
        except Exception as e:  # one bad set must not kill the whole run
            print(f"  {set_id} failed: {type(e).__name__}: {e}")
            failures.append(set_id)
    remove_stale_files(manifest)
    apply_legacy_images(manifest)
    fill_tcgplayer_images(set_ids)
    write_search_index(manifest)
    print(f"Done. {len(failures)} set(s) failed: {failures}" if failures else "Done.")
    return failures


if __name__ == "__main__":
    force = "--force" in sys.argv
    manifest, raw_sets, tracker = prepare()
    failures = run([s["id"] for s in manifest], raw_sets, tracker, manifest,
                   None if force else FULL_SYNC_MAX_AGE_HOURS)
    # Fail the job only if most sets failed (a real outage), not for a few flaky ones
    sys.exit(1 if len(failures) > len(manifest) // 2 else 0)
