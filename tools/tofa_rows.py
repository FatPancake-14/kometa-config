"""Copy HV's Kometa rows (Plex collections) to a Tofa server as Tofa collections, and set up Home.

What it does (safe to run again: it updates what it made before, matched by name):
  1. For each visible Kometa row in the chosen HV libraries, makes a Tofa collection with the same titles in the
     same order (titles matched by TMDb ID). Shown in the library on Tofa.
  2. Pins up to 12 of them (Tofa's limit per profile) to Home for every current profile, in the HOME order below,
     and makes the same rows the default Home for members (people you invite who haven't changed their Home).
  3. Turns off Tofa's own built-in rows (recently added/released, top rated, trending, suggested) in the members'
     default Home and your own Home, keeping only Continue Watching and Continue the saga.
Every collection it creates is recorded in a state file, so --undo removes exactly those (and nothing else).

usage: python3 tofa_rows.py HV_ROWS_JSON [--env servers/.env] [--state tools/state/tofa-rows.json] [--dry-run] [--undo] [--home-only]
HV_ROWS_JSON: export of HV's visible rows (per library: rows in order, with items and TMDb IDs).
The Tofa address and token come from TOFA_URL and TOFA_TOKEN in the .env file (never printed).
"""
import http.client
import json
import os
import sys
import time
import urllib.parse

args = sys.argv[1:]
if not args or args[0].startswith("--"):
    sys.exit(__doc__)


def opt(name, default):
    return args[args.index(name) + 1] if name in args else default


HERE = os.path.dirname(os.path.abspath(__file__))
ENV = opt("--env", os.path.join(HERE, "..", "servers", ".env"))
STATE = opt("--state", os.path.join(HERE, "state", "tofa-rows.json"))
DRY = "--dry-run" in args
UNDO = "--undo" in args
HOME_ONLY = "--home-only" in args
KEEP_BUILTIN = {"continue_watching", "continue_saga"}  # Tofa's built-in rows that stay on; the Kometa rows replace the rest

# HV library -> name suffix used on Tofa when a row name would clash with an earlier library's row (order matters)
LIBRARIES = {
    "Movies": "",
    "TV Shows": " (TV)",
    "Kids Movies": " (Kids)",
    "Kids TV Shows": " (Kids TV)",
    "Movies International": " (Foreign)",
    "TV Shows International": " (Foreign TV)",
    "Anime Movies (Subs)": "",
    "Anime TV (Subs)": "",
}
RENAME = {"Rated 80+": "Critically Acclaimed"}  # Plex's hub list still shows the old name; viewers see the new one
# Home, in order (Tofa allows 12 pinned collections per profile). Mirrors the rows HV shows on shared users' Home.
HOME = ["Trending Movies", "Trending TV Shows", "Popular Movies", "Popular TV Shows", "Recently Released Movies",
        "Latest TV Shows", "Trending Kids Movies", "Trending Kids TV Shows", "Popular Kids Movies", "Popular Kids TV Shows",
        "Latest Kids TV Shows", "Trending Anime TV"]

env = {}
for line in open(ENV).read().splitlines():
    if "=" in line and not line.lstrip().startswith("#"):
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"\'')
URL = urllib.parse.urlparse(env["TOFA_URL"].rstrip("/"))
TOKEN = env["TOFA_TOKEN"]
_conn = None


def call(method, path, body=None, tries=3):
    """One request on a kept-alive connection. Returns (status, parsed JSON or None)."""
    global _conn
    for i in range(tries):
        try:
            if _conn is None:
                C = http.client.HTTPSConnection if URL.scheme == "https" else http.client.HTTPConnection
                _conn = C(URL.netloc, timeout=60)
            hdrs = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json", "X-Tofa-Client": "kometa-tofa-rows"}
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                hdrs["Content-Type"] = "application/json"
            _conn.request(method, URL.path + path, body=data, headers=hdrs)
            r = _conn.getresponse()
            raw = r.read()
            if r.status >= 500 and i < tries - 1:
                time.sleep(2 + i * 3)
                continue
            try:
                return r.status, json.loads(raw) if raw else None
            except ValueError:
                return r.status, raw[:200].decode("utf-8", "replace")
        except (OSError, http.client.HTTPException):
            _conn = None
            if i == tries - 1:
                raise
            time.sleep(2 + i * 3)


def must(method, path, body=None):
    s, d = call(method, path, body)
    if s >= 300:
        raise SystemExit(f"Tofa {method} {path.split('?')[0]} failed: HTTP {s} {str(d)[:200]}")
    return d


state = json.load(open(STATE)) if os.path.exists(STATE) else {"collections": {}}
state.setdefault("sent", {})  # name -> TMDb IDs last sent, so a title Tofa can't match doesn't cause a refresh every run

# ---- Undo: delete only the collections this tool created ------------------------------------------------
if UNDO:
    for name, cid in list(state["collections"].items()):
        s, _ = (200, None) if DRY else call("DELETE", f"/api/v1/collections/custom/{cid}")
        print(f"{'would delete' if DRY else 'deleted' if s < 300 else f'could not delete (HTTP {s})'}: {name}")
        if s < 300 and not DRY:
            del state["collections"][name]
    if not DRY:
        json.dump(state, open(STATE, "w"), indent=1)
    print("Home settings were left as they are; restore them from the backup if wanted.")
    sys.exit(0)

# ---- Wanted collections from HV -------------------------------------------------------------------------
hv = json.load(open(args[0]))
wanted = {}  # name -> {media_type, overview, tmdb ids in order}
by_name = {lib["library"]: lib for lib in hv}
for lib in (by_name[n] for n in LIBRARIES if n in by_name):  # main libraries first, so they keep the plain names
    suffix = LIBRARIES[lib["library"]]
    mtype = "movie" if lib["type"] == "movie" else "tv"
    for row in lib["rows"]:
        if row.get("builtin") or not row.get("items"):
            continue
        name = RENAME.get(row["title"], row["title"])
        if name in wanted:
            name += suffix
        if name in wanted:
            name += f" ({lib['library']})"
        ids, seen = [], set()
        for it in row["items"]:
            if it.get("tmdb") and it.get("type") in ("movie", "show") and it["tmdb"] not in seen:
                seen.add(it["tmdb"])
                ids.append(it["tmdb"])
        wanted[name] = {"media_type": mtype, "overview": row.get("summary"), "tmdb": ids, "library": lib["library"]}
missing_home = [h for h in HOME if h not in wanted]
if missing_home:
    print("note: these Home rows aren't on HV right now, so they're skipped:", ", ".join(missing_home))
print(f"{len(wanted)} rows to copy from HV ({sum(len(w['tmdb']) for w in wanted.values())} titles in all)")

# ---- Create or refresh each collection ------------------------------------------------------------------
existing = {c["name"]: c["id"] for c in must("GET", "/api/v1/collections/custom").get("collections", [])}
for name, cid in existing.items():  # adopt collections made by an earlier run that the state file doesn't know
    if name in wanted and name not in state["collections"]:
        state["collections"][name] = cid
total_added = total_missing = 0
for name, w in ({} if HOME_ONLY else wanted).items():
    cid = state["collections"].get(name)
    if cid and name not in existing:
        cid = None  # deleted on Tofa since the last run
    if DRY:
        print(f"  would {'refresh' if cid else 'create'}: {name} ({len(w['tmdb'])} titles)")
        continue
    if not cid:
        c = must("POST", "/api/v1/collections/custom", {"name": name, "overview": w["overview"], "sort_mode": "custom", "visibility": "household"})
        cid = c["id"]
        state["collections"][name] = cid
        json.dump(state, open(STATE, "w"), indent=1)
        current = []
    else:
        current = [(i["id"], i.get("tmdb_id")) for i in must("GET", f"/api/v1/collections/custom/{cid}").get("items", [])]
        must("PATCH", f"/api/v1/collections/custom/{cid}", {"overview": w["overview"], "sort_mode": "custom"})
    if [t for _, t in current] == w["tmdb"] or (state["sent"].get(name) == w["tmdb"] and current):
        print(f"  unchanged: {name}")
        state["sent"][name] = w["tmdb"]
        continue
    for media_id, _ in current:  # simplest way to get the exact order: empty it and add in order
        call("DELETE", f"/api/v1/collections/custom/{cid}/items/{media_id}")
    added = missing = 0
    for t in w["tmdb"]:
        s, _ = call("POST", f"/api/v1/collections/custom/{cid}/members", {"tmdb_id": t, "media_type": w["media_type"]})
        if s < 300:
            added += 1
        else:
            missing += 1
    total_added += added
    total_missing += missing
    state["sent"][name] = w["tmdb"]
    json.dump(state, open(STATE, "w"), indent=1)
    print(f"  {'created' if not current else 'refreshed'}: {name}: {added} titles" + (f", {missing} not on Tofa" if missing else ""))
if not DRY:
    json.dump(state, open(STATE, "w"), indent=1)
    print(f"titles added {total_added}, not found on Tofa {total_missing}")

# ---- Placement: everything shows in its library; HOME rows pinned for every current profile ------------------
home_ids = [state["collections"][h] for h in HOME if h in state["collections"]][:12]
profiles = []
if home_ids:
    pp = must("GET", f"/api/v1/collections/{home_ids[0]}/placement/profiles").get("profiles", [])
    profiles = [p["profile_id"] for p in pp]
    print(f"profiles that get the Home rows: {', '.join(p['name'] for p in pp)}")
# Unpin everything first, then pin the Home rows one by one in HOME order: people who haven't arranged their
# collection rows see pinned rows in the order they were pinned.
if not DRY:
    for name, cid in state["collections"].items():
        if name not in wanted:
            continue
        s, d = call("PUT", f"/api/v1/collections/{cid}/placement", {"pinned_profile_ids": [], "show_in_library": True, "fold_mode": "library"})
        if s >= 300:
            print(f"  placement failed for {name}: HTTP {s} {str(d)[:150]}")
    for cid in home_ids:
        s, d = call("PUT", f"/api/v1/collections/{cid}/placement", {"pinned_profile_ids": profiles, "show_in_library": True,
                                                                     "fold_mode": "library", "on_full": "skip"})
        if s >= 300:
            print(f"  pin failed: HTTP {s} {str(d)[:150]}")
        time.sleep(1)  # keep pin times distinct, so the order is unambiguous

# ---- Home order: Continue Watching first, then the HOME rows in order (yours and members' default) -------------
if not DRY and home_ids:
    for path in ("/api/v1/collections/home-rows", "/api/v1/collections/member-home-rows"):
        cur = must("GET", path).get("rows", [])
        rows, prev = [], "continue_watching"
        for cid in home_ids:
            rows.append({"id": f"collection:{cid}", "enabled": True, "after": prev})
            prev = f"collection:{cid}"
        keep = [{"id": r["id"], "enabled": r.get("enabled", False) if r["id"] == "finish_sets" else False, "after": r.get("after")}
                for r in cur if r["id"] not in {x["id"] for x in rows}]
        must("PUT", path, {"rows": rows + keep})
    # Tofa's built-in rows: keep Continue Watching / Continue the saga, switch the rest off (members' default and yours)
    def trim(hs):
        changed = False
        for r in hs.get("rows", []):
            keep = r.get("id") in KEEP_BUILTIN
            if bool(r.get("enabled")) != keep:
                r["enabled"] = keep
                changed = True
        return changed
    mh = must("GET", "/api/v1/users/member-home")
    hs = mh.get("home_screen") or {"rows": []}
    trim(hs)
    must("PUT", "/api/v1/users/member-home", {"home_screen": hs, "skip_home_step": True})
    mine = (must("GET", "/api/v1/users/me").get("preferences") or {}).get("home_screen")
    if mine and trim(mine):
        must("PUT", "/api/v1/users/me/preferences", {"preferences": {"home_screen": mine}})
    print("Home set: Continue Watching, then " + ", ".join(h for h in HOME if h in state["collections"]))
print("done" if not DRY else "dry run: nothing changed")
