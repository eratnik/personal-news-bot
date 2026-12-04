#!/usr/bin/env bash
# Disposable container only: starts the actual bootstrap and never accesses HA or real data.
set -eu
image="${1:?pass the locally built image}"
data_dir="$(mktemp -d)"
container_id=""
network="b2b-smoke-${GITHUB_RUN_ID:-local}-$$"
cleanup() {
  if [ -n "$container_id" ]; then docker rm -f "$container_id" >/dev/null 2>&1 || true; fi
  docker network rm "$network" >/dev/null 2>&1 || true
  docker run --rm --network none -v "$data_dir:/data" --entrypoint sh "$image" -c 'rm -rf /data/backups' >/dev/null 2>&1 || true
  rm -rf -- "$data_dir"
}
trap cleanup EXIT
cat > "$data_dir/options.json" <<'JSON'
{"public_url":"https://portal.example.test","ha_url":"https://ha.example.test",
 "trusted_proxy_cidr":"172.16.0.0/12","admin_username":"smoke-admin",
 "admin_password":"synthetic-only-password","smtp_port":587}
JSON
docker network create --subnet 172.30.32.0/23 "$network" >/dev/null
container_id="$(docker run -d --network "$network" --ip 172.30.32.10 -p 127.0.0.1:18098:8098 -v "$data_dir:/data" "$image")"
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
missing_code="$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' -H 'Host: portal.example.test' http://127.0.0.1:18098/buyer/login/)"
[ "$missing_code" = 403 ]
root_headers="$(curl --noproxy '*' -s -D - -o /dev/null -H 'Host: portal.example.test' \
  -H 'X-Forwarded-Proto: https' http://127.0.0.1:18098/)"
printf '%s\n' "$root_headers" | grep -q '^HTTP/1.1 302 '
printf '%s\n' "$root_headers" | tr -d '\r' | grep -qi '^Location: /buyer/$'
docker run --rm --network "$network" --ip 172.30.32.2 --entrypoint python "$image" /app/tests/ingress_probe.py trusted
docker run --rm --network "$network" --ip 172.30.32.3 --entrypoint python "$image" /app/tests/ingress_probe.py untrusted
admin_code="$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' \
  -H 'Host: portal.example.test' -H 'X-Forwarded-Proto: https' http://127.0.0.1:18098/admin/)"
[ "$admin_code" = 404 ]
plain_code="$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' \
  -H 'Host: portal.example.test' -H 'X-Forwarded-Proto: http' http://127.0.0.1:18098/buyer/login/)"
[ "$plain_code" = 403 ]
docker exec -e B2B_DB_PATH=/data/portal.sqlite3 "$container_id" python manage.py seed_demo >/dev/null
docker exec -e B2B_DB_PATH=/data/portal.sqlite3 "$container_id" python manage.py shell -c \
  'from decimal import Decimal; from django.utils import timezone; from inventory.models import *; from inventory.sales import publish_profile, place_order; p=Product.objects.get(code="DEMO-00123"); s=Source.objects.get(name="DEMO — источник 1"); SourceMatch.objects.create(source=s,source_code="DEMO-00123",product=p); profile=PriceProfile.objects.get(name="DEMO — покупатель А"); pub=publish_profile(profile.pk); org=Organisation.objects.get(name="DEMO — покупатель А"); place_order(org,pub.pk,"synthetic-order","Тестовый адрес","Контакт","",{pub.lines.get().pk:Decimal("1")}); SourceJob.objects.create(source=s,scheduled_for=timezone.now(),status="running")' >/dev/null
docker exec -e B2B_DB_PATH=/data/portal.sqlite3 -e B2B_DATA_DIR=/data "$container_id" python manage.py backup_portal >/dev/null
backup_name="$(docker exec "$container_id" python -c 'from pathlib import Path; print(next(Path("/data/backups").glob("b2b-*.zip")).name)')"
if docker exec -e B2B_DB_PATH=/data/portal.sqlite3 -e B2B_DATA_DIR=/data -e B2B_OFFLINE_RESTORE=1 \
  "$container_id" python manage.py restore_portal "$backup_name" >/dev/null 2>&1; then
  echo 'Restore unexpectedly succeeded while the app was running.' >&2
  exit 1
fi
docker restart "$container_id" >/dev/null
ready
recovered=0
for _ in $(seq 1 30); do
  if docker exec -e B2B_DB_PATH=/data/portal.sqlite3 "$container_id" python manage.py shell -c \
    'from inventory.models import SourceJob; assert SourceJob.objects.get().attempts >= 1' >/dev/null 2>&1; then recovered=1; break; fi
  sleep 2
done
[ "$recovered" = 1 ]
docker stop "$container_id" >/dev/null
docker run --rm --network none -v "$data_dir:/data" -e B2B_DB_PATH=/data/portal.sqlite3 --entrypoint python "$image" manage.py shell -c \
  'from inventory.models import *; CustomerOrder.objects.update(address="changed"); SourceMatch.objects.all().delete(); Publication.objects.update(status="draft"); PriceProfile.objects.update(markup=0.99)' >/dev/null
docker run --rm --network none -v "$data_dir:/data" -e B2B_DB_PATH=/data/portal.sqlite3 -e B2B_DATA_DIR=/data -e B2B_OFFLINE_RESTORE=1 \
  --entrypoint python "$image" manage.py restore_portal "$backup_name" >/dev/null
docker start "$container_id" >/dev/null
ready
docker exec -e B2B_DB_PATH=/data/portal.sqlite3 "$container_id" python manage.py shell -c \
  'from decimal import Decimal; from inventory.models import *; assert Publication.objects.filter(status="published").count() == 1; assert CustomerOrder.objects.get().address == "Тестовый адрес"; assert SourceMatch.objects.count() == 1; assert PriceProfile.objects.get(name="DEMO — покупатель А").markup == Decimal("0.15")' >/dev/null
docker exec "$container_id" python -c 'import json; p="/data/options.json"; d=json.load(open(p)); d.update(trusted_proxy_https_only=True, trusted_proxy_cidr="172.30.32.2/32", staff_web_enabled=True); json.dump(d,open(p,"w"))'
docker restart "$container_id" >/dev/null
docker run --rm --network "$network" --ip 172.30.32.2 --entrypoint python "$image" -c \
  'import http.client,time; target="172.30.32.10"; ok=False
for i in range(60):
 try:
  c=http.client.HTTPConnection(target,8098,timeout=2); c.request("GET","/login/",headers={"Host":"portal.example.test"}); r=c.getresponse(); r.read(); c.close()
  if r.status == 200: ok=True; break
 except OSError: pass
 time.sleep(2)
assert ok, "trusted proxy without protocol header was not accepted"
c=http.client.HTTPConnection(target,8098,timeout=2); c.request("GET","/",headers={"Host":"portal.example.test"}); r=c.getresponse(); assert r.status == 200 and "Вход" in r.read().decode(); c.close()
c=http.client.HTTPConnection(target,8098,timeout=2); c.request("GET","/static/admin/css/base.css",headers={"Host":"portal.example.test"}); r=c.getresponse(); assert r.status == 200; r.read(); c.close()
c=http.client.HTTPConnection(target,8098,timeout=2); c.request("GET","/buyer/login/",headers={"Host":"portal.example.test"}); r=c.getresponse(); assert r.status == 200; r.read(); c.close()
c=http.client.HTTPConnection(target,8098,timeout=2); c.request("GET","/buyer/login/",headers={"Host":"192.168.1.90:8098"}); r=c.getresponse(); assert r.status == 200; r.read(); c.close()
c=http.client.HTTPConnection(target,8098,timeout=2); c.request("GET","/buyer/login/",headers={"Host":"portal.example.test","X-Forwarded-Proto":"http"}); assert c.getresponse().status == 403'
docker run --rm --network "$network" --ip 172.30.32.2 --entrypoint python "$image" /app/tests/proxy_csrf_probe.py
docker run --rm --network "$network" --ip 172.30.32.3 --entrypoint python "$image" -c \
  'import http.client; c=http.client.HTTPConnection("172.30.32.10",8098,timeout=5); c.request("GET","/",headers={"Host":"portal.example.test"}); assert c.getresponse().status == 403'
printf '%s\n' 'Container startup, ingress, queue recovery, offline backup restore and published data passed.'
