#!/usr/bin/env bash
# Copy the map files of the old website (showsatallite_v2/map-data) into this app.
#   bash docker/maps/copy_from_v2.sh [path to showsatallite_v2]
#
# docker/maps/data      bahrain.osm.pbf (Nominatim) and osrm/ (OSRM)        -> the Docker services
# public/map            tiles, style, sprites, 2 fonts, MapLibre libraries  -> the browser maps
# Both folders are git-ignored (large files). Run `bench build --app delivery_management` after.
set -euo pipefail
APP="$(cd "$(dirname "$0")/../.." && pwd)"
V2="${1:-$HOME/Programming/showsatallite_v2}"
SRC="$V2/map-data"
[ -s "$SRC/bahrain.pmtiles" ] || { echo "ERROR: $SRC/bahrain.pmtiles not found" >&2; exit 1; }

mkdir -p "$APP/docker/maps/data" "$APP/delivery_management/public/map/fonts"
cp "$SRC/bahrain.osm.pbf" "$APP/docker/maps/data/"
if [ -s "$SRC/osrm/bahrain.osrm.fileIndex" ]; then
  rm -rf "$APP/docker/maps/data/osrm" && cp -r "$SRC/osrm" "$APP/docker/maps/data/osrm"
else
  echo "No OSRM files in $SRC/osrm: run docker/maps/build_osrm.sh"
fi

MAP="$APP/delivery_management/public/map"
cp "$SRC/bahrain.pmtiles" "$SRC/style.json" "$MAP/"
rm -rf "$MAP/lib" "$MAP/sprites" && cp -r "$SRC/lib" "$SRC/sprites" "$MAP/"
for font in "Noto Sans Regular" "Noto Sans Bold"; do   # the only fonts the maps use
  rm -rf "$MAP/fonts/$font" && cp -r "$SRC/fonts/$font" "$MAP/fonts/"
done
du -sh "$APP/docker/maps/data" "$MAP"
echo "Done. Next: docker compose -f docker/maps/docker-compose.yml up -d"
