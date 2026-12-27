#!/usr/bin/env bash
# Starts everything in compose.yaml in a folder of its own, sets it up as the README says, and
# checks that the parts find each other. CI runs it; it needs Docker, and never logs in to
# Soulseek. TRAWLERR_VERSION and RECKONERR_VERSION say which images.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
cd "$work"
cp "$here/compose.yaml" .
cp "$here/env.example" .env

fill() { sed -i "s|^$1=.*|$1=$2|" .env; }
fill MUSIC_DIR "$work/music"
fill LOOSE_DIR "$work/loose"
fill SOULSEEK_USERNAME nobody
fill SOULSEEK_PASSWORD nothing
fill NAVIDROME_USER me
fill MUSICBRAINZ_CONTACT https://github.com/DaCull/trawlerr
fill PUID "$(id -u)"
fill PGID "$(id -g)"
# the README's own commands
for k in SLSKD_WEB_PASSWORD SLSKD_API_KEY TRAWLERR_API_KEY TRAWLERR_FETCH_API_KEY; do
  sed -i "s|^$k=\$|$k=$(openssl rand -hex 24)|" .env
done
mkdir -p data/navidrome data/slskd data/trawlerr data/reckonerr data/downloads data/share
mkdir -p music loose

printf 'services:\n  slskd:\n    environment:\n      SLSKD_NO_CONNECT: "true"\n' > compose.override.yaml

done_with_it() {
  status=$?
  if [ "$status" != 0 ]; then docker compose ps -a; docker compose logs --tail 60; fi
  docker compose down -v >/dev/null 2>&1 || true
  exit "$status"
}
trap done_with_it EXIT

up() {  # up URL: wait until something answers there
  for _ in $(seq 60); do
    if curl -fsS -o /dev/null "$1" 2>/dev/null; then return; fi
    sleep 2
  done
  echo "nothing answers at $1"; return 1
}
said() { python3 -c "import json, sys; print(json.load(sys.stdin)[sys.argv[1]])" "$1"; }

echo "== Navidrome and slskd"
docker compose up -d navidrome slskd
up http://127.0.0.1:4533/ping
up http://127.0.0.1:5030/health
password=$(openssl rand -hex 12)
json=(-fsS -H "Content-Type: application/json")
token=$(curl "${json[@]}" http://127.0.0.1:4533/auth/createAdmin -d "{\"username\": \"me\", \"password\": \"$password\"}" | said token)
json+=(-H "X-ND-Authorization: Bearer $token")
curl "${json[@]}" http://127.0.0.1:4533/api/library -d '{"name": "Loose tracks", "path": "/loose"}' >/dev/null
key="nds_$(openssl rand -hex 11)"
curl "${json[@]}" http://127.0.0.1:4533/api/player -d "{\"name\": \"trawlerr\", \"apiKey\": \"$key\"}" >/dev/null
fill NAVIDROME_API_KEY "$key"

echo "== everything"
docker compose up -d
up http://127.0.0.1:7979/api/v1/health
up http://127.0.0.1:7980/api/v1/health
docker compose exec -T trawlerr trawlerr check-config | tee trawlerr.txt
grep -q "slskd: the key works" trawlerr.txt
docker compose exec -T reckonerr reckonerr check-config | tee reckonerr.txt
if grep -q "warning" reckonerr.txt; then echo "reckonerr has the wrong key"; exit 1; fi

echo "== signing in to reckonerr with the Navidrome account"
curl -fsS -o /dev/null -H "X-Reckonerr-Request: 1" -H "Content-Type: application/json" \
  http://127.0.0.1:7980/api/v1/login -d "{\"username\": \"me\", \"password\": \"$password\"}"
curl -fsS -o /dev/null http://127.0.0.1:7979/

echo "== the folders can be written to"
docker compose exec -T trawlerr python -c "
for d in ('/loose', '/downloads', '/config'):
    open(d + '/try', 'w').close(); __import__('os').remove(d + '/try')"
echo "== the bug reports"
docker compose exec -T trawlerr trawlerr report | tee report.txt
docker compose exec -T reckonerr reckonerr report | tee -a report.txt
if grep "couldn't be read" report.txt || grep -F -e "$key" -e "$(sed -n 's/^SLSKD_API_KEY=//p' .env)" report.txt; then
  echo "a part of a report is missing, or a key is in it"; exit 1
fi
docker compose ps
echo "all of it works"
