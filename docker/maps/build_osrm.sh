#!/usr/bin/env bash
# Build the OSRM routing files from docker/maps/data/bahrain.osm.pbf (the old website's
# x_commnds/05_build_osrm.sh). Only needed when the map changes; copy_from_v2.sh copies ready files.
#   bash docker/maps/build_osrm.sh
set -euo pipefail
cd "$(dirname "$0")"
IMAGE=ghcr.io/project-osrm/osrm-backend:v5.27.1   # the same version as docker-compose.yml
SRC=data/bahrain.osm.pbf
OUT=data/osrm
[ -s "$SRC" ] || { echo "ERROR: $SRC not found (copy_from_v2.sh)" >&2; exit 1; }

rm -rf "$OUT" && mkdir -p "$OUT" && cp "$SRC" "$OUT/bahrain.osm.pbf"
RUN=(docker run --rm -t --user "$(id -u):$(id -g)" -v "$PWD/$OUT:/data" "$IMAGE")
"${RUN[@]}" osrm-extract -p /opt/car.lua /data/bahrain.osm.pbf   # road graph, car speeds, one-ways
"${RUN[@]}" osrm-partition /data/bahrain.osrm
"${RUN[@]}" osrm-customize /data/bahrain.osrm
rm -f "$OUT/bahrain.osm.pbf"
du -sh "$OUT"
