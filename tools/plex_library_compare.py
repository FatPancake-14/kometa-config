"""Compare what's ON several Plex servers: size, coverage of TMDb's best/popular/recent/family titles, TV episode
completeness, 4K share and freshness. Read-only. Titles are matched by TMDb ID across all film/TV libraries on a
server, so a film in both "Movies" and "Movies 4K" counts once.

usage: python3 plex_library_compare.py CREDS TMDB_CONFIG [--out results.json]
CREDS:       one line per server  NAME|URL|TOKEN[|...]   (extra fields ignored; same file as plex_bench.py)
TMDB_CONFIG: a Kometa config.yml to read the TMDb API key from (so it never appears on the command line)
"""
import datetime
import json
import statistics
import sys
import time
import urllib.parse
import urllib.request

import yaml

args = sys.argv[1:]
if len(args) < 2:
    sys.exit(__doc__)
OUT = args[args.index("--out") + 1] if "--out" in args else ""
SERVERS = []
for line in open(args[0]).read().splitlines():
    if line.strip():
        f = line.strip().split("|")
        SERVERS.append({"name": f[0], "url": f[1].rstrip("/"), "token": f[2]})
TMDB = yaml.safe_load(open(args[1]))["tmdb"]["apikey"]
TODAY = datetime.date.today()
NOW = time.time()


def plex(s, path, tries=3):
    for i in range(tries):
        try:
            r = urllib.request.Request(s["url"] + path, headers={"X-Plex-Token": s["token"], "Accept": "application/json"})
            return json.loads(urllib.request.urlopen(r, timeout=120).read())["MediaContainer"]
        except Exception:  # noqa: BLE001
            if i == tries - 1:
                raise
            time.sleep(5)


def tmdb(path, **q):
    q["api_key"] = TMDB
    for i in range(4):
        try:
            return json.loads(urllib.request.urlopen(f"https://api.themoviedb.org/3{path}?{urllib.parse.urlencode(q)}", timeout=30).read())
        except Exception:  # noqa: BLE001
            if i == 3:
                raise
            time.sleep(2 + i * 3)


def tmdb_list(path, pages, **q):
    ids, seen = [], set()
    for p in range(1, pages + 1):
        for r in tmdb(path, page=p, **q).get("results", []):
            if r["id"] not in seen:
                seen.add(r["id"])
                ids.append((r["id"], r.get("title") or r.get("name")))
    return ids


# ---- Read every film and show on each server ---------------------------------------------------------------
def tmdb_id(item):
    for g in item.get("Guid", []):
        if g["id"].startswith("tmdb://"):
            return int(g["id"][7:])
    return None


inv = {}
for s in SERVERS:
    t0 = time.time()
    films, shows, untagged = {}, {}, {"film": 0, "show": 0}
    libs = []
    for d in plex(s, "/library/sections")["Directory"]:
        if d["type"] not in ("movie", "show"):
            continue
        typ = 1 if d["type"] == "movie" else 2
        libs.append(d["title"])
        start = 0
        while True:
            mc = plex(s, f"/library/sections/{d['key']}/all?type={typ}&includeGuids=1"
                         f"&X-Plex-Container-Start={start}&X-Plex-Container-Size=500")
            items = mc.get("Metadata", [])
            for it in items:
                tid = tmdb_id(it)
                if typ == 1:
                    res = {str((m.get("videoResolution") or "")).lower() for m in it.get("Media", [])}
                    if tid is None:
                        untagged["film"] += 1
                        continue
                    f = films.setdefault(tid, {"res": set(), "added": 0})
                    f["res"] |= res
                    f["added"] = max(f["added"], it.get("addedAt", 0))
                else:
                    if tid is None:
                        untagged["show"] += 1
                        continue
                    sh = shows.setdefault(tid, {"eps": 0, "added": 0})
                    sh["eps"] = max(sh["eps"], int(it.get("leafCount") or 0))  # best copy if a show is in two libraries
                    sh["added"] = max(sh["added"], it.get("addedAt", 0))
            start += len(items)
            if not items or start >= mc.get("totalSize", 0):
                break
    inv[s["name"]] = {"films": films, "shows": shows, "untagged": untagged, "libs": libs}
    print(f"{s['name']}: {len(films)} films, {len(shows)} shows (+{untagged['film']} films / {untagged['show']} shows with no TMDb match) "
          f"from {len(libs)} libraries in {time.time() - t0:.0f}s", flush=True)

# ---- Reference lists from TMDb ------------------------------------------------------------------------------
year_ago = (TODAY - datetime.timedelta(days=365)).isoformat()
three_months_ago = (TODAY - datetime.timedelta(days=90)).isoformat()
REF = {
    "film": {
        "Top-rated films (TMDb top 500)": tmdb_list("/movie/top_rated", 25),
        "Popular films right now (top 200)": tmdb_list("/movie/popular", 10, region="GB"),
        "Films from the last 12 months (200 most popular)": tmdb_list(
            "/discover/movie", 10, **{"primary_release_date.gte": year_ago, "primary_release_date.lte": three_months_ago,
                                      "sort_by": "popularity.desc", "vote_count.gte": 50, "with_release_type": "4|5"}),
        "Family films (200 best known)": tmdb_list("/discover/movie", 10, with_genres="10751", sort_by="vote_count.desc"),
        "Animated films (200 best known)": tmdb_list("/discover/movie", 10, with_genres="16", sort_by="vote_count.desc"),
    },
    "show": {
        "Top-rated TV (TMDb top 200)": tmdb_list("/tv/top_rated", 10),
        "Popular TV right now (top 200)": tmdb_list("/tv/popular", 10),
        "TV from the last 12 months (100 most popular)": tmdb_list(
            "/discover/tv", 5, **{"first_air_date.gte": year_ago, "sort_by": "popularity.desc", "vote_count.gte": 20}),
        "Kids' TV (200 best known)": tmdb_list("/discover/tv", 10, with_genres="10762", sort_by="vote_count.desc"),
    },
}
print("reference lists: " + ", ".join(f"{k} {len(v)}" for g in REF.values() for k, v in g.items()), flush=True)

# ---- TV completeness: aired episodes on TMDb vs episodes on the server, for well-known shows -------------------
tv_pool = []
for k in ("Popular TV right now (top 200)", "Top-rated TV (TMDb top 200)"):
    for tid, name in REF["show"][k]:
        if tid not in [x[0] for x in tv_pool] and any(tid in inv[n]["shows"] for n in inv):
            tv_pool.append((tid, name))
tv_pool = tv_pool[:120]
aired = {}
for tid, name in tv_pool:
    d = tmdb(f"/tv/{tid}")
    n = 0
    for season in d.get("seasons", []):
        if season.get("season_number", 0) == 0:
            continue
        if season.get("air_date") and season["air_date"] <= TODAY.isoformat():
            n += season.get("episode_count", 0)
    last = d.get("last_episode_to_air") or {}
    if last.get("season_number") and d.get("next_episode_to_air"):  # a season airing now: count only what has aired
        cur = next((x for x in d.get("seasons", []) if x.get("season_number") == last["season_number"]), None)
        if cur:
            n -= cur.get("episode_count", 0) - last.get("episode_number", 0)
    if n > 0:
        aired[tid] = (name, n)

# ---- Score ------------------------------------------------------------------------------------------------
R = {}
for name, d in inv.items():
    r = R[name] = {}
    films, shows = d["films"], d["shows"]
    r["Unique films"] = len(films)
    r["Unique TV shows"] = len(shows)
    r["Films in 4K"] = sum(1 for f in films.values() if "4k" in f["res"])
    r["Films added in the last 30 days"] = sum(1 for f in films.values() if f["added"] > NOW - 30 * 86400)
    r["Shows added in the last 30 days"] = sum(1 for sh in shows.values() if sh["added"] > NOW - 30 * 86400)
    for grp, key in (("film", "films"), ("show", "shows")):
        for label, ids in REF[grp].items():
            have = sum(1 for tid, _ in ids if tid in d[key])
            r[label] = round(100 * have / len(ids), 1) if ids else None
    comp = [min(1.0, shows[tid]["eps"] / n) if tid in shows else 0.0 for tid, (_, n) in aired.items()]
    comp_have = [min(1.0, shows[tid]["eps"] / n) for tid, (_, n) in aired.items() if tid in shows]
    r["Episodes present, well-known shows (missing shows count as 0)"] = round(100 * statistics.mean(comp), 1) if comp else None
    r["Episodes present, of the well-known shows it has"] = round(100 * statistics.mean(comp_have), 1) if comp_have else None
    r["_missing_examples"] = {label: [t for tid, t in ids if tid not in d["films" if grp == "film" else "shows"]][:8]
                              for grp in REF for label, ids in REF[grp].items()}
    r["_incomplete_examples"] = sorted(((aired[tid][0], shows[tid]["eps"], aired[tid][1]) for tid in aired
                                        if tid in shows and shows[tid]["eps"] < aired[tid][1] * 0.9),
                                       key=lambda x: x[1] / x[2])[:8]

names = list(R)
metrics = [k for k in R[names[0]] if not k.startswith("_")]
pct = lambda k: k.startswith(("Top", "Popular", "Films from", "TV from", "Family", "Animated", "Kids", "Episodes"))
W = 12
print(f"\n{'':62}" + "".join(f"{n:>{W}}" for n in names))
for k in metrics:
    print(f"{k:62}" + "".join(f"{(str(R[n][k]) + ('%' if pct(k) else '')) if R[n][k] is not None else '-':>{W}}" for n in names))

print("\nranking (1 = best; equal values share a rank)")
RANKS = {n: {} for n in names}
for k in metrics:
    vals = {n: R[n][k] for n in names if R[n][k] is not None}
    for n, v in vals.items():
        RANKS[n][k] = 1 + sum(1 for x in vals.values() if x > v)
overall = sorted(names, key=lambda n: statistics.mean(RANKS[n].values()))
for i, n in enumerate(overall):
    print(f"  #{i + 1} {n}: average rank {statistics.mean(RANKS[n].values()):.2f}")
for n in names:
    print(f"\n{n} examples missing: " + json.dumps({k: v[:5] for k, v in R[n]['_missing_examples'].items()}, ensure_ascii=False))
    print(f"{n} incomplete shows (have / aired): {R[n]['_incomplete_examples']}")
if OUT:
    json.dump({"when": time.strftime("%Y-%m-%d %H:%M:%S"), "results": R, "ranks": RANKS, "overall": overall,
               "libraries": {n: inv[n]["libs"] for n in inv}, "shows_checked_for_completeness": len(aired)},
              open(OUT, "w"), indent=1, ensure_ascii=False)
    print("saved", OUT)
