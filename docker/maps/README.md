# Map services (car routes)

The car routes need two services on the ERP server, the same as the old website:

| Service   | What for                                  | Address (this machine only) |
|-----------|-------------------------------------------|-----------------------------|
| OSRM      | drive times between stops, road lines     | `127.0.0.1:5000`            |
| Nominatim | address search on the pin map             | `127.0.0.1:8088`            |

Browsers never call them: the ERP server does. When OSRM does not answer, no time is suggested
or booked (a clear message is shown); nothing is booked on guessed times.

## Set up

```bash
cd apps/delivery_management
bash docker/maps/copy_from_v2.sh            # map files from showsatallite_v2/map-data
docker compose -f docker/maps/docker-compose.yml up -d
bench build --app delivery_management       # the browser map files (public/map)
```

The first Nominatim start imports Bahrain (a few minutes). `docker/maps/data` and
`delivery_management/public/map` are not in git (large files).

Another address for OSRM / Nominatim: `bench --site <site> set-config dm_osrm_url http://host:5000`
(and `dm_nominatim_url`).

When the map changes: put the new `bahrain.osm.pbf` in `docker/maps/data`, run
`bash docker/maps/build_osrm.sh`, then restart the services.
