"""Compare media servers (Plex, and Tofa): responsiveness, posters, search, download speed and transcoding
(1080p-or-lower sources only, never 4K). Every test alternates between the servers, so time of day and caching
don't favour any one. Servers in the same POOL are tested on exactly the same films: Plex servers that share a
library share IDs; a Tofa server in a Plex pool gets that pool's films looked up by TMDb ID. Other servers get
their own random sample of the same size. Uses curl (tokens go to curl on stdin, never on the command line).

usage: python3 plex_bench.py CREDS [--mb 100] [--downloads 6] [--no-transcode] [--out results.json]
CREDS: one line per server:  NAME|URL|TOKEN[|FILM_LIBRARY|4K_FILM_LIBRARY|POOL|KIND]
       defaults: Movies, Movies-4K, a pool of its own, KIND plex.  KIND tofa needs POOL = a Plex server's pool.
"""
import json
import os
import random
import re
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
MAX_TRANSCODE_HEIGHT = 1088  # 4K transcodes are not allowed: never ask any server to transcode a source taller than 1080p
SERVERS = []
for line in open(args[0]).read().splitlines():
    if not line.strip():
        continue
    f = line.strip().split("|") + [""] * 4
    SERVERS.append({"name": f[0], "url": f[1].rstrip("/"), "token": f[2], "lib": f[3] or "Movies",
                    "lib4k": f[4] or "Movies-4K", "pool": f[5] or f[0], "kind": f[6] or "plex"})
PLEX = [s for s in SERVERS if s["kind"] == "plex"]
TOFA = [s for s in SERVERS if s["kind"] == "tofa"]
RESULTS = {s["name"]: {} for s in SERVERS}
CLIENT = f"plex-bench-{uuid.uuid4().hex[:8]}"


def curl_cfg(srv, extra=()):
    if srv["kind"] == "tofa":
        hdrs = [f"Authorization: Bearer {srv['token']}", "Accept: application/json", "X-Tofa-Client: plex-bench", *extra]
    else:
        hdrs = [f"X-Plex-Token: {srv['token']}", "Accept: application/json", f"X-Plex-Client-Identifier: {CLIENT}",
                "X-Plex-Product: Plex Web", "X-Plex-Platform: Chrome", "X-Plex-Device: Mac", *extra]
    return "\n".join(f'header = "{h}"' for h in hdrs) + "\n"


def timed(srv, paths, rng=None, timeout=120, extra=(), body=False, method=None, parallel=False):
    """Fetch paths (one connection, reused; or all at once with parallel), return [(timing dict, body or None)]."""
    tmp = []
    a = ["curl", "-s", "-L", "-K", "-", "--max-time", str(timeout), "-w", "%{json}\n"]  # -L: Tofa posters redirect to its image cache
    if method:
        a += ["-X", method]
    if parallel:
        a += ["-Z", "--parallel-immediate"]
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
    res = [json.loads(x) for x in r.stdout.splitlines() if x.startswith("{")]  # with parallel, in finishing order
    out = []
    for i, j in enumerate(res):
        b = None
        if body:
            b = open(tmp[i], "rb").read()
        out.append((j, b))
    for t in tmp:
        if os.path.exists(t):
            os.unlink(t)
    return out


def get(srv, path, timeout=120):
    (j, b), = timed(srv, [path], body=True, timeout=timeout)
    if j.get("http_code") != 200:
        raise RuntimeError(f"{srv['name']} {path.split('?')[0]}: HTTP {j.get('http_code')}")
    d = json.loads(b)
    return d if srv["kind"] == "tofa" else d["MediaContainer"]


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
    return j.get("http_code") in (200, 204, 206)


def group_ms(s, paths):
    """Time a screen that loads several things at once (Tofa's apps do): wall time = slowest of the parallel requests."""
    r = timed(s, paths, parallel=True)
    return round(max(j["time_total"] for j, _ in r) * 1000, 1) if r and all(ok(j) for j, _ in r) else None


print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} plex_bench from {os.uname().nodename}: " + ", ".join(s["name"] for s in SERVERS), flush=True)

# ---- Pick test items: per pool (servers in a pool share films) -----------------------------------------------
random.seed(int(time.time()))
for s in PLEX:
    secs = {d["title"]: d["key"] for d in get(s, "/library/sections")["Directory"]}
    if s["lib"] not in secs or s["lib4k"] not in secs:
        sys.exit(f"{s['name']}: no library called {s['lib']!r} or {s['lib4k']!r} (has: {', '.join(secs)})")
    s["mov"], s["m4k"] = secs[s["lib"]], secs[s["lib4k"]]
    s["total"] = get(s, f"/library/sections/{s['mov']}/all?type=1&X-Plex-Container-Start=0&X-Plex-Container-Size=0")["totalSize"]
for s in TOFA:
    libs = {l["name"]: l["id"] for l in get(s, "/api/v1/libraries")}
    if s["lib"] not in libs:
        sys.exit(f"{s['name']}: no library called {s['lib']!r} (has: {', '.join(libs)})")
    s["mov"] = libs[s["lib"]]
    s["total"] = get(s, f"/api/v1/media?library_id={s['mov']}&per_page=1&page=1")["total"]
    if not any(p["pool"] == s["pool"] for p in PLEX):
        sys.exit(f"{s['name']}: a Tofa server needs POOL set to a Plex server's pool")

POOLS = {}
for s in PLEX:
    if s["pool"] in POOLS:
        continue
    items = []
    for start in random.sample(range(0, s["total"] - 50), 6):
        items += get(s, f"/library/sections/{s['mov']}/all?type=1&includeGuids=1&X-Plex-Container-Start={start}"
                        f"&X-Plex-Container-Size=50").get("Metadata", [])
    items = [i for i in items if i.get("thumb")]
    random.shuffle(items)
    total4k = get(s, f"/library/sections/{s['m4k']}/all?type=1&X-Plex-Container-Start=0&X-Plex-Container-Size=0")["totalSize"]
    big = get(s, f"/library/sections/{s['m4k']}/all?type=1&includeGuids=1&X-Plex-Container-Start="
                 f"{random.randint(0, max(0, total4k - 40))}&X-Plex-Container-Size=40").get("Metadata", [])
    POOLS[s["pool"]] = {"ref": s, "meta": items[:24], "posters": items[24:48], "hd": items[48:90], "big": big}


def tmdb_of(item):
    for g in item.get("Guid", []):
        if g["id"].startswith("tmdb://"):
            return int(g["id"][7:])
    return None


def part_of(srv, rk):
    m = get(srv, f"/library/metadata/{rk}?includeGuids=1")["Metadata"][0]
    media = m.get("Media") or []
    if not media or not media[0].get("Part"):
        return None
    p = media[0]["Part"][0]
    return {"key": p["key"], "size": int(p.get("size") or 0), "title": m["title"], "duration": int(m.get("duration") or 0),
            "res": media[0].get("videoResolution"), "height": int(media[0].get("height") or 0),
            "codec": media[0].get("videoCodec"), "bitrate": media[0].get("bitrate"), "tmdb": tmdb_of(m)}


for name, pool in POOLS.items():
    dl = []  # half 4K files, half HD (downloads only; nothing here is transcoded)
    for group in (pool["big"], pool["hd"]):
        got = 0
        for i in group:
            p = part_of(pool["ref"], i["ratingKey"])
            if p and p["size"] > (MB + 50) * 2**20 and (not TOFA or p["tmdb"]):
                dl.append((i["ratingKey"], p))
                got += 1
            if got == N_DL // 2:
                break
    pool["dl"] = dl
    pool["srcs"] = []  # 1080p sources for the transcode test
    for i in pool["hd"]:
        p = part_of(pool["ref"], i["ratingKey"])
        if p and str(p["res"]) == "1080" and p["height"] <= MAX_TRANSCODE_HEIGHT and p["duration"] > 20 * 60000:
            pool["srcs"].append((i["ratingKey"], p))
        if len(pool["srcs"]) == 4:
            break
    print(f"  {name}: {len(pool['meta'])} detail pages, {len(pool['posters'])} posters, {len(dl)} files for download tests", flush=True)

# Plex servers: their pool's items as they are
for s in PLEX:
    P = POOLS[s["pool"]]
    s["meta"] = [i["ratingKey"] for i in P["meta"]]
    s["posters"] = [i["thumb"] for i in P["posters"]]


# Tofa servers: the same films, found by TMDb ID
def tofa_film(s, tmdb):
    if not tmdb:
        return None
    try:
        d = get(s, f"/api/v1/media/by-tmdb/{tmdb}?media_type=movie")
    except RuntimeError:
        return None
    files = []
    for f in d.get("files", []):
        if not f.get("available"):
            continue
        w, _, h = str(f.get("resolution") or "0x0").partition("x")
        files.append({"id": f["media_file_id"], "height": int(h or 0), "bitrate": int(f.get("bitrate") or 0)})
    return {"id": d["media_id"], "files": files}


def tofa_file_size(s, fid):
    r = subprocess.run(["curl", "-s", "-K", "-", "-r", "0-0", "-D", "-", "-o", "/dev/null", s["url"] + f"/api/v1/stream/{fid}/direct"],
                       input=curl_cfg(s), capture_output=True, text=True, timeout=60)
    m = re.search(r"content-range: bytes 0-0/(\d+)", r.stdout, re.I)
    return int(m.group(1)) if m else 0


for s in TOFA:
    P = POOLS[s["pool"]]
    s["meta"], s["posters"], s["dl"], s["srcs"] = [], [], [], []
    for key, src in (("meta", P["meta"]), ("posters", P["posters"])):
        for i in src:
            f = tofa_film(s, tmdb_of(i))
            if f:
                s[key].append(f["id"])
    for rk, p in P["dl"]:
        f = tofa_film(s, p["tmdb"])
        if not f or not f["files"]:
            continue
        want = 2160 if str(p["res"]).lower() == "4k" else p["height"]
        best = min(f["files"], key=lambda x: (abs(x["height"] - want), abs(x["bitrate"] - int(p["bitrate"] or 0) * 1000)))
        size = tofa_file_size(s, best["id"])
        if size > (MB + 50) * 2**20:
            s["dl"].append((rk, {"key": f"/api/v1/stream/{best['id']}/direct", "size": size, "title": p["title"], "res": p["res"]}))
    for rk, p in P["srcs"]:
        f = tofa_film(s, p["tmdb"])
        ok_files = [x for x in (f or {}).get("files", []) if 0 < x["height"] <= MAX_TRANSCODE_HEIGHT]
        if ok_files:
            best = max(ok_files, key=lambda x: x["height"])
            s["srcs"].append((rk, dict(p, tofa_file=best["id"], tofa_height=best["height"])))
    print(f"  {s['name']} (Tofa, same films as {s['pool']}): found {len(s['meta'])}/{len(P['meta'])} detail pages, "
          f"{len(s['posters'])}/{len(P['posters'])} posters, {len(s['dl'])}/{len(P['dl'])} download files, "
          f"{len(s['srcs'])}/{len(P['srcs'])} transcode films", flush=True)

# Like-for-like: Plex servers in a pool with a Tofa server use only the films Tofa also has
for s in PLEX:
    P = POOLS[s["pool"]]
    s["dl"] = P["dl"]
    s["srcs"] = P["srcs"]
    tw = [t for t in TOFA if t["pool"] == s["pool"]]
    if tw:
        have_dl = {rk for rk, _ in tw[0]["dl"]}
        have_src = {rk for rk, _ in tw[0]["srcs"]}
        s["dl"] = [x for x in s["dl"] if x[0] in have_dl]
        s["srcs"] = [x for x in s["srcs"] if x[0] in have_src]
    s["srcs"] = s["srcs"][:2]
for s in TOFA:
    s["srcs"] = s["srcs"][:2]

SEARCHES = ["star", "the office", "batman", "love", "christmas", "dune", "breaking bad", "harry potter",
            "amelie", "fast and furious", "doctor who", "xqzv"]

# ---- 1. Basic reply time (new connection each time, like the first request from an app) -----------------
print("1/7 reply time", flush=True)


def ping_path(s):
    return "/api/v1/health" if s["kind"] == "tofa" else "/identity"


def t_ping(s):
    for _ in range(3):
        (j, _b), = timed(s, [ping_path(s)])
        if ok(j):
            record("ping_new_connection_ms", s, [ms(j)])
            record("connect_ms", s, [round((j["time_appconnect"] or j["time_connect"]) * 1000, 1)])


alternate(t_ping, reps=8)


def t_ping_warm(s):
    r = timed(s, [ping_path(s)] * 10)
    record("ping_reused_connection_ms", s, [ms(j) for j, _ in r[1:] if ok(j)])


alternate(t_ping_warm, reps=2)

# ---- 2. Screens: Home, Recommended, browse (first page and deep), library list --------------------------------
print("2/7 screens", flush=True)


def screens(s):
    m, total = s["mov"], s["total"]
    if s["kind"] == "tofa":  # what Tofa's Home and library pages load (Tofa has no per-library Recommended tab)
        return {
            "home_screen_ms": ["/api/v1/users/member-home", "/api/v1/users/me/continue", "/api/v1/browse/sections",
                               "/api/v1/users/me/suggested", "/api/v1/media?sort=added_at&order=desc&per_page=20&page=1"],
            "browse_first_page_ms": f"/api/v1/media?library_id={m}&sort=title&order=asc&per_page=60&page=1",
            "browse_deep_page_ms": f"/api/v1/media?library_id={m}&sort=title&order=asc&per_page=60&page={max(1, total // 120)}",
            "browse_recently_added_ms": f"/api/v1/media?library_id={m}&sort=added_at&order=desc&per_page=60&page=1",
            "library_list_ms": "/api/v1/libraries",
        }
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
        if isinstance(path, list):
            v = group_ms(s, path)
            if v is not None:
                record(test, s, [v])
            continue
        (j, _b), = timed(s, [path])
        if ok(j):
            record(test, s, [ms(j)])


alternate(t_screens, reps=6)

# ---- 3. Film detail pages (first open = cold, second = cached) ---------------------------------------------
print("3/7 detail pages", flush=True)


def t_meta(s):
    if s["kind"] == "tofa":  # the detail page loads the film and its "similar" row together
        for label in ("detail_page_first_open_ms", "detail_page_reopen_ms"):
            vals = [group_ms(s, [f"/api/v1/media/{i}?local_images=true&title_files_only=true", f"/api/v1/media/{i}/versions",
                                 f"/api/v1/media/{i}/similar"]) for i in s["meta"]]
            record(label, s, [v for v in vals if v is not None])
        return
    paths = [f"/library/metadata/{rk}?includeExtras=1&includeRelated=1&includeOnDeck=1&includeChapters=1" for rk in s["meta"]]
    record("detail_page_first_open_ms", s, [ms(j) for j, _ in timed(s, paths) if ok(j)])
    record("detail_page_reopen_ms", s, [ms(j) for j, _ in timed(s, paths) if ok(j)])


alternate(t_meta)

# ---- 4. Posters through the server's image resizer, as apps load them ------------------------------------------
print("4/7 posters", flush=True)


def t_posters(s):
    if s["kind"] == "tofa":
        paths = [f"/api/v1/artwork/{i}/poster?w=360" for i in s["posters"]]
    else:
        paths = ["/photo/:/transcode?" + urllib.parse.urlencode({"width": 320, "height": 480, "minSize": 1, "upscale": 1, "url": t})
                 for t in s["posters"]]
    record("poster_first_load_ms", s, [ms(j) for j, _ in timed(s, paths) if ok(j)])
    record("poster_cached_ms", s, [ms(j) for j, _ in timed(s, paths) if ok(j)])


alternate(t_posters)

# ---- 5. Search (all libraries, as the search box does) -------------------------------------------------
print("5/7 search", flush=True)


def t_search(s):
    if s["kind"] == "tofa":
        paths = ["/api/v1/search?" + urllib.parse.urlencode({"q": q, "limit": 30}) for q in SEARCHES]
    else:
        paths = ["/hubs/search?" + urllib.parse.urlencode({"query": q, "limit": 30, "includeCollections": 1}) for q in SEARCHES]
    record("search_first_ms", s, [ms(j) for j, _ in timed(s, paths) if ok(j)])
    record("search_repeat_ms", s, [ms(j) for j, _ in timed(s, paths) if ok(j)])


alternate(t_search)

# ---- 6. Downloads: MB-sized ranges at random points in large files (fresh spot for every server/sample) --------
print(f"6/7 downloads (up to {N_DL} files x {MB} MB each per server)", flush=True)
for s in PLEX:  # each Plex server's own copy of the file (same film; sizes can differ between servers)
    s["parts"] = {rk: part_of(s, rk) for rk, _ in s["dl"]}
for s in TOFA:
    s["parts"] = {rk: p for rk, p in s["dl"]}


def t_dl_file(rk, p):
    def run(s):
        mine = s["parts"].get(rk)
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
        if n < len(s["dl"]):
            t_dl_file(*s["dl"][n])(s)

# ---- 7. Transcode: a 1080p film down to 720p (what a phone or a slow connection asks for) ---------------------
# Never 4K: transcoding 4K isn't allowed on these servers, so only sources of 1080p or lower are used, checked per server.


def hls_segments(s, playlist_path, text, extra=()):
    """Return (segment paths, durations) from an HLS playlist; follows a master playlist to its first video variant."""
    base = playlist_path.split("?")[0].rsplit("/", 1)[0] + "/"
    lines = text.splitlines()
    uris = [l for l in lines if l and not l.startswith("#")]
    if any(l.startswith("#EXT-X-STREAM-INF") for l in lines):
        v = uris[0]
        vpath = v if v.startswith("/") else base + v
        (j, b), = timed(s, [vpath], body=True, extra=extra, timeout=60)
        return hls_segments(s, vpath, b.decode(), extra)
    durs = [float(l.split(":", 1)[1].split(",")[0]) for l in lines if l.startswith("#EXTINF")]
    return [u if u.startswith("/") else base + u for u in uris], durs


if TRANSCODE:
    print("7/7 transcode (1080p -> 720p)", flush=True)

    def t_transcode(s, src):
        rk, p = src
        res = {"film": p["title"], "source": f"{p['res']} {p['codec']} {p['bitrate']} kbit/s"}
        sess, extra, stop = uuid.uuid4().hex, (), None
        t0 = time.time()
        try:
            if s["kind"] == "tofa":
                if not (0 < p.get("tofa_height", 0) <= MAX_TRANSCODE_HEIGHT):
                    raise StopIteration
                fid = p["tofa_file"]
                q = urllib.parse.urlencode({"force_method": "transcode", "max_bitrate": 4000, "quality": "720p",
                                            "hls_video_codecs": "h264", "transcode_video_codecs": "h264", "hls_audio_codecs": "aac",
                                            "direct_play_video_codecs": "none", "direct_play_containers": "none",
                                            "resume_ticks": 600 * 10_000_000})
                info = get(s, f"/api/v1/stream/{fid}/info?{q}")
                if info.get("play_method") != "Transcode" or not info.get("stream_url"):
                    res["error"] = f"server chose {info.get('play_method')}"
                    raise StopIteration
                stop = f"/api/v1/stream/s/{info['session_id']}?st={info['session_token']}"
                master = info["stream_url"]
                (j, b), = timed(s, [master], body=True, timeout=60)
                segs, durs = hls_segments(s, master, b.decode())
            else:
                mine = part_of(s, rk)
                if not mine or str(mine["res"]) != "1080" or mine["height"] > MAX_TRANSCODE_HEIGHT:
                    res["error"] = f"skipped: source is {mine and mine['res']}, not 1080p"
                    raise StopIteration
                q = urllib.parse.urlencode({
                    "path": f"/library/metadata/{rk}", "mediaIndex": 0, "partIndex": 0, "protocol": "hls", "fastSeek": 1,
                    "directPlay": 0, "directStream": 0, "directStreamAudio": 0, "videoResolution": "1280x720",
                    "maxVideoBitrate": 4000, "videoQuality": 100, "subtitleSize": 100, "audioBoost": 100,
                    "location": "wan", "session": sess, "offset": 600, "copyts": 1, "mediaBufferSize": 102400})
                extra = (f"X-Plex-Session-Identifier: {sess}",
                         "X-Plex-Client-Profile-Extra: add-transcode-target(type=videoProfile&context=streaming&protocol=hls&container=mpegts&videoCodec=h264&audioCodec=aac)")
                stop = f"/video/:/transcode/universal/stop?session={sess}"
                (j, b), = timed(s, ["/video/:/transcode/universal/start.m3u8?" + q], body=True, extra=extra, timeout=60)
                if j.get("http_code") != 200:
                    res["error"] = f"start: HTTP {j.get('http_code')}"
                    raise StopIteration
                segs, durs = hls_segments(s, "/video/:/transcode/universal/start.m3u8", b.decode(), extra)
            n = min(10, len(segs))
            got = timed(s, segs[:n], body=False, extra=extra, timeout=90)
            res["first_video_s"] = round(time.time() - t0 - sum(g[0]["time_total"] for g in got[1:]), 2)
            video_s, wall = sum(durs[:n]), sum(g[0]["time_total"] for g in got)
            res["segments_ok"] = sum(1 for g in got if ok(g[0]))
            res["video_seconds"] = round(video_s, 1)
            res["speed_x_realtime"] = round(video_s / wall, 2) if wall and res["segments_ok"] == n else None
            res["first_segment_ms"] = ms(got[0][0])
        except StopIteration:
            pass
        except Exception as e:  # noqa: BLE001
            res["error"] = str(e)[:120]
        finally:
            if stop:
                try:
                    timed(s, [stop], extra=extra, timeout=30, method="DELETE" if s["kind"] == "tofa" else None)
                except Exception:  # noqa: BLE001
                    pass
        record("transcode", s, [res])
        time.sleep(5)

    for n in range(2):
        order = SERVERS if n % 2 == 0 else SERVERS[::-1]
        for s in order:
            if n < len(s["srcs"]):
                t_transcode(s, s["srcs"][n])

# ---- Server facts ----------------------------------------------------------------------------------------
for s in SERVERS:
    try:
        if s["kind"] == "tofa":
            info = get(s, "/api/v1/system/info")
            RESULTS[s["name"]]["facts"] = {"software": "Tofa", "version": info.get("version"), "connection": info.get("connection_type"),
                                           "https": s["url"].startswith("https")}
            continue
        root = get(s, "/")
        prefs = {x["id"]: x.get("value") for x in get(s, "/:/prefs").get("Setting", [])}
        RESULTS[s["name"]]["facts"] = {
            "software": "Plex", "version": root.get("version"), "platform": f"{root.get('platform')} {root.get('platformVersion')}",
            "hardware_transcoding": prefs.get("HardwareAcceleratedCodecs"), "hw_encoders": prefs.get("HardwareAcceleratedEncoders"),
            "transcoder_quality": prefs.get("TranscoderQuality"), "max_transcodes": prefs.get("TranscodeCountLimit"),
            "https": s["url"].startswith("https"),
        }
    except Exception as e:  # noqa: BLE001
        RESULTS[s["name"]]["facts"] = {"error": str(e)[:100]}

# ---- Summary -----------------------------------------------------------------------------------------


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
CATS = [  # (label, how to get one number per server, higher is better?, which statistic)
    ("Download speed", lambda r: stats(r.get("download_mbit_s", [])), True, "median"),
    ("Download consistency (slowest sample)", lambda r: stats(r.get("download_mbit_s", [])), True, "min"),
    ("Transcode speed", lambda r: stats([t["speed_x_realtime"] for t in r.get("transcode", []) if t.get("speed_x_realtime")]), True, "median"),
    ("Transcode start", lambda r: stats([t["first_video_s"] for t in r.get("transcode", []) if t.get("first_video_s")]), False, "median"),
    ("Home screen", lambda r: stats(r.get("home_screen_ms", [])), False, "median"),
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
    if RANKS[n]:
        print(f"  #{i + 1} {n}: average rank {statistics.mean(RANKS[n].values()):.2f} across {len(RANKS[n])} categories")
if OUT:
    json.dump({"when": time.strftime("%Y-%m-%d %H:%M:%S"), "from": os.uname().nodename, "mb": MB,
               "results": RESULTS, "ranks": RANKS, "overall": overall,
               "stats": {n: {k: stats(v) for k, v in RESULTS[n].items() if k.endswith(("_ms", "_s"))} for n in names}},
              open(OUT, "w"), indent=1)
    print("saved", OUT)
