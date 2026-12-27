#!/usr/bin/env bash
# Separate sites for the tests, so they never run on your working site. Each is a copy of
# erp16.localhost (same apps, settings and accounts).
#
#   bash apps/delivery_management/delivery_management/dev/make_test_site.sh            (from the bench folder)
#       -> dmtest.localhost:  bench --site dmtest.localhost run-tests --app delivery_management --skip-before-tests
#
#   COUNT=4 bash apps/delivery_management/delivery_management/dev/make_test_site.sh
#       -> dmtest1..4.localhost, for the parallel runner:
#          env/bin/python apps/delivery_management/delivery_management/dev/run_tests_parallel.py
#
# Asks for the MariaDB root password (once). Run it again to refresh the copies.
set -euo pipefail
SOURCE=${SOURCE:-erp16.localhost}
COUNT=${COUNT:-1}
cd "$(dirname "$0")/../../../.."   # the bench folder
read -rsp "MariaDB root password: " ROOT; echo
bench --site "$SOURCE" backup
DUMP=$(ls -t "sites/$SOURCE/private/backups/"*-database.sql.gz | head -1)
if [ "$COUNT" = 1 ]; then
  NAMES=(dmtest.localhost)
else
  NAMES=(); for i in $(seq 1 "$COUNT"); do NAMES+=("dmtest$i.localhost"); done
fi
for TEST in "${NAMES[@]}"; do
  echo "== $TEST"
  if [ -d "sites/$TEST" ]; then
    bench drop-site "$TEST" --db-root-password "$ROOT" --force --no-backup
  fi
  bench new-site "$TEST" --db-root-password "$ROOT" --admin-password admin --source-sql "$DUMP"
  bench --site "$TEST" set-config allow_tests true
  bench --site "$TEST" migrate
done
echo "Ready: ${NAMES[*]}"
