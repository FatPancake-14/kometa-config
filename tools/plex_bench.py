"""Compare Plex servers: responsiveness, posters, search, download speed and transcoding (1080p sources only,
never 4K). Every test alternates between the servers, so time of day and caching don't favour any one.
Servers in the same POOL share a library (same items, same IDs) and are tested on exactly the same films;
other servers get their own random sample of the same size. Uses curl (tokens go to curl on stdin, never
on the command line).

usage: python3 plex_bench.py CREDS [--mb 100] [--downloads 6] [--no-transcode] [--out results.json]
CREDS: one line per server:  NAME|URL|TOKEN[|FILM_LIBRARY|4K_FILM_LIBRARY|POOL]
       (defaults: Movies, Movies-4K, and a pool of its own)
"""
import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid

args = sys.argv[1:]
if not args or args[0].startswith("--"):
    sys.exit(__doc__)


def opt(name, default):
    return type(default)(args[args.index(name) + 1]) if name in args else default


MB = opt("--mb", 100)
N_DL = opt("--downloads", 6)
OUT = opt("--out", "")
TRANSCODE = "--no-transcode" not in args
SERVERS = []
for line in open(args[0]).read().splitlines():
    if not line.strip():
        continue
    f = line.strip().split("|") + [""] * 3
    SERVERS.append({"name": f[0], "url": f[1].rstrip("/"), "token": f[2], "lib": f[3] or "Movies",
                    "lib4k": f[4] or "Movies-4K", "pool": f[5] or f[0]})
RESULTS = {s["name"]: {} for s in SERVERS}
CLIENT = f"plex-bench-{uuid.uuid4().hex[:8]}"


def curl_cfg(srv, extra=()):
    hdrs = [f"X-Plex-Token: {srv['token']}", "Accept: application/json", f"X-Plex-Client-Identifier: {CLIENT}",
            "X-Plex-Product: Plex Web", "X-Plex-Platform: Chrome", "X-Plex-Device: Mac", *extra]
    return "\n".join(f'header = "{h}"' for h in hdrs) + "\n"


def timed(srv, paths, rng=None, timeout=120, extra=(), body=False):
    """Fetch paths (one connection, reused), return [(timing dict, body or None)]."""
    tmp = []
    a = ["curl", "-s", "-K", "-", "--max-time", str(timeout), "-w", "%{json}\n"]
    for p in paths:
        if rng:
            a += ["-r", rng]
        if body:
            f = tempfile.NamedTemporaryFile(delete=False)
            f.close()
            tmp.append(f.name)
            a += [srv["url"] + p, "-o", f.name]
        else:
            a += [srv["url"] + p, "-o", "/dev/null"]
    r = subprocess.run(a, input=curl_cfg(srv, extra), capture_output=True, text=True, timeout=timeout * len(paths) + 30)
    out = []
    for i, line in enumerate(x for x in r.stdout.splitlines() if x.startswith("{")):
        j = json.loads(line)
        b = None
        if body:
            b = open(tmp[i], "rb").read()
            os.unlink(tmp[i])
        out.append((j, b))
    return out


def get(srv, path, timeout=120):
    (j, b), = timed(srv, [path], body=True, timeout=timeout)
    if j.get("http_code") != 200:
        raise RuntimeError(f"{srv['name']} {path.split('?')[0]}: HTTP {j.get('http_code')}")
    return json.loads(b)["MediaContainer"]


def record(test, srv, values):
    RESULTS[srv["name"]].setdefault(test, []).extend(values)


def alternate(fn, reps=1):
    """Run fn(srv) for each server, alternating which goes first."""
    for r in range(reps):
        order = SERVERS if r % 2 == 0 else SERVERS[::-1]
        for s in order:
            fn(s)


def ms(j, key="time_total"):
    return round(j[key] * 1000, 1)


def ok(j):
    return j.get("http_code") in (200, 206)


print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} plex_bench from {os.uname().nodename}: " + ", ".join(s["name"] for s in SERVERS), flush=True)

# ---- Pick test items: per pool (servers in a pool share ratingKeys) ------------------------------------------
random.seed(int(time.time()))
for s in SERVERS:
    secs = {d["title"]: d["key"] for d in get(s, "/library/sections")["Directory"]}
    if s["lib"] not in secs or s["lib4k"] not in secs:
        sys.exit(f"{s['name']}: no library called {s['lib']!r} or {s['lib4k']!r} (has: {', '.join(secs)})")
    s["mov"], s["m4k"] = secs[s["lib"]], secs[s["lib4k"]]
    s["total"] = get(s, f"/library/sections/{s['mov']}/all?type=1&X-Plex-Container-Start=0&X-Plex-Container-Size=0")["totalSize"]

POOLS = {}
for s in SERVERS:
    if s["pool"] in POOLS:
        continue
    items = []
    for start in random.sample(range(0, s["total"] - 50), 6):
        items += get(s, f"/library/sections/{s['mov']}/all?type=1&X-Plex-Container-Start={start}&X-Plex-Container-Size=50").get("Metadata", [])
    items = [i for i in items if i.get("thumb")]
    random.shuffle(items)
    total4k = get(s, f"/library/sections/{s['m4k']}/all?type=1&X-Plex-Container-Start=0&X-Plex-Container-Size=0")["totalSize"]
    big = get(s, f"/library/sections/{s['m4k']}/all?type=1&X-Plex-Container-Start={random.randint(0, max(0, total4k - 40))}"
                 f"&X-Plex-Container-Size=40").get("Metadata", [])
    POOLS[s["pool"]] = {"ref": s, "meta": items[:24], "posters": items[24:48], "hd": items[48:90], "big": big}


def part_of(srv, rk):
    m = get(srv, f"/library/metadata/{rk}")["Metadata"][0]
    media = m.get("Media") or []
    if not media or not media[0].get("Part"):
        return None
    p = media[0]["Part"][0]
    return {"key": p["key"], "size": int(p.get("size") or 0), "title": m["title"], "duration": int(m.get("duration") or 0),
            "res": media[0].get("videoResolution"), "codec": media[0].get("videoCodec"), "bitrate": media[0].get("bitrate")}


for name, pool in POOLS.items():
    dl = []  # half 4K files, half HD (downloads only; nothing here is transcoded)
    for group in (pool["big"], pool["hd"]):
        got = 0
        for i in group:
            p = part_of(pool["ref"], i["ratingKey"])
            if p and p["size"] > (MB + 50) * 2**20:
                dl.append((i["ratingKey"], p))
                got += 1
            if got == N_DL // 2:
                break
    pool["dl"] = dl
    print(f"  {name}: {len(pool['meta'])} detail pages, {len(pool['posters'])} posters, {len(dl)} files for download tests", flush=True)

SEARCHES = ["star", "the office", "batman", "love", "christmas", "dune", "breaking bad", "harry potter",
            "amelie", "fast and furious", "doctor who", "xqzv"]

# ---- 1. Basic reply time (new connection each time, like the first request from an app) -----------------
print("1/7 reply time", flush=True)


def t_ping(s):
    for _ in range(3):
        (j, _b), = timed(s, ["/identity"])
        if ok(j):
            record("ping_new_connection_ms", s, [ms(j)])
            record("connect_ms", s, [round((j["time_appconnect"] or j["time_connect"]) * 1000, 1)])


alternate(t_ping, reps=8)


def t_ping_warm(s):
    r = timed(s, ["/identity"] * 10)
    record("ping_reused_connection_ms", s, [ms(j) for j, _ in r[1:] if ok(j)])


alternate(t_ping_warm, reps=2)

# ---- 2. Screens: Home, Recommended, browse (first page and deep), collections --------------------------------
print("2/7 screens", flush=True)
def screens(s):
    m, total = s["mov"], s["total"]
    return {
        "home_screen_ms": "/hubs?count=12",
        "recommended_tab_ms": f"/hubs/sections/{m}?count=12",
        "browse_first_page_ms": f"/library/sections/{m}/all?type=1&sort=titleSort&X-Plex-Container-Start=0&X-Plex-Container-Size=60",
        "browse_deep_page_ms": f"/library/sections/{m}/all?type=1&sort=titleSort&X-Plex-Container-Start={total // 2}&X-Plex-Container-Size=60",
        "browse_recently_added_ms": f"/library/sections/{m}/all?type=1&sort=addedAt:desc&X-Plex-Container-Start=0&X-Plex-Container-Size=60",
        "library_list_ms": "/library/sections",
    }


def t_screens(s):
    for test, path in screens(s).items():
        (j, _b), = timed(s, [path])
        if ok(j):
            record(test, s, [ms(j)])


alternate(t_screens, reps=6)

# ---- 3. Film detail pages (first open = cold, second = cached) ---------------------------------------------
print("3/7 detail pages", flush=True)


def t_meta(s):
    paths = [f"/library/metadata/{i['ratingKey']}?includeExtras=1&includeRelated=1&includeOnDeck=1&includeChapters=1" for i in POOLS[s["pool"]]["meta"]]
    record("detail_page_first_open_ms", s, [ms(j) for j, _ in timed(s, paths) if ok(j)])
    record("detail_page_reopen_ms", s, [ms(j) for j, _ in timed(s, paths) if ok(j)])


alternate(t_meta)

# ---- 4. Posters through Plex's image resizer, as apps load them --------------------------------------------
print("4/7 posters", flush=True)


def t_posters(s):
    paths = ["/photo/:/transcode?" + urllib.parse.urlencode({"width": 320, "height": 480, "minSize": 1, "upscale": 1, "url": i["thumb"]})
             for i in POOLS[s["pool"]]["posters"]]
    record("poster_first_load_ms", s, [ms(j) for j, _ in timed(s, paths) if ok(j)])
    record("poster_cached_ms", s, [ms(j) for j, _ in timed(s, paths) if ok(j)])


alternate(t_posters)

# ---- 5. Search (all libraries, as the search box does) -------------------------------------------------
print("5/7 search", flush=True)


def t_search(s):
    paths = ["/hubs/search?" + urllib.parse.urlencode({"query": q, "limit": 30, "includeCollections": 1}) for q in SEARCHES]
    record("search_first_ms", s, [ms(j) for j, _ in timed(s, paths) if ok(j)])
    record("search_repeat_ms", s, [ms(j) for j, _ in timed(s, paths) if ok(j)])


alternate(t_search)

# ---- 6. Downloads: MB-sized ranges at random points in large files (fresh spot for every server/sample) --------
print(f"6/7 downloads (up to {N_DL} files x {MB} MB each per server)", flush=True)
parts = {s["name"]: {} for s in SERVERS}
for s in SERVERS:
    for rk, _ in POOLS[s["pool"]]["dl"]:
        parts[s["name"]][rk] = part_of(s, rk)


def t_dl_file(rk, p):
    def run(s):
        mine = parts[s["name"]][rk]
        if not mine:
            return
        start = random.randint(0, mine["size"] - MB * 2**20 - 1)
        (j, _b), = timed(s, [mine["key"]], rng=f"{start}-{start + MB * 2**20 - 1}", timeout=600)
        if ok(j) and j.get("size_download", 0) > 0:
            mbps = round(j["size_download"] * 8 / j["time_total"] / 1e6, 1)
            record("download_mbit_s", s, [mbps])
            record("download_first_byte_ms", s, [ms(j, "time_starttransfer")])
            record("download_detail", s, [{"title": p["title"], "res": p["res"], "mbit_s": mbps,
                                           "first_byte_ms": ms(j, "time_starttransfer")}])
    return run


for n in range(N_DL):
    order = SERVERS if n % 2 == 0 else SERVERS[::-1]
    for s in order[n % len(order):] + order[:n % len(order)]:  # rotate which server goes first
        dl = POOLS[s["pool"]]["dl"]
        if n < len(dl):
            t_dl_file(*dl[n])(s)

# ---- 7. Transcode: a 1080p film down to 720p (what a phone or a slow connection asks for) ---------------------
# Never 4K: transcoding 4K isn't allowed on these servers, so only 1080p sources are used, checked on each server.
if TRANSCODE:
    print("7/7 transcode (1080p -> 720p)", flush=True)
    for pool in POOLS.values():
        pool["srcs"] = []
        for i in pool["hd"]:
            p = part_of(pool["ref"], i["ratingKey"])
            if p and str(p["res"]) == "1080" and p["duration"] > 20 * 60000:
                pool["srcs"].append((i["ratingKey"], p))
            if len(pool["srcs"]) == 2:
                break

    def t_transcode_one(src):
        return lambda s: t_transcode(s, src)

    def t_transcode(s, src):
        rk, p = src
        mine = part_of(s, rk)
        if not mine or str(mine["res"]) != "1080":  # belt and braces: never ask any server to transcode 4K
            record("transcode", s, [{"film": p["title"], "error": f"skipped: source is {mine and mine['res']}, not 1080p"}])
            return
        sess = uuid.uuid4().hex
        offset = 600
        q = urllib.parse.urlencode({
            "path": f"/library/metadata/{rk}", "mediaIndex": 0, "partIndex": 0, "protocol": "hls", "fastSeek": 1,
            "directPlay": 0, "directStream": 0, "directStreamAudio": 0, "videoResolution": "1280x720",
            "maxVideoBitrate": 4000, "videoQuality": 100, "subtitleSize": 100, "audioBoost": 100,
            "location": "wan", "session": sess, "offset": offset, "copyts": 1, "mediaBufferSize": 102400})
        extra = (f"X-Plex-Session-Identifier: {sess}",
                 "X-Plex-Client-Profile-Extra: add-transcode-target(type=videoProfile&context=streaming&protocol=hls&container=mpegts&videoCodec=h264&audioCodec=aac)")
        t0 = time.time()
        res = {"film": p["title"], "source": f"{p['res']} {p['codec']} {p['bitrate']} kbit/s"}
        try:
            (j, b), = timed(s, ["/video/:/transcode/universal/start.m3u8?" + q], body=True, extra=extra, timeout=60)
            if j.get("http_code") != 200:
                res["error"] = f"start: HTTP {j.get('http_code')}"
                raise StopIteration
            sub = [l for l in b.decode().splitlines() if l and not l.startswith("#")][0]
            base = "/video/:/transcode/universal/" + sub.rsplit("/", 1)[0] + "/"
            (j, b), = timed(s, ["/video/:/transcode/universal/" + sub], body=True, extra=extra, timeout=60)
            segs = [l for l in b.decode().splitlines() if l and not l.startswith("#")]
            durs = [float(l.split(":", 1)[1].split(",")[0]) for l in b.decode().splitlines() if l.startswith("#EXTINF")]
            n = min(10, len(segs))
            got = timed(s, [base + x for x in segs[:n]], body=False, extra=extra, timeout=90)
            first = got[0][0]
            res["first_video_s"] = round(time.time() - t0 - sum(g[0]["time_total"] for g in got[1:]), 2)
            video_s = sum(durs[:n])
            wall = sum(g[0]["time_total"] for g in got)
            res["segments_ok"] = sum(1 for g in got if ok(g[0]))
            res["video_seconds"] = round(video_s, 1)
            res["speed_x_realtime"] = round(video_s / wall, 2) if wall else None
            res["first_segment_ms"] = ms(first)
        except StopIteration:
            pass
        except Exception as e:  # noqa: BLE001
            res["error"] = str(e)[:120]
        finally:
            try:
                timed(s, [f"/video/:/transcode/universal/stop?session={sess}"], extra=extra, timeout=30)
            except Exception:  # noqa: BLE001
                pass
        record("transcode", s, [res])
        time.sleep(5)

    for n in range(2):
        order = SERVERS if n % 2 == 0 else SERVERS[::-1]
        for s in order:
            srcs = POOLS[s["pool"]]["srcs"]
            if n < len(srcs):
                t_transcode_one(srcs[n])(s)

# ---- Server facts ----------------------------------------------------------------------------------------
for s in SERVERS:
    try:
        root = get(s, "/")
        prefs = {x["id"]: x.get("value") for x in get(s, "/:/prefs").get("Setting", [])}
        RESULTS[s["name"]]["facts"] = {
            "version": root.get("version"), "platform": f"{root.get('platform')} {root.get('platformVersion')}",
            "hardware_transcoding": prefs.get("HardwareAcceleratedCodecs"), "hw_encoders": prefs.get("HardwareAcceleratedEncoders"),
            "transcoder_quality": prefs.get("TranscoderQuality"), "max_transcodes": prefs.get("TranscodeCountLimit"),
            "https": s["url"].startswith("https"),
        }
    except Exception as e:  # noqa: BLE001
        RESULTS[s["name"]]["facts"] = {"error": str(e)[:100]}

# ---- Summary -----------------------------------------------------------------------------------------
LOWER_BETTER = [k for k in next(iter(RESULTS.values())) if k.endswith("_ms")]


def stats(v):
    v = sorted(x for x in v if isinstance(x, (int, float)))
    if not v:
        return None
    return {"n": len(v), "median": round(statistics.median(v), 1), "p90": round(v[min(len(v) - 1, int(len(v) * 0.9))], 1),
            "min": v[0], "max": v[-1]}


names = [s["name"] for s in SERVERS]
W = 20
print(f"\n{'test':28}" + "".join(f"{n:>{W}}" for n in names) + "   (median / p90; lower is better)")
keys = sorted({k for r in RESULTS.values() for k in r if k.endswith("_ms")})
for k in keys:
    row = f"{k[:-3]:28}"
    for n in names:
        st = stats(RESULTS[n].get(k, []))
        row += f"{(str(round(st['median'])) + ' / ' + str(round(st['p90']))) if st else '-':>{W}}"
    print(row)
for n in names:
    st = stats(RESULTS[n].get("download_mbit_s", []))
    if st:
        print(f"download {n}: median {st['median']} Mbit/s (min {st['min']}, max {st['max']}, {st['n']} samples)")
for n in names:
    for t in RESULTS[n].get("transcode", []):
        print(f"transcode {n}: {t}")
    print(f"facts {n}: {RESULTS[n].get('facts')}")
# ---- Ranking: each category ranks the servers 1..N on its median; the overall order is the average rank ----------
CATS = [  # (label, how to get one number per server, higher is better?)
    ("Download speed", lambda r: stats(r.get("download_mbit_s", [])), True, "median"),
    ("Download consistency (slowest sample)", lambda r: stats(r.get("download_mbit_s", [])), True, "min"),
    ("Transcode speed", lambda r: stats([t["speed_x_realtime"] for t in r.get("transcode", []) if t.get("speed_x_realtime")]), True, "median"),
    ("Transcode start", lambda r: stats([t["first_video_s"] for t in r.get("transcode", []) if t.get("first_video_s")]), False, "median"),
    ("Home and Recommended", lambda r: stats(r.get("home_screen_ms", []) + r.get("recommended_tab_ms", [])), False, "median"),
    ("Browsing the library", lambda r: stats(r.get("browse_first_page_ms", []) + r.get("browse_deep_page_ms", []) + r.get("browse_recently_added_ms", [])), False, "median"),
    ("Film page", lambda r: stats(r.get("detail_page_first_open_ms", []) + r.get("detail_page_reopen_ms", [])), False, "median"),
    ("New posters", lambda r: stats(r.get("poster_first_load_ms", [])), False, "median"),
    ("Search", lambda r: stats(r.get("search_first_ms", []) + r.get("search_repeat_ms", [])), False, "median"),
    ("First contact", lambda r: stats(r.get("ping_new_connection_ms", [])), False, "median"),
    ("Download start", lambda r: stats(r.get("download_first_byte_ms", [])), False, "median"),
]
RANKS = {n: {} for n in names}
print("\nranking (1 = best)")
for label, fn, higher, field in CATS:
    vals = {n: (fn(RESULTS[n]) or {}).get(field) for n in names}
    have = sorted((n for n in names if vals[n] is not None), key=lambda n: vals[n], reverse=higher)
    for i, n in enumerate(have):
        RANKS[n][label] = i + 1
    print(f"  {label:40}" + "  ".join(f"{n} {vals[n]}" for n in have))
overall = sorted(names, key=lambda n: statistics.mean(RANKS[n].values()) if RANKS[n] else 99)
for i, n in enumerate(overall):
    print(f"  #{i + 1} {n}: average rank {statistics.mean(RANKS[n].values()):.2f} across {len(RANKS[n])} categories")
if OUT:
    json.dump({"when": time.strftime("%Y-%m-%d %H:%M:%S"), "from": os.uname().nodename, "mb": MB,
               "results": RESULTS, "ranks": RANKS, "overall": overall, "stats": {n: {k: stats(v) for k, v in RESULTS[n].items() if k.endswith(("_ms", "_s"))} for n in names}},
              open(OUT, "w"), indent=1)
    print("saved", OUT)
