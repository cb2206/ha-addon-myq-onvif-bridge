#!/usr/bin/env bash
# Start the built image the way the Supervisor does, on a virtual network, and
# check it from a second machine on that network. Needs root.
set -euo pipefail
image=$1
work=$(mktemp -d)
cleanup() {
  docker logs bridge-test || true
  docker rm -f bridge-test >/dev/null 2>&1 || true
  ip netns del bridge-client 2>/dev/null || true
  ip link del bridge-lan 2>/dev/null || true
  rm -rf "$work"
}
trap cleanup EXIT

ip link add bridge-lan type dummy
ip addr add 198.51.100.10/24 dev bridge-lan
ip link set bridge-lan up
ip netns add bridge-client
ip link add link bridge-lan name eth0 netns bridge-client type macvlan mode bridge
ip -n bridge-client addr add 198.51.100.50/24 dev eth0
ip -n bridge-client link set eth0 up

cat >"$work/options.json" <<'JSON'
{"username": "protect", "password": "test-only-login", "log_level": "info", "cameras": [
  {"name": "Left", "entity_id": "camera.left", "ip_address": "198.51.100.21"},
  {"name": "Right", "entity_id": "camera.right", "ip_address": "198.51.100.22"}]}
JSON
links_before=$(ip -o link | wc -l)
docker run -d --name bridge-test --network host --cap-add NET_ADMIN --cap-add SYS_ADMIN \
  -e SUPERVISOR_TOKEN=unused -e HA_URL=http://127.0.0.1:9 -v "$work:/data" "$image"

client() { ip netns exec bridge-client "$@"; }
for ip in 198.51.100.21 198.51.100.22; do
  for _ in $(seq 40); do
    code=$(client curl -s -o /dev/null -w '%{http_code}' --max-time 2 "http://$ip/snapshot.jpg" || true)
    [ "$code" = 401 ] && break
    sleep 1
  done
  [ "$code" = 401 ] || { echo "$ip did not answer: $code"; exit 1; }
  # The login is accepted; there is no Home Assistant here, so there is no picture.
  code=$(client curl -s -o /dev/null -w '%{http_code}' --digest -u protect:test-only-login "http://$ip/snapshot.jpg")
  [ "$code" = 503 ] || { echo "$ip refused the login: $code"; exit 1; }
  client timeout 3 bash -c "exec 3<>/dev/tcp/$ip/554; printf 'OPTIONS rtsp://$ip/left RTSP/1.0\r\nCSeq: 1\r\n\r\n' >&3; head -1 <&3" | grep 'RTSP/1.0 200'
done

[ "$(client ip neigh show | awk '/lladdr/ {print $5}' | sort -u | wc -l)" = 2 ] || { echo "MAC addresses are not separate"; exit 1; }
[ "$(ip -o link | wc -l)" = "$links_before" ] || { echo "interfaces leaked onto the host"; exit 1; }
pid=$(pgrep -f 'python3 -u -m bridge' | tail -1)
grep -E '^(Uid|Cap(Prm|Eff|Bnd)|NoNewPrivs)' "/proc/$pid/status"
grep -q '^CapEff:[[:space:]]*0*$' "/proc/$pid/status"
docker exec bridge-test sh -c 'ffmpeg -version | head -1; mediamtx --version'
docker stop -t 10 bridge-test
[ "$(docker inspect -f '{{.State.ExitCode}}' bridge-test)" = 0 ]
echo "All checks passed"
