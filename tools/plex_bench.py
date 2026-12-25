"""Compare Plex servers that share a library (same items, same IDs): responsiveness, posters, search,
download speed and transcoding (1080p sources only, never 4K). Every test alternates between the servers, so time of day and caching
don't favour either one. Uses curl (tokens go to curl on stdin, never on the command line).

usage: python3 plex_bench.py CREDS [--mb 100] [--downloads 6] [--no-transcode] [--out results.json]
CREDS: a file with one line per server:  NAME|URL|TOKEN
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
for line in open(args[0]).read().split():
    n, u, t = line.split("|")
    SERVERS.append({"name": n, "url": u.rstrip("/"), "token": t})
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

# ---- Pick test items (same ratingKeys on every server) -----------------------------------------------------
ref = SERVERS[0]
secs = {d["title"]: d["key"] for d in get(ref, "/library/sections")["Directory"]}
MOV = secs.get("Movies") or list(secs.values())[0]
M4K = secs.get("Movies-4K", MOV)
random.seed(int(time.time()))
total = get(ref, f"/library/sections/{MOV}/all?type=1&X-Plex-Container-Start=0&X-Plex-Container-Size=0")["totalSize"]
items = []
for start in random.sample(range(0, total - 50), 6):
    items += get(ref, f"/library/sections/{MOV}/all?type=1&X-Plex-Container-Start={start}&X-Plex-Container-Size=50").get("Metadata", [])
items = [i for i in items if i.get("thumb")]
random.shuffle(items)
META = items[:24]
POSTERS = items[24:48]
total4k = get(ref, f"/library/sections/{M4K}/all?type=1&X-Plex-Container-Start=0&X-Plex-Container-Size=0")["totalSize"]
big = get(ref, f"/library/sections/{M4K}/all?type=1&X-Plex-Container-Start={random.randint(0, max(0, total4k - 40))}&X-Plex-Container-Size=40").get("Metadata", [])
hd = items[48:90]


def part_of(srv, rk):
    m = get(srv, f"/library/metadata/{rk}")["Metadata"][0]
    media = m.get("Media") or []
    if not media or not media[0].get("Part"):
        return None
    p = media[0]["Part"][0]
    return {"key": p["key"], "size": int(p.get("size") or 0), "title": m["title"], "duration": int(m.get("duration") or 0),
            "res": media[0].get("videoResolution"), "codec": media[0].get("videoCodec"), "bitrate": media[0].get("bitrate")}


DL = []  # (ratingKey, label)
for rk in [i["ratingKey"] for i in big[:N_DL // 2 + 4]] + [i["ratingKey"] for i in hd[:N_DL // 2 + 4]]:
    p = part_of(ref, rk)
    if p and p["size"] > (MB + 50) * 2**20:
        DL.append((rk, p))
DL = DL[:N_DL]
print(f"  test items: {len(META)} detail pages, {len(POSTERS)} posters, {len(DL)} files for download tests", flush=True)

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
SCREENS = {
    "home_screen_ms": "/hubs?count=12",
    "recommended_tab_ms": f"/hubs/sections/{MOV}?count=12",
    "browse_first_page_ms": f"/library/sections/{MOV}/all?type=1&sort=titleSort&X-Plex-Container-Start=0&X-Plex-Container-Size=60",
    "browse_deep_page_ms": f"/library/sections/{MOV}/all?type=1&sort=titleSort&X-Plex-Container-Start={total // 2}&X-Plex-Container-Size=60",
    "browse_recently_added_ms": f"/library/sections/{MOV}/all?type=1&sort=addedAt:desc&X-Plex-Container-Start=0&X-Plex-Container-Size=60",
    "library_list_ms": "/library/sections",
}


def t_screens(s):
    for test, path in SCREENS.items():
        (j, _b), = timed(s, [path])
        if ok(j):
            record(test, s, [ms(j)])


alternate(t_screens, reps=6)

# ---- 3. Film detail pages (first open = cold, second = cached) ---------------------------------------------
print("3/7 detail pages", flush=True)


def t_meta(s):
    paths = [f"/library/metadata/{i['ratingKey']}?includeExtras=1&includeRelated=1&includeOnDeck=1&includeChapters=1" for i in META]
    record("detail_page_first_open_ms", s, [ms(j) for j, _ in timed(s, paths) if ok(j)])
    record("detail_page_reopen_ms", s, [ms(j) for j, _ in timed(s, paths) if ok(j)])


alternate(t_meta)

# ---- 4. Posters through Plex's image resizer, as apps load them --------------------------------------------
print("4/7 posters", flush=True)


def t_posters(s):
    paths = ["/photo/:/transcode?" + urllib.parse.urlencode({"width": 320, "height": 480, "minSize": 1, "upscale": 1, "url": i["thumb"]})
             for i in POSTERS]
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
print(f"6/7 downloads ({len(DL)} files x {MB} MB each per server)", flush=True)
parts = {s["name"]: {} for s in SERVERS}
for s in SERVERS:
    for rk, _ in DL:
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


for n, (rk, p) in enumerate(DL):
    for s in (SERVERS if n % 2 == 0 else SERVERS[::-1]):  # alternate which server reads each file first
        t_dl_file(rk, p)(s)

# ---- 7. Transcode: a 1080p film down to 720p (what a phone or a slow connection asks for) ---------------------
# Never 4K: transcoding 4K isn't allowed on these servers, so only 1080p sources are used, checked on each server.
if TRANSCODE:
    print("7/7 transcode (1080p -> 720p)", flush=True)
    srcs = []
    for i in hd:
        p = part_of(ref, i["ratingKey"])
        if p and str(p["res"]) == "1080" and p["duration"] > 20 * 60000:
            srcs.append((i["ratingKey"], p))
        if len(srcs) == 2:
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

    for n, src in enumerate(srcs):
        for s in (SERVERS if n % 2 == 0 else SERVERS[::-1]):
            t_transcode_one(src)(s)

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
print(f"\n{'test':32}" + "".join(f"{n:>26}" for n in names) + "   (median / p90; lower is better)")
keys = sorted({k for r in RESULTS.values() for k in r if k.endswith("_ms")})
for k in keys:
    row = f"{k:32}"
    for n in names:
        st = stats(RESULTS[n].get(k, []))
        row += f"{(str(st['median']) + ' / ' + str(st['p90'])) if st else '-':>26}"
    print(row)
for n in names:
    st = stats(RESULTS[n].get("download_mbit_s", []))
    if st:
        print(f"download {n}: median {st['median']} Mbit/s (min {st['min']}, max {st['max']}, {st['n']} samples)")
for n in names:
    for t in RESULTS[n].get("transcode", []):
        print(f"transcode {n}: {t}")
    print(f"facts {n}: {RESULTS[n].get('facts')}")
if OUT:
    json.dump({"when": time.strftime("%Y-%m-%d %H:%M:%S"), "from": os.uname().nodename, "mb": MB,
               "results": RESULTS, "stats": {n: {k: stats(v) for k, v in RESULTS[n].items() if k.endswith(("_ms", "_s"))} for n in names}},
              open(OUT, "w"), indent=1)
    print("saved", OUT)
