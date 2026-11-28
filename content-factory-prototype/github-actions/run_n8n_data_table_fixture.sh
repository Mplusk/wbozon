#!/usr/bin/env bash
# UNRUN PROTOTYPE: for an ephemeral GitHub-hosted Linux runner only.
# No production credentials, data, services, volumes or external provider calls.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]] || { echo 'Requires an ephemeral GitHub-hosted runner'; exit 2; }
: "${GITHUB_WORKSPACE:?}" "${N8N_IMAGE:?provide reviewed n8n image digest}" "${POSTGRES_IMAGE:?provide reviewed PostgreSQL image digest}"
[[ $N8N_IMAGE =~ ^docker\.io/n8nio/n8n@sha256:[0-9a-f]{64}$ ]]
[[ $POSTGRES_IMAGE =~ ^postgres@sha256:[0-9a-f]{64}$ ]]
workspace=$(realpath -e -- "$GITHUB_WORKSPACE")
[[ $workspace == "$GITHUB_WORKSPACE" && -d $workspace && ! -L $workspace ]]
cd -- "$workspace"
for dir in content-factory-prototype content-factory-prototype/github-actions; do
 [[ -d $dir && ! -L $dir && $(realpath -e -- "$dir") == "$workspace/$dir" ]]
done
for file in content-factory-prototype/github-actions/isolated_n8n_schedule_fixture.cjs content-factory-prototype/github-actions/model_provider_mock.cjs content-factory-prototype/github-actions/n8n_cron_check.cjs; do
 [[ -f $file && ! -L $file && $(realpath -e -- "$file") == "$workspace/$file" ]]
 [[ $(git ls-files -s -- "$file" | awk '{print $1}') == 100644 ]]
done
fixture="$workspace/content-factory-prototype/github-actions/isolated_n8n_schedule_fixture.cjs"
mock="$workspace/content-factory-prototype/github-actions/model_provider_mock.cjs"
croncheck="$workspace/content-factory-prototype/github-actions/n8n_cron_check.cjs"
suffix=$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n'); [[ $suffix =~ ^[0-9a-f]{12}$ ]]
pg="cf-synthetic-$suffix-pg"; n8n="cf-synthetic-$suffix-n8n"; label="cf-synthetic-$suffix"
cleanup(){
 for container in "$n8n" "$pg"; do
  if [[ $(docker inspect -f '{{ index .Config.Labels "cf.fixture" }}' "$container" 2>/dev/null || true) == "$label" ]]; then docker rm -f "$container" >/dev/null; fi
 done
}
trap cleanup EXIT
for container in "$pg" "$n8n"; do [[ $(docker ps -aq --filter "name=^/${container}$" | wc -l) -eq 0 ]]; done
# Images are fetched before container isolation; the GitHub runner has network.
docker pull "$POSTGRES_IMAGE" >/dev/null
docker pull "$N8N_IMAGE" >/dev/null
docker run -d --name "$pg" --label "cf.fixture=$label" --network none \
 --tmpfs /var/lib/postgresql/data:rw,nosuid,nodev \
 -e POSTGRES_USER=fixture -e POSTGRES_PASSWORD=synthetic-only -e POSTGRES_DB=fixture \
 "$POSTGRES_IMAGE" >/dev/null
for _ in $(seq 1 90); do docker exec "$pg" pg_isready -U fixture -d fixture >/dev/null 2>&1 && break; sleep 1; done
docker exec "$pg" pg_isready -U fixture -d fixture >/dev/null
[[ $(docker inspect -f '{{.HostConfig.NetworkMode}}' "$pg") == none ]]
docker run -d --name "$n8n" --label "cf.fixture=$label" --network "container:$pg" \
 --mount "type=bind,src=$fixture,dst=/tmp/isolated_fixture.cjs,readonly" \
 --mount "type=bind,src=$mock,dst=/tmp/model_provider_mock.cjs,readonly" \
 --mount "type=bind,src=$croncheck,dst=/tmp/n8n_cron_check.cjs,readonly" \
 --tmpfs /home/node/.n8n:rw,nosuid,nodev,uid=1000,gid=1000 \
 -e DB_TYPE=postgresdb -e DB_POSTGRESDB_HOST=127.0.0.1 -e DB_POSTGRESDB_PORT=5432 \
 -e DB_POSTGRESDB_DATABASE=fixture -e DB_POSTGRESDB_USER=fixture -e DB_POSTGRESDB_PASSWORD=synthetic-only \
 -e N8N_ENCRYPTION_KEY=synthetic-only-not-a-production-secret \
 -e N8N_RUNNERS_ENABLED=false -e N8N_DIAGNOSTICS_ENABLED=false -e N8N_VERSION_NOTIFICATIONS_ENABLED=false \
 -e N8N_TEMPLATES_ENABLED=false -e N8N_PERSONALIZATION_ENABLED=false \
 "$N8N_IMAGE" >/dev/null
mode=$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$n8n")
pgid=$(docker inspect -f '{{.Id}}' "$pg")
[[ $mode == "container:$pgid" ]] || { echo 'FAIL: n8n is not in the fixture network namespace'; exit 1; }
[[ $(docker exec "$n8n" n8n --version) == 2.49.6 ]] || { echo 'FAIL unexpected n8n image version'; exit 1; }
docker exec "$n8n" node -e 'const fs=require("fs"),assert=require("assert");assert.notEqual(process.getuid(),0);fs.accessSync("/tmp/isolated_fixture.cjs",fs.constants.R_OK);fs.accessSync("/home/node/.n8n",fs.constants.W_OK);console.log("PASS n8n node user and fixture path")'
docker exec "$n8n" node /tmp/n8n_cron_check.cjs
# Mock provider runs in the same isolated namespace; no actual provider is used.
docker exec -d "$n8n" node /tmp/model_provider_mock.cjs
docker exec "$n8n" node -e 'const m=require("/tmp/model_provider_mock.cjs"); let n=0; async function run(){try {const r=await fetch("http://127.0.0.1:18765/gemini/v1beta/models",{headers:{"x-goog-api-key":m.GEMINI_KEY}});if(!r.ok)throw Error();const v=await r.json();if(v.nextPageToken!=="fixture-page-2")throw Error();console.log("PASS loopback-only synthetic model endpoint");}catch(_){if(++n>=50)process.exit(1);setTimeout(run,100);}}run();'
# This synthetic fixture tests Data Tables, an accelerated actual schedule and
# six error/timeout executions with a fake credential. It is not the catalogue.
fixture_status=0
docker exec "$n8n" node /tmp/isolated_fixture.cjs || fixture_status=$?
# Even on fixture failure, wait for any delayed synthetic HTTP request to end
# before inspecting logs and persisted execution records.
docker exec "$n8n" node -e 'let i=0; async function check(){try {const r=await fetch("http://127.0.0.1:18765/canary/stats");const s=await r.json();if(r.ok && s.pending===0)return;}catch(_){} if(++i>=150)process.exit(1);setTimeout(check,100);}check();' || { echo 'FAIL synthetic mock did not settle'; exit 1; }
sleep 1
canary=$(printf '%s-%s-%s-%s-%s' n8n fixture gemini canary d0e51a)
[[ $canary =~ ^[A-Za-z0-9_-]+$ ]]
leaked=0
set +e
docker logs "$n8n" 2>&1 | grep -F -- "$canary" >/dev/null
log_status=("${PIPESTATUS[@]}")
set -e
[[ ${log_status[0]} == 0 && ( ${log_status[1]} == 0 || ${log_status[1]} == 1 ) ]] || { echo 'FAIL could not inspect synthetic container log'; exit 1; }
if [[ ${log_status[1]} == 0 ]]; then
 echo 'LEAK: synthetic canary in n8n container log'; leaked=1
else
 echo 'PASS no synthetic canary in n8n container log'
fi
if ! db_hits=$(docker exec "$pg" psql -U fixture -d fixture -Atc "SELECT (SELECT count(*) FROM execution_data WHERE position('$canary' IN data::text)>0) + (SELECT count(*) FROM execution_entity e WHERE position('$canary' IN row_to_json(e)::text)>0)" 2>/dev/null); then
 echo 'FAIL could not inspect synthetic execution database'; exit 1
fi
[[ $db_hits =~ ^[0-9]+$ ]]
if [[ $db_hits != 0 ]]; then echo 'LEAK: synthetic canary in persisted execution records'; leaked=1; else echo 'PASS no synthetic canary in persisted execution records'; fi
if (( fixture_status != 0 || leaked != 0 )); then echo 'FAIL synthetic canary fixture'; exit 1; fi
# The actual n8n backup is a whole-database custom pg_dump. Verify the test
# Data Table survives an analogous dump and restore into a new empty database.
docker exec "$pg" sh -c 'pg_dump -U fixture -d fixture -Fc --no-owner --no-privileges > /tmp/fixture.dump'
docker exec "$pg" createdb -U fixture fixture_restore
docker exec "$pg" pg_restore -U fixture --no-owner --no-privileges -d fixture_restore /tmp/fixture.dump
tables=$(docker exec "$pg" psql -U fixture -d fixture_restore -Atc "SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_name LIKE 'data_table_user_%'")
[[ -n $tables ]]
found=0
while IFS= read -r table; do
 [[ $table =~ ^data_table_user_[A-Za-z0-9_-]+$ ]] || { echo 'Unexpected restored table name'; exit 1; }
 if docker exec "$pg" psql -U fixture -d fixture_restore -Atc "SELECT count(*) FROM \"$table\" WHERE setting_key='pilot' AND monthly_budget_usd=10" 2>/dev/null | grep -qx 1; then found=$((found+1)); fi
done <<< "$tables"
[[ $found -eq 1 ]] || { echo 'FAIL restored fixture row unavailable or ambiguous'; exit 1; }
echo 'PASS synthetic Data Table restored from PostgreSQL custom dump'
