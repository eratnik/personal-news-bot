#!/usr/bin/env bash
# Disposable container only: starts the actual bootstrap and never accesses HA or real data.
set -eu
image="${1:?pass the locally built image}"
data_dir="$(mktemp -d)"
container_id=""
cleanup() {
  if [ -n "$container_id" ]; then docker rm -f "$container_id" >/dev/null 2>&1 || true; fi
  rm -rf -- "$data_dir"
}
trap cleanup EXIT
cat > "$data_dir/options.json" <<'JSON'
{"public_url":"https://portal.example.test","ha_url":"https://ha.example.test",
 "trusted_proxy_cidr":"172.16.0.0/12","admin_username":"smoke-admin",
 "admin_password":"synthetic-only-password","smtp_port":587}
JSON
container_id="$(docker run -d -p 127.0.0.1:18098:8098 -v "$data_dir:/data" "$image")"
ready() {
  for _ in $(seq 1 60); do
    code="$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' \
      -H 'Host: portal.example.test' -H 'X-Forwarded-Proto: https' http://127.0.0.1:18098/buyer/login/ || true)"
    if [ "$code" = 200 ]; then return 0; fi
    if [ "$(docker inspect -f '{{.State.Running}}' "$container_id")" != true ]; then break; fi
    sleep 2
  done
  docker logs "$container_id"
  return 1
}
ready
admin_code="$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' \
  -H 'Host: portal.example.test' -H 'X-Forwarded-Proto: https' http://127.0.0.1:18098/admin/)"
[ "$admin_code" = 404 ]
plain_code="$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' \
  -H 'Host: portal.example.test' -H 'X-Forwarded-Proto: http' http://127.0.0.1:18098/buyer/login/)"
[ "$plain_code" = 403 ]
docker exec -e B2B_DB_PATH=/data/portal.sqlite3 "$container_id" python manage.py seed_demo >/dev/null
docker exec -e B2B_DB_PATH=/data/portal.sqlite3 "$container_id" python manage.py shell -c \
  'from inventory.models import PriceProfile; from inventory.sales import publish_profile; publish_profile(PriceProfile.objects.get(name="DEMO — покупатель А").pk)' >/dev/null
docker restart "$container_id" >/dev/null
ready
docker exec -e B2B_DB_PATH=/data/portal.sqlite3 "$container_id" python manage.py shell -c \
  'from inventory.models import Publication; assert Publication.objects.filter(status="published").count() == 1' >/dev/null
printf '%s\n' 'Container bootstrap, public route restrictions and published data after restart passed.'
