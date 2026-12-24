#!/bin/bash
# Nightly run for a Plex server that mirrors HV's collections (A+ and UDI): no overlays.
#   1. copy HV's collection files, posters and tonight's UK chart files into this server's folder
#   2. MDBList scores and today's score-row picks (kometa-scores/sync_scores.py)
#   3. Kometa (collections only)
#   4. hide Plex's own rows and put the Kometa rows in order (kometa-tools/sort_hubs.py)
# usage: run_server.sh NAME   (NAME = the folder under ~/PMM, e.g. APLUS; logs in ~/kometa-tools/logs/NAME/)
set -u
NAME=${1:?usage: run_server.sh NAME}
HOME_DIR=/home/ubuntu
CFG_DIR=$HOME_DIR/PMM/$NAME/main
HV=$HOME_DIR/PMM/HV/main
LOGS=$HOME_DIR/kometa-tools/logs/$NAME
LOWER=$(echo "$NAME" | tr '[:upper:]' '[:lower:]')
mkdir -p "$LOGS"
exec >> "$LOGS/run.log" 2>&1
echo "== $(date '+%Y-%m-%d %H:%M:%S') start"

# Every movie/TV library (Sports(Folder View) left out, like Concerts/Fitness on HV).
LIBS=("Movies" "Movies-4K" "Movies-4KDV" "Movies-Anime" "Movies-Foreign" "Movies-NotRated" "Movies-Spanish"
      "TV" "TV-4K" "TV-Anime" "TV-Foreign" "TV-Spanish")

SHARED="movies_collections.yml movies_international_collections.yml movies_anime_collections.yml
        tv_collections.yml tv_international_collections.yml tv_anime_collections.yml
        score_rows_movies.yml score_rows_tv.yml streaming_collections.yml uk_charts_movies.yml uk_charts_tv.yml"
for f in $SHARED; do
  cp -p "$HV/$f" "$CFG_DIR/$f" || echo "WARNING: couldn't copy $f from HV; using the last copy"
done
mkdir -p "$CFG_DIR/posters" "$CFG_DIR/assets"
cp -p "$HV"/posters/*.jpg "$CFG_DIR/posters/" || echo "WARNING: couldn't copy posters from HV"

/usr/bin/python3 $HOME_DIR/kometa-scores/sync_scores.py "$CFG_DIR/config.yml" "${LIBS[@]}" --state "$LOWER" \
  >> "$LOGS/scores.log" 2>&1 || echo "scores: exit $? (see scores.log); carrying on"

docker run --rm -v "$CFG_DIR:/config:rw" --name "kometa-$LOWER" kometateam/kometa --run > /dev/null 2>&1
echo "kometa: exit $? (log $CFG_DIR/logs/meta.log)"

/usr/bin/python3 $HOME_DIR/kometa-tools/sort_hubs.py "$CFG_DIR/config.yml" --hide-plex-rows >> "$LOGS/sort_hubs.log" 2>&1
echo "sort_hubs: exit $?"
echo "== $(date '+%Y-%m-%d %H:%M:%S') done"
