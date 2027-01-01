# AI API User and Deployment Manual

This manual covers the deployment in which the main SkyLab Compose stack integrates LiteLLM.
Regular users obtain `ccai_*` keys from SkyLab; operators manage Docker from the project root,
and model connections are centralised in `vllm-service/models.json`. Unless stated otherwise,
every deployment command below is run from the repository root.

## 1. Request flow and file locations

```mermaid
flowchart LR
    U[User: ccai key] --> N[SkyLab nginx: 8082]
    N --> B[Backend: key validation and rate limiting]
    B -->|restricted service key| L[LiteLLM: Compose internal network litellm:4000]
    L -->|local upstream key| V[Local vLLM: 8103 / 8104]
    L -->|per-host upstream key| R[Remote vLLM: IP or domain]
    B -->|PgBouncer| C[(SkyLab DB)]
    L -->|direct to db:5432| D[(Dedicated LiteLLM DB)]
```

LiteLLM shares the Compose `skylab` internal network with the backend and worker; the backend calls it at
`http://litellm:4000`. LiteLLM connects directly to its own dedicated database on the same PostgreSQL
instance (`db:5432`), bypassing PgBouncer. On the host, only `127.0.0.1:4000` is exposed, for health
checks, key issuance and admin tooling. LiteLLM is not behind nginx: users always go through SkyLab
`/api/v1/ai-proxy`, where the backend validates the `ccai_*` key and applies rate limiting before
forwarding. LiteLLM's admin UI, `/key/*` and health APIs are not exposed publicly; when you need the
admin UI, connect to `127.0.0.1:4000` from the deployment host itself or through an SSH tunnel.

| File | Purpose | Day-to-day maintenance |
| --- | --- | --- |
| `docker-compose.yml` | SkyLab production Docker entry point; includes the original LiteLLM Compose | `docker compose` from the repo root |
| `vllm-service/litellm/docker-compose.yml` | LiteLLM service definition; also kept as the standalone entry point | Edit once, shared by both launch modes |
| `.env` | URLs and the restricted service key used by SkyLab backend/worker to reach LiteLLM | Keep existing values; never store LiteLLM admin/upstream keys here |
| `vllm-service/litellm/.env` | LiteLLM master key, salt, DB and every upstream key | Injected only into the LiteLLM container |
| `vllm-service/models.json` | List of local and remote model connections | Add/remove models, adjust aliases or IPs |
| `vllm-service/litellm/config.template.yaml` | Shared timeout, retry and health-check policy | Edit only when the policy changes |
| `vllm-service/litellm/config.yaml` | LiteLLM routing generated from the list and the template | Keep in place; never edit directly |
| `scripts/prepare-ai-stack.sh` | `--init-env` fills in keys; pre-flight checks and production config generation; `--start` creates the DB, issues/syncs the service key and starts everything | Run before deploying or changing routes |

`config.yaml`, `models.json` and the real `.env` files are all ignored by Git. Examples and templates may be committed.
The root `.dockerignore` excludes the inference directories and every layer's `.env` so that model weights
and secrets never end up in the SkyLab build. The LiteLLM `.env` is deliberately not merged into the main
`.env`: backend, worker and prestart read the main `.env`, and keeping them separate ensures that
high-privilege keys only reach the gateway.

## 2. Filling in addresses and keys

The AI section of the main `.env`:

```dotenv
AI_API_BASE_URL=http://litellm:4000
AI_API_API_KEY=<restricted service key starting with sk-; generated automatically by --init-env>
LITELLM_RUNTIME_BASE_URL=http://litellm:4000
LITELLM_RUNTIME_API_KEY=<the same restricted service key; filled in automatically by --init-env>
# If this field already exists it must match AI_API_API_KEY; it can be omitted otherwise.
LITELLM_SERVICE_API_KEY=<the same restricted service key>
AI_API_PUBLIC_BASE_URL=https://campus.example.edu
BACKEND_HOST_PORT=8000
REDIS_HOST_PORT=6379
```

`AI_API_PUBLIC_BASE_URL` is the SkyLab root URL that users can reach (`.env.example` sets
`http://localhost:8082`). The full API base URL is that address plus `/api/v1/ai-proxy`.
If the backend runs directly on the host, change both gateway URLs to `http://127.0.0.1:4000`;
in main-Compose mode always use the service name `litellm` (the pre-flight check rejects `127.0.0.1`
and the old `host.docker.internal`).

`AI_API_API_KEY` is chosen by the deployment and registered in LiteLLM: `--start` uses the master key to
create a Virtual Key in LiteLLM with this value (alias `campus-ai-api-service`); if it already exists, the
model allowlist is synced to the aliases currently in `models.json`. When reusing an existing LiteLLM
database, simply fill in the key that was originally issued to SkyLab.

The LiteLLM `.env`:

```dotenv
LITELLM_MASTER_KEY=<gateway admin key; generated automatically by --init-env>
VLLM_UPSTREAM_API_KEY=<API_KEY of the vLLM on the inference host; same as .env.API for local models>
DATABASE_URL=postgresql://litellm:<URL-encoded password>@db:5432/litellm
LITELLM_SALT_KEY=<random key created on first deployment and kept fixed afterwards; generated automatically by --init-env>
# Only needed by remote models that use api_key_env; not needed when using apikeys.
REMOTE_LAB_API_KEY=<API_KEY of the remote vLLM>
# Optional: host-side port (bound to 127.0.0.1 only) for health checks and admin tooling.
# LITELLM_HOST_PORT=4000
# Optional: a verified tag or digest for reproducible upgrades/rollbacks.
# LITELLM_IMAGE=litellm/litellm:<tested-tag>
```

`--init-env` only fills in entries that are missing or still hold example values (`replace-with-*`,
`ai-api-secret-*`); existing real values are never touched, so it is safe to run repeatedly. Upstream vLLM
keys cannot be generated: for local models they are copied from `.env.API`, and keys for remote hosts must
be entered by hand.

| Key | User / service | Scope |
| --- | --- | --- |
| `ccai_*` | Regular user → SkyLab | Personal API access approved by SkyLab |
| `AI_API_API_KEY` | SkyLab → LiteLLM | Models allowed by the LiteLLM Virtual Key |
| `LITELLM_MASTER_KEY` | Operators → LiteLLM | Gateway administration and Virtual Key issuance |
| `VLLM_UPSTREAM_API_KEY`, remote keys | LiteLLM → inference hosts | Each upstream's model API |

Never substitute one class of key for another. Regular users receive a `ccai_*` key and do not need to
know inference host IPs or service keys. When `LITELLM_RUNTIME_API_KEY` is not set, the admin-side runtime
observability features stay disabled.

### DATABASE_URL and LITELLM_SALT_KEY

`DATABASE_URL` is a database connection string, not the stored records themselves. LiteLLM uses it to
persist Virtual Key configuration and validation data, usage and spend records, user/team settings and its
own schema. Whether usage records include request content depends on LiteLLM's logging settings; do not
assume it stores only token counts. The database must be a dedicated DB with its own login role. It must
not point to the SkyLab application DB, and SkyLab Alembic must never be run against it.

`LITELLM_SALT_KEY` is used by LiteLLM to encrypt and decrypt some sensitive settings and upstream
credentials it stores; it is not a user API key. Keep it fixed, and back it up and restore it together
with the DB; replacing it makes the existing encrypted data undecryptable. It does not automatically
encrypt all logs. See the [LiteLLM encryption FAQ](https://docs.litellm.ai/docs/proxy/security_encryption_faq).

In a same-host deployment, LiteLLM and the main Compose PostgreSQL are on the same internal network, so the
host in the URL is `db:5432`, unrelated to `POSTGRES_HOST_PORT`. Do not use `pgbouncer` (LiteLLM's Prisma
needs session semantics) or `127.0.0.1` (inside the container that points to itself). When the host is
`db`, `--start` automatically creates the dedicated role and database using the account, password and
database name in the URL (if they already exist, the role password is aligned with the URL), and verifies
that the role has no table-creation privilege on the SkyLab database; LiteLLM runs its own schema
migration on startup. For a remote DB, enter that host's IP/domain and connection parameters and keep the
existing DB and salt; external DBs are created by their own administrators and the script will not touch
them. The integrated Compose does not migrate databases automatically.

## 3. Local and remote model list

The example configuration (`vllm-service/models.json.example`) defines two local models, `gemma-4-31b` (8103)
and `qwen3-14b` (8104), plus the two remote entries shown below; the model names used in this manual are
examples, and the actual public names are whatever `models.json` and the `/models` response say. The
following are field examples; merge them into the existing JSON array and keep the existing models' GPU,
context, parser and other tuning parameters.

Local entries default to `deployment` = `local`:

```json
{
  "alias": "gpt-oss-20B",
  "deployment": "local",
  "served_model_name": "gpt-oss-20B",
  "model_name": "./AImodels/gpt-oss-20B",
  "api_port": 8103,
  "gpu_memory_utilization": 0.4,
  "litellm": {"rpm": 10},
  "capabilities": {"chat": true}
}
```

Remote vLLM entries need no `model_name`, `api_port` or local GPU configuration:

```json
{
  "alias": "remote-lab-chat",
  "deployment": "remote",
  "served_model_name": "lab-chat-model",
  "api_base": "http://192.0.2.20:8103/v1",
  "api_key_env": "REMOTE_LAB_API_KEY",
  "litellm": {"rpm": 10},
  "capabilities": {"chat": true}
}
```

To let a remote model carry its own key directly, use a literal `apikeys` instead:

```json
{
  "alias": "remote-lab-private",
  "deployment": "remote",
  "served_model_name": "lab-private-model",
  "api_base": "http://192.0.2.21:8103/v1",
  "apikeys": "<API key of that remote model>",
  "litellm": {"rpm": 10},
  "capabilities": {"chat": true}
}
```

`192.0.2.20` is a documentation example address and must be replaced with the real host. The remote host
should start the model first, listen on an interface the gateway can reach, and allow connections from the
gateway's source address; confirm that its `/v1/models` really serves `lab-chat-model`. When neither
`apikeys` nor `api_key_env` is given, `VLLM_UPSTREAM_API_KEY` is used; with `api_key_env` the key is read
from the LiteLLM `.env`, and with `apikeys` it is written straight into the generated
`litellm/config.yaml`. `apikeys` and `api_key_env` cannot be set at the same time. Because `apikeys` is
plaintext, neither `models.json` nor the generated `config.yaml` may be committed or copied to an
untrusted location. The generators always write `config.yaml` with mode `0600` (owner read/write only);
keep `models.json` the same way (`chmod 600 vllm-service/models.json`).

`alias` is the name callers put in the `model` field and must be unique across all entries; local
`served_model_name` and `api_port` must be unique as well. Different remote hosts may use the same upstream
model name/port, but their public aliases must differ. `api_base` must include `/v1`, and credentials must
not be embedded in the URL. The current generator uses the `hosted_vllm` provider and this example targets
remote vLLM; cloud-native providers or other protocols require extending the generator, and entering an IP
does not convert the protocol automatically. `capabilities` is descriptive metadata: tools, reasoning or
multimodal features only work if the model and the vLLM parser actually support them. `model_info` is
merged into the generated LiteLLM `model_info` (default `"mode": "chat"`); for an embedding model
set `"mode": "embedding"` (see `models.json.example`).

The local launcher skips `remote` entries and does not consume local GPU. A fully remote deployment does
not need to run the cluster launcher. Routing for both local and remote models is handled by LiteLLM.

`litellm.rpm` is the **model capacity**: how many requests the whole model can handle per minute, shared by all users. Measure it with a benchmark before filling it in; the `10` in the examples is only a placeholder. It is **not** a per-user quota; per-user limits are set in the admin pages (see "Reading quotas and the queue" in §6). Every 60 seconds the backend reads each model's capacity from LiteLLM using `LITELLM_RUNTIME_API_KEY`.

| `litellm.rpm` | LiteLLM config | Backend queue |
| --- | --- | --- |
| Omitted | The generator fills in the default `20` | Released at capacity 20, in-progress count limited by the processing seats |
| Positive integer | Used as given | Released at that capacity, limited by the processing seats |
| `false` | `rpm` and `max_parallel_requests` are left out, and `campus_unlimited: true` is added to `model_info` | Unlimited: no release interval, processing seats or per-model queue limit; only the account quotas and the global limits (256 in progress, 300 in total) apply |

LiteLLM itself does not rate-limit a model without `rpm`; Campus applies a default of 20 on top, and **only `false` means unlimited**. The backend recognises only the `campus_unlimited` marker, so do not put it in `model_info` yourself (the generator rejects it), and do not combine `rpm: false` with `max_parallel_requests`. When the backend has no `LITELLM_RUNTIME_API_KEY`, has never read the info successfully, or reads a missing or invalid value (without the marker), it uses a capacity of 20 and 16 processing seats. These fallbacks are fixed in code, must match the generator defaults, and cannot be changed through environment variables. Redeploy with `--start` after changing it.

`litellm.max_parallel_requests` is the **processing seats**: how many requests the model processes at once. For a local model it defaults to `max_num_seqs`; for a remote model the generator fills in 16 when it is omitted, so set it to the remote vLLM's actual `max_num_seqs`. Generation can take up to 30 minutes, and a rate limit alone would let in-progress requests pile up, so the backend releases requests by both values.

Rule of thumb: **keep chat models that generate for a long time limited** (with the `rpm` measured by benchmark). `false` only suits models that answer quickly and do not hold vLLM for long (embedding models, for example). An unlimited model has no backend queue protecting it when the upstream is overloaded; requests go straight into vLLM's internal queue. If the upstream returns 429, the backend still pauses the model and probes it with a single request before resuming.

**Renaming a model:** change `alias` to the new name and list the old one in `legacy_aliases`, so callers have time to switch:

```json
"alias": "new-name",
"legacy_aliases": [{ "name": "old-name", "remove_after": "2027-06-30" }]
```

Both names work during this time. They reach the same model, so the backend counts them together: one queue, one capacity and one set of processing seats, taken from the new name. The generator marks the old name with `campus_canonical_alias` in `model_info` for this; do not write that marker yourself. Per-user limits are still set for each name. After the `remove_after` date the generator refuses to run until you delete the entry.

## 4. Production launch and taking over an existing standalone gateway

Requires Linux Docker Engine, Docker Compose 2.20 or later, and a Python with `PyYAML` and
`python-dotenv`. The script prefers `vllm-service/.venv/bin/python`; you can also point it at an
interpreter with `AI_STACK_PYTHON=/path/to/python`.
Relative mount paths in Compose resolve against the directory of the included file; see the
[Docker include reference](https://docs.docker.com/reference/compose-file/include/).

### Three-step deployment (same for fresh and existing deployments)

```bash
# 1. Fill in keys and addresses: only missing or example values are written, real values are left alone (safe to repeat)
bash scripts/prepare-ai-stack.sh --init-env
# 2. Enter the upstream keys that --init-env prompts for (e.g. the DGX VLLM_UPSTREAM_API_KEY) and prepare models.json
# 3. Pre-flight checks, config generation, DB creation, LiteLLM start, service key issuance/sync, then start the main Compose
bash scripts/prepare-ai-stack.sh --start
```

The main `.env` must first be created from `.env.example` with the required SkyLab parameters filled in;
if the LiteLLM `.env` does not exist, `--init-env` creates it from the template. `--init-env` generates
automatically:

- the LiteLLM `LITELLM_MASTER_KEY` (starting with `sk-`) and `LITELLM_SALT_KEY`;
- `DATABASE_URL` (`litellm` account, random password, `db:5432/litellm`);
- `AI_API_API_KEY` and `LITELLM_RUNTIME_API_KEY` in the main `.env` (the same `sk-` key),
  and sets both gateway URLs to `http://litellm:4000`.

`--start` runs, in order:

1. Verifies root/gateway key isolation, service key consistency, local upstream key consistency with
   `.env.API`, DB name/account isolation and required remote keys (upstreams are not queried; run
   `--check-only --check-upstreams` separately when needed);
2. Generates the production `config.yaml` and the Prometheus vLLM targets
   (`monitoring/prometheus/targets/vllm.json`);
3. When the `DATABASE_URL` host is `db`, starts the main Compose PostgreSQL, waits for it to accept TCP
   connections, then creates the dedicated role and database (or aligns the password);
4. Recreates LiteLLM to load the new routes and waits for `/health/readiness` to report the database as
   connected (the first run performs the migration first);
5. Registers `AI_API_API_KEY` in LiteLLM using the master key (alias `campus-ai-api-service`); if it
   already exists, syncs its model allowlist to the aliases currently in `models.json`;
6. Starts the main project with `docker compose up -d --build`.

It does not stop gateways belonging to other projects: if a standalone `campus-litellm` is running, the
script aborts the start and leaves the existing service alone. Stop it first, then rerun:

```bash
docker compose -f vllm-service/litellm/docker-compose.yml \
  --env-file vllm-service/litellm/.env stop litellm
bash scripts/prepare-ai-stack.sh --start
docker compose ps
curl -fsS http://127.0.0.1:4000/health/readiness
```

Verify only, without changing any file:

```bash
bash scripts/prepare-ai-stack.sh --check-only --check-upstreams
```

If the local models are not running yet, run `bash vllm-service/start_multi_model_cluster.sh` first;
skip this for fully remote deployments. LiteLLM runs inside a container, so local vLLM must listen on an
interface Docker can reach: set `API_HOST=0.0.0.0` in `.env.API` and use the firewall to restrict
8103/8104 to the host and the Docker network. The pre-flight check rejects configurations bound only to
loopback.

### Reusing an existing LiteLLM database

Keep the original `LITELLM_MASTER_KEY`, `LITELLM_SALT_KEY` and `DATABASE_URL` (for an external host enter
its IP/domain; the script will not try to create it), and put the service key originally issued to
SkyLab into `AI_API_API_KEY` and `LITELLM_RUNTIME_API_KEY` in the main `.env`. `--init-env` leaves real
values untouched; `--start` only syncs that key's model allowlist.

### Upgrading from the old host-network deployment

The old settings `AI_API_BASE_URL=http://host.docker.internal:4000` and
`DATABASE_URL=...@127.0.0.1:5433/...` are unreachable under the internal-network architecture. Run
`--init-env` once: it rewrites the gateway URL to `http://litellm:4000` and the database host to
`db:5432` (account and password unchanged), then run `--start`.

### Manual deployment workflow

The workflow itself (`.github/workflows/deploy-pve-test.yml`) is described in
[Deployment](/guides/deployment#_8-continuous-deployment-test-environment). For the AI stack: the runner
needs `/opt/skylab/.env`, `/opt/skylab/vllm-service/models.json` and, with local models,
`/opt/skylab/vllm-service/.env.API`. The workflow runs `--init-env` against `/opt/skylab` first, so the
generated keys are written back there and persist across deployments (a missing LiteLLM `.env` is created
from the template); it fails at this step if upstream keys are still missing. It then copies the files into
the checkout and runs `--start`. The runner needs `python3 -m venv` and, the first time keys are filled in,
write access to `/opt/skylab`. Manage the GPU model processes on the deployment host, outside the runner's
working directory, which a checkout may wipe.

## 5. Changing connections, restarting and rolling back

To add a model or change an IP: edit `models.json`, add the matching key to the LiteLLM `.env`, then run:

```bash
bash scripts/prepare-ai-stack.sh --start
```

`--start` recreates LiteLLM to load the new routes and syncs the SkyLab service Virtual Key's model
allowlist to the new alias list; no separate `/key/update` call is needed. If you only recreate with
`docker compose up -d --force-recreate litellm`, the allowlist is not synced and new models remain
unavailable to SkyLab users. Changing the model itself, the GPU or the local listening port also requires
restarting the local inference cluster. After editing the main `.env`, run
`docker compose up -d --force-recreate backend worker` so the containers pick up the new values. A plain
`restart` does not re-inject `.env`.

| Operation | Root-directory command / effect |
| --- | --- |
| Check status | `docker compose ps` |
| Gateway logs | `docker compose logs --tail 100 -f litellm` |
| Stop only the gateway | `docker compose stop litellm` |
| Recreate the gateway | `docker compose up -d --force-recreate litellm` |
| Stop the main Docker stack | `docker compose down`, including the taken-over LiteLLM |

**Monitoring**: "Resource Monitoring → System Health" lists the status of the AI Gateway (LiteLLM) and of
every model; when a model's upstream inference service (for example the DGX) is unreachable, a system
alert is raised (and emailed to administrators when alert email is enabled in the governance settings).
With the monitoring stack enabled, the Grafana "SkyLab AI"
dashboard shows SkyLab request volume/errors/latency plus LiteLLM and vLLM engine metrics; the vLLM scrape
targets are generated automatically by `--start` from `models.json`, and the remote host's firewall must
allow the deployment host to reach the inference port (the same rule LiteLLM needs). See
[System Monitoring](/guides/monitoring#ai-module-monitoring) for details.

`down` does not stop host vLLM processes and does not delete an external LiteLLM DB. Do not use `down -v`
as the routine stop command. When the config is missing, the Compose bind mount fails outright instead of
accidentally creating a `config.yaml/` directory.

Falling back to standalone deployment: first run `docker compose stop litellm` at the root, then run
`docker compose up -d` from `vllm-service/litellm/`, keeping the same salt and config. Standalone mode has
no `db` service, so `DATABASE_URL` must then point at a PostgreSQL host reachable from that container
instead of `db:5432`. LiteLLM is the only AI API gateway; there is no other fallback entry point.

## 6. Requesting and calling the API as a regular user

Users request a key on the AI API page; the steps, the fields and the validity periods each role can
choose are in the [AI API page manual](/manual/ai-api). Points that matter when calling the API directly:

- The key list only returns prefixes; the plaintext key is shown only to its owner.
- When requesting through the API, students must send `duration` explicitly (the default, permanent, is
  not allowed for students). The validity period starts at approval.
- Approval re-checks the duration against the applicant's current role, so a pending request whose
  duration is no longer allowed can only be rejected and submitted again.
- After rotation the old key stops working immediately; update the programs that use it at the same time.

The request-management endpoints under `/api/v1/ai-api/*` use the SkyLab login bearer token; the
inference endpoints below use `ccai_*`. These are two different kinds of authentication. Set the
`base_url` of your SDK or compatible client to `https://campus.example.edu/api/v1/ai-proxy`, without an
extra `/v1` segment.

| Method / endpoint (relative to the base URL) | Purpose |
| --- | --- |
| `GET /models` | List the model IDs available to the current service key |
| `POST /chat/completions` | Chat with messages; SSE streaming available |
| `POST /completions` | Prompt-based text generation; requires upstream support |
| `POST /responses` | Responses format; requires upstream support |
| `POST /embeddings` | Text embeddings; requires an embedding model in `/models` |
| `GET /rate-limit/status` | The account's points per minute (shared by all its keys), the remaining calls converted for each model, and the in-progress count; takes no points |
| `GET /usage/my` | Usage statistics of the key's owner (last 30 days by default) |

SkyLab does not forward LiteLLM's admin, key, DB or health APIs. Other endpoints are currently outside
the public scope of the SkyLab proxy.

### curl: model list and chat

```bash
export CAMPUS_AI_BASE_URL='http://localhost:8082/api/v1/ai-proxy'
read -rsp 'SkyLab ccai key: ' CAMPUS_AI_API_KEY; echo
export CAMPUS_AI_API_KEY
curl --fail --silent --show-error \
  --config <(printf 'header = "Authorization: Bearer %s"\n' "$CAMPUS_AI_API_KEY") \
  "$CAMPUS_AI_BASE_URL/models"

curl --fail --silent --show-error \
  --config <(printf 'header = "Authorization: Bearer %s"\n' "$CAMPUS_AI_API_KEY") \
  -H 'Content-Type: application/json' \
  --data '{"model":"gpt-oss-20B","messages":[{"role":"user","content":"請用繁體中文簡述你的功能。"}],"max_tokens":512}' \
  "$CAMPUS_AI_BASE_URL/chat/completions"
```

Replace `model` with an ID returned by `/models` to switch models. The same IDs are listed on the
**Models** tab of the platform's AI API page, which any signed-in user can open without a key. For
streaming, add `"stream":true`
and pass `--no-buffer` to curl to receive `data:` events line by line. Reasoning models may spend
reasoning tokens first; if `content` comes back empty with `finish_reason=length`, increase the token
budget and check the model parser first rather than concluding that the connection is broken.

Embeddings can be sent in batches: pass an array of strings as `input` and one request returns the same number of vectors (match them by `index` in `data`), counted as **one call** against the quota; embeddings have no separate quota. A request body is limited to 8 MiB by default (`AI_API_MAX_REQUEST_BODY_BYTES`; larger bodies get 413). This applies to every kind of request, and an image sent as base64 takes about 4/3 of its file size. Split large data into batches below the limit:

```bash
curl --fail --silent --show-error \
  --config <(printf 'header = "Authorization: Bearer %s"\n' "$CAMPUS_AI_API_KEY") \
  -H 'Content-Type: application/json' \
  --data '{"model":"BIRC-Embedding","input":["First passage","Second passage","Third passage"]}' \
  "$CAMPUS_AI_BASE_URL/embeddings"
```

Python can call the API over plain HTTP without any particular SDK:

```python
import json
import os
from urllib.request import Request, urlopen

base = os.environ["CAMPUS_AI_BASE_URL"].rstrip("/")
request = Request(
    base + "/chat/completions",
    data=json.dumps({
        "model": "gpt-oss-20B",
        "messages": [{"role": "user", "content": "你好"}],
        "max_tokens": 512,
    }).encode(),
    headers={
        "Authorization": "Bearer " + os.environ["CAMPUS_AI_API_KEY"],
        "Content-Type": "application/json",
    },
)
with urlopen(request, timeout=240) as response:
    payload = json.load(response)
print(payload["choices"][0]["message"])
```

A query string on the URL is not forwarded to the model service, so put every parameter in the JSON body.

### Reading quotas and the queue

| Layer | Default | What it means |
| --- | --- | --- |
| Account points per minute | Students 20, teachers 50 points per 60-second sliding window; administrators are unlimited | One pool shared by all of the account's keys, all models and all generation endpoints (embeddings included); rotating a key does not reset it. Administrators change the role defaults (1–1000 or unlimited) under "Resource Policies → AI API → Account quota" and set a per-user override (role default / 1–1000 / unlimited) in User Management |
| Per-model per-user limit N | Unset = 20 calls per user per minute | Administrators set calls per user per minute (1–1000) for each model under "Resource Policies → AI API → AI model per-user limits". Each call takes 20 ÷ N points; see the table below. Blank = no limit (no points taken). `0` takes the model offline: new requests get 403 `model_not_allowed`, while requests already queued or in progress finish normally |
| In-progress requests | 3 per account (queued + in progress) | Over the limit returns 429. Administrators change the global default under "Resource Policies → AI API → Account quota" and set a per-user override (global default / a number / unlimited) in User Management; administrators are unlimited. Unlimited is still capped by the 300 queued-plus-in-progress total |
| Model list | 30 requests per 60 seconds for each approved request | `/models` has its own quota and does not use the generation quota |
| Quota status | Takes no points | `/rate-limit/status` reports the account points, the calls converted for each model and the in-progress count; `disabled=true` and `error` have to be read separately |
| Fair queue | One queue per model, released at 90% of the model capacity | See below; administrators skip the quotas but still queue |
| Model capacity | `litellm.rpm` in `models.json`; 20 when omitted or unreadable; `false` for unlimited | How many requests the whole model handles per minute. It must be measured with a benchmark and is not a per-user quota (see §3) |
| Processing seats | `max_num_seqs` for local models; `litellm.max_parallel_requests` for remote models, 16 when omitted or unreadable; no limit for unlimited models | How many requests the model processes at once, regardless of length; at most 256 across all models (see §3) |
| Built-in AI assistant | 30 messages per 60 seconds for each logged-in account | `/ai/assistant/chat` uses the `ai-assistant` scope; one message may call the model several times (reading help, answering, checking the answer) but counts once |
| AI PVE assistant | The chat route sets no separate RPM dependency | This does not mean unlimited capacity: it is still bound by login permissions, the System AI transport and upstream limits, and the public API's account quota does not apply to it |

How the two layers relate: the per-model limit N is set in calls, and the backend converts it to points taken from the account's points per minute. The base is 20 points: each call takes 20 ÷ N points (counted in thousandths of a point and rounded down, so exactly N calls use up 20 points). The account points are a cap for the whole account and override the per-model limits: whichever runs out first blocks first.

| Model N | Points per call | Student (20 points) per minute | Teacher (50 points) | Account unlimited |
| --- | --- | --- | --- | --- |
| 100 | 0.2 | 100 calls | 250 calls | No limit |
| 20 (unset) | 1 | 20 calls | 50 calls | No limit |
| 10 | 2 | 10 calls | 25 calls | No limit |
| 5 | 4 | 5 calls | 12 calls | No limit |
| Blank (no limit) | 0 | No limit | No limit | No limit |
| 0 | — | Offline 403 | Offline 403 | Offline 403 (except administrators) |

All models share the same points: after a student calls a model with N=10 five times (10 points), a model with N=20 has only 10 calls left. With nothing configured, the limits are the same as before: 20 calls per minute for students and 50 for teachers.

Requests are checked in this order: parse the body and get the model (400 if malformed) → is the model offline (403) → take the account points → in-progress count → queue. A rejected request gets 429 with `detail.scope` naming the layer: `account` (account points) or `in_progress` (in-progress count); retry after the `Retry-After` delay. Malformed requests (400) and offline models (403) take no points; a request stopped by the in-progress count has already taken its points. A normal call and a streaming call each take points once; upstream retries are handled by the relay, and the same logical request does not take points again.

Reading `/rate-limit/status`: `limit_per_minute`, `current_usage` and `remaining` are account points (`limit_per_minute` and `remaining` are `null` when unlimited). `model_limits` lists the models currently online plus any model with a setting; `limit` is N (`null` = no limit, `0` = offline), and `current`/`remaining` convert the account's used points into calls of that model (rounded down, so the two may add up to less than N; `remaining` is `null` when the account or the model is unlimited). The sliding window does not reset on the hour; the `reset_at` in the status response is the query time plus one window, not the exact moment the next slot frees up, so query again when you need the remaining value. When an administrator changes a quota, the next new request uses the new value; requests already queued or in progress are not affected.

How the fair queue works:

- Each model releases one request every `60 ÷ (model capacity × 0.9)` seconds, and never more requests in progress than its processing seats; when the seats are full, requests wait their turn until one finishes. Unlimited models (`litellm.rpm: false`) skip the interval and the seats and only queue when 256 requests are in progress across all models. The queue takes turns between users: everyone's **first** request goes ahead of anyone's **second** request, and one user's requests are handled in the order they were sent.
- Each model queues at most "releases per minute × 110 ÷ 60" requests (what can be released within 110 seconds, leaving 10 seconds for later users who move ahead under the turn-taking rule). When the queue is full and the new request's user has fewer requests queued for this model than the user with the most, that user's **newest** request gives up its place (gets 503) and the new request goes in; otherwise the new request gets 503. Users who send many requests at once are the first to give way.
- A request that waits more than 120 seconds gets 503 and is never sent to the model; if the client disconnects, the request leaves the queue.
- At most 64 requests can be at the entrance before queueing at the same time, and at most 300 can be queued or in progress in total; beyond that the response is also 503. The entrance also has per-key and per-account limits: at most 32 requests in the entrance stage (authentication and receiving the body) for one key, and at most 32 generation requests from one account reading their bodies at the same time; exceeding either also returns 503.
- The 503 has `code` `server_busy` and a `Retry-After` estimated from the queue length; wait for it before retrying instead of resending immediately.
- Time limits: at most 120 seconds of queueing; once released, a request runs to completion, with at most 30 minutes of generation.
- If the result is ready within 30 seconds of release, the response is unchanged. After 30 seconds the backend first returns HTTP 200 and then sends keepalive data every 15 seconds, so proxies along the way do not drop an idle connection: an SSE comment `: keep-alive` for streaming, a newline before the JSON body for non-streaming. Standard SSE parsers and JSON parsers skip them; the OpenAI SDK needs nothing extra.
- An error that happens after keepalive has started (generation over 30 minutes, an upstream error) can no longer change the status code: a non-streaming body is `{"error": {...}}`, and a stream ends with one `data: {"error": {...}}` event. Check the body for `error` instead of relying on the status code alone. If a streaming request fails before the model has produced any output, the error event also carries a numeric `status` field holding the original HTTP status code (for example 429 or 400), so clients can decide whether to retry. Errors that happen after output has started, and non-streaming bodies, do not have this field, so do not assume it is always present.
- Set the client timeout as the gap between two reads (for example the read timeout of httpx or urllib), 240 seconds is recommended; do not set a total request timeout shorter than the expected generation time. Deploying or restarting the backend interrupts requests in progress.

For example, with a model capacity of 60 the model releases 54 requests per minute and queues at most 99; if 100 users send one request each, all are accepted and the last one is released after about 110 seconds. For 100 users to queue for the same model at once, the model capacity must be at least 60.

Students 20 points, teachers 50 points, 20 calls per model and 3 in progress are defaults; the actual limits are whatever the status response reports. The backend releases only 90% of the model capacity, so LiteLLM normally does not return 429.

### Operational verification

```bash
bash scripts/prepare-ai-stack.sh --check-only --check-upstreams
curl -fsS http://127.0.0.1:4000/health/liveliness
curl -fsS http://127.0.0.1:4000/health/readiness
# With the SkyLab backend running, use the admin key to verify the gateway model list, upstreams and backend connectivity.
read -rsp 'LiteLLM master key: ' LITELLM_MASTER_KEY; echo
export LITELLM_MASTER_KEY
bash scripts/verify-litellm-staging.sh
unset LITELLM_MASTER_KEY

# Smoke-test the public API with an approved SkyLab test key.
export AI_API_SMOKE_KEY="$CAMPUS_AI_API_KEY"
AI_API_PUBLIC_BASE_URL=http://localhost:8082/api/v1 bash scripts/verify-ai-api-cutover.sh
unset AI_API_SMOKE_KEY
```

`verify-litellm-staging.sh` needs curl and jq; it checks that the gateway's model list equals the aliases
in `models.json`, that every deployment is healthy and that the backend container reaches the gateway.
`verify-ai-api-cutover.sh` needs curl and python3; it lists the models visible to the key and sends one
short non-streaming request to each: a chat completion for chat models and an embeddings request for
embedding models, so it consumes a little model usage (use a dedicated test key). Embedding models are
recognised from the `mode` or `supported_endpoints` fields in the model list; set
`AI_API_SMOKE_EMBEDDING_MODELS` (comma- or space-separated model IDs) for embedding models the model
list does not identify that way. It does not test streaming, `/completions` or `/responses`. Run
`unset CAMPUS_AI_API_KEY` when you are done.

### Live health check (points, queueing, long-output keepalive)

After deploying to a test environment, run `scripts/AI_live_test/ai_api_health_live.py` to verify the points
limits, combined queueing and long-output keepalive in one pass. It is read-only by default: it changes no
admin settings and creates no accounts or keys; it only calls the public API with the `ccai_*` keys you keep
locally.

**Prerequisites** (in the ignored local file `.env.ai-api-load.local`; template: `.env.ai-api-load.example`):

- `AI_API_PUBLIC_BASE_URL` and at least 5 `CCAI_API_KEY_nn` keys that belong to different **non-admin**
  accounts left at the default quota (student 20 points, 3 in progress). To test an unlimited model, add one
  admin key and pass `--allow-admin`.
- `AI_API_CAPACITY=model=C,...`: model capacity C (`litellm.rpm` in `models.json`; measure it with
  `run_sharegpt_benchmark.sh`). The queue limit is Q = floor(1.65 x C). Models without a value make
  `queue.burst`, `queue.fairness`, `queue.overflow` and `combo.long-under-queue` SKIP.
- `AI_API_SEATS=model=S,...`: model processing seats (`max_num_seqs`), used by `combo.long-under-queue`
  (which also needs `AI_API_CAPACITY`).
  Both can be overridden temporarily with `--capacity M=C` and `--seats M=S`; the CLI wins over the file.
- `--unlimited-model M`: the platform-unlimited model (`litellm.rpm: false` in `models.json`) for
  `queue.unlimited-model`. It is only tested when explicitly specified, with an admin key and
  `--allow-admin`; without it the check SKIPs. A per-user unlimited limit (status `limit` is `null`)
  does not mean the platform is unlimited, so the check never picks a model from that.

```bash
python scripts/AI_live_test/ai_api_health_live.py --list                  # list every check, no network
python scripts/AI_live_test/ai_api_health_live.py --dry-run               # what would run and how many requests
python scripts/AI_live_test/ai_api_health_live.py --model M               # quick, about 8-12 minutes
python scripts/AI_live_test/ai_api_health_live.py --only points.exhaust --only 'keepalive.*'
python scripts/AI_live_test/ai_api_health_live.py --suite keepalive --long-seconds 330
python scripts/AI_live_test/ai_api_health_live.py --profile full --yes --model M   # about 25-40 minutes
python scripts/AI_live_test/ai_api_health_live.py --strict --model M      # first formal acceptance after merge
```

| Flag | Meaning |
|---|---|
| `--profile quick\|full` | quick: `pre`, `points` (except `exhaust`, `unlimited-account`), `queue.burst`/`fairness`, `keepalive.calibrate`/`nonstream`/`stream`; full: everything, and `combo.*` also needs `--yes` |
| `--suite a,b` | Run only these groups (`pre`, `points`, `queue`, `keepalive`, `combo`) with every check in them; `pre` always runs first |
| `--only P` / `--skip P` | Select / exclude by check ID, `*` allowed, repeatable; `--only` beats the profile; a mistyped ID is an error (exit 2) |
| `--model`, `--long-model`, `--queue-model` | Model for general / keepalive / queue checks; `--model` defaults to the limited model with the smallest per-user limit N; `--long-model` defaults to `--model`, and when neither is given to the slowest limited model as measured; `--queue-model` defaults to `--model` |
| `--unlimited-model M` | Platform-unlimited model (`litellm.rpm: false`) for `queue.unlimited-model`; required, otherwise that check SKIPs. A per-user unlimited limit is not the same as platform unlimited |
| `--long-seconds`, `--long-tokens-cap`, `--prompt-tokens` | Keepalive: seconds to generate (quick 45, full 330), `max_tokens` cap (16384), prompt size for the long-prompt check; if a model's `max_model_len` is smaller and the request returns 400, lower the cap yourself |
| `--keepalive-after`, `--keepalive-interval` | Backend keepalive timing, default 30 / 15 s (matches `relay_service.py`); change only if the backend changed |
| `--duration`, `--queue-slack` | `queue.retry-storm` duration (60) and the allowance added to the `queue.burst` time limit (30 s) |
| `--per-key` | Requests in flight per key, replacing the conservative default of 3; use only when the account's concurrency is known to be unlimited (e.g. admins), so `queue.burst` and `queue.overflow` can be filled with few keys |
| `--keys`, `--allow-admin`, `--env-file`, `--base-url`, `--timeout`, `--report-file` | Same names and meaning as `ai_api_load_live.py` |
| `--max-calls N` | Most point-consuming requests one check may send (120); beyond that the check SKIPs |
| `--dry-run` / `--fail-fast` / `--strict` / `--yes` | Send no generation requests / stop at the first FAIL / count SKIP as failure / allow heavy checks |

**Reading the result**: each check prints `[PASS]`, `[FAIL]` or `[SKIP]` with the numbers it measured; the full
detail is in `test-results/ai-api-health/latest.json` (keys masked, only the host name recorded). Exit codes:
0 all PASS or only SKIP; 1 any FAIL (SKIP too with `--strict`); 2 configuration error; 130 interrupted.
**SKIP is not a pass**: a keepalive check SKIPs with a reason when the response never crossed 30 seconds, so
raise `--long-seconds` or use a slower model. A failing `pre.*` check stops the rest. Re-run one failing
check with `--only <id>`; point-consuming checks prefer keys that have not been used yet and wait for the
points window to clear (up to 65 s) when needed.

**Items the script cannot see and you must confirm by hand** (also printed at the end):

- vLLM aborts after a client disconnect and `num_requests_running` drops within 5 seconds.
- LiteLLM 429 count is 0; the user_id in the backend `queue_full` / `queue_displaced` logs matches who was
  rejected in the overflow run.
- PgBouncer `cl_waiting` peak is 0 and `/api/v1/utils/health-check/ready` stays 200 during the run.
- A change to a personal override, a model going offline or the role defaults takes effect on the next
  request (confirm quickly with `--only points.status-math` after each change).
- The admin AI usage page shows the duration and status of long requests; after the run the test accounts'
  status is back to the defaults with `in_progress` 0.

## 7. Troubleshooting

| Symptom | What to check / do |
| --- | --- |
| `4000` already in use / two gateways | Check the Compose project with `docker ps`; stop the old gateway before taking over, or set `LITELLM_HOST_PORT` |
| Backend cannot reach the gateway | `AI_API_BASE_URL` should be `http://litellm:4000` (the old `host.docker.internal` no longer applies; run `--init-env` to rewrite it) |
| Local upstream returns 401 | `API_KEY` in `.env.API` must match the LiteLLM upstream key |
| Local upstream unreachable | `API_HOST` in `.env.API` must be `0.0.0.0` (the container connects via `host.docker.internal`), and restrict the engine port with the firewall |
| Remote model connection fails | Check IP/domain, listening interface, firewall, `/v1`, served model name and key consistency |
| SkyLab 401 / 403 | Check whether the `ccai_*` key is approved, expired or revoked; whether the service Virtual Key is valid and allows the model (`--start` re-registers and syncs it) |
| New model missing from the model list | Redeploy with `--start`: it regenerates the config, recreates LiteLLM and syncs the service key allowlist |
| `--start` stuck waiting for LiteLLM readiness | `docker compose logs litellm`; usually wrong `DATABASE_URL` credentials/host, or the first migration is still running |
| Key issuance returns HTTP 400 | Another key already uses the alias `campus-ai-api-service`: put that key into `AI_API_API_KEY`, or revoke it in LiteLLM and rerun |
| 429 | Check `detail.scope`: `account` is the account points per minute (see §6 for the points each model takes), `in_progress` the in-progress count; retry after the `Retry-After` delay |
| 400 `unsupported_parameter` / `invalid_model` | The body contains a field that only LiteLLM uses, such as `fallbacks`, `num_retries`, `timeout` or `extra_headers`, or `model` is a comma-separated list. Neither is supported; remove the field named in `error.param`, or send a single model ID. These requests take no points |
| 400 `too_many_sequences` | The request would expand into more sequences than the model's seat count allows: `n` or `best_of` is too large, or a `/completions` `prompt` array has too many entries (when the seat count cannot be read, the limit is 16). Lower `n` or `best_of`, or split a `prompt` array across separate requests. These requests take no points |
| 403 `model_not_allowed` | The model is offline (an administrator set its per-user limit to `0`); use another model from `/models` |
| 413 / 415 | Request exceeds `AI_API_MAX_REQUEST_BODY_BYTES`, or Content-Type is not JSON |
| 503 `server_busy` | The queue is full, the request waited more than 120 seconds (including when the processing seats stay full), or it gave way to another user; retry after the `Retry-After` delay |
| 502 / other 503 | Check whether the gateway, upstream and DB are available, then read the backend/LiteLLM logs |
| DB authentication / migration failure | Check the dedicated role, URL-encoded password, DB host and port; do not switch to the SkyLab DB |
| Cannot decrypt after changing the salt | Restore the original salt and the matching DB backup; old ciphertext cannot be repaired with a new salt |
| `.env` changes have no effect | Recreate the affected containers with `up -d --force-recreate` |
| `8000` or `6379` port conflict | Set `BACKEND_HOST_PORT` / `REDIS_HOST_PORT`; service ports between containers stay unchanged |

LiteLLM only opens port `127.0.0.1:4000` on the host and is unreachable from external networks; traffic
between containers always uses the Compose internal network. The normal entry point for users is SkyLab
(nginx → backend); LiteLLM is not exposed through nginx. For the full LiteLLM feature set and key
management, see [Virtual Keys](https://docs.litellm.ai/docs/proxy/virtual_keys) and the
[vLLM provider](https://docs.litellm.ai/docs/providers/vllm).
