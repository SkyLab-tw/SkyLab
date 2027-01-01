# Upgrading and migrations

How to move a running SkyLab deployment to a newer commit. The stack is one `docker-compose.yml`; upgrading means pulling the new code, rebuilding the images and letting `prestart` apply the database migrations.

## Before you upgrade

1. **Back up first.** Take a database dump, archive the uploaded files and copy `.env`; see [Backup and restore](/operations/backup). Migrations cannot be undone safely without it.
2. **Read the changelog.** The [Changelog](/changelog) lists what changed since your commit. Entries about `.env`, the gateway, LDAP or `SECRET_KEY` usually need an action on your side.
3. **Check free space.** `docker compose build` keeps old image layers until you prune them.
4. **Pick a quiet time.** The backend and worker restart; consoles and running jobs are interrupted, machines on Proxmox keep running.
5. **Watch the `db` image.** If an upgrade changes the PostgreSQL major version of the `db` service (currently `postgres:18`), the existing data volume cannot be reused as is: dump before, then restore into the new version.
6. **Check that uploaded files are on volumes.** Run `docker compose exec backend grep -cE ' /app(/backend)?/data ' /proc/mounts`. If it prints `0` instead of `2`, the running container still keeps every uploaded file inside itself and the standard upgrade would delete them: follow [Keeping uploaded files](#keeping-uploaded-files) instead.

## Standard upgrade

```bash
cd /opt/skylab/app                       # your checkout
git fetch origin
git log --oneline HEAD..origin/main      # what you are about to get
git pull --ff-only origin main

# replaces the containers: only continue if check 6 above printed 2
docker compose up -d --build --scale litellm=0   # with the AI stack: bash scripts/prepare-ai-stack.sh --start
docker compose logs -f prestart          # waits for the DB, runs "alembic upgrade head", exits
docker compose up -d --force-recreate --no-deps nginx   # loads the new nginx template
```

The last command is needed because Compose does not replace a container when only the content of a mounted file changed: without it, nginx keeps the rules it read when it was last started. If you run the monitoring profile, do the same for its configuration files:

```bash
docker compose --profile monitoring up -d --force-recreate --no-deps prometheus alloy loki
```

`prestart` applies every migration between your old revision and `head`, creates the bootstrap administrator if it does not exist, then exits. The backend only starts after `prestart` has finished successfully. When the readiness endpoint answers `200` again the upgrade is done:

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://localhost:8082/api/v1/utils/health-check/ready
```

The test environment is upgraded by the "Deploy to PVE Test" GitHub Actions workflow instead; it performs the same steps on the self-hosted runner, see [Deployment](/guides/deployment#_8-continuous-deployment-test-environment).

## Keeping uploaded files

Files that users upload are stored on disk; the database only holds their names and sizes. `backend`, `worker` and `prestart` mount the same two volumes for them:

| Volume | Path in the container | Contents |
| --- | --- | --- |
| `app-upload-data` | `/app/data` | template attachments, avatars, AI Check rubrics and attachments |
| `app-course-file-data` | `/app/backend/data` | weekly class materials, teaching environment documents |

Versions before December 2026 had no volume for these paths. The files lived in the writable layer of the `backend` container and are lost as soon as that container is replaced: by `docker compose up -d --build`, by `docker compose up -d` after a change to `.env`, or by `docker compose down`. The upgrade that adds the volumes replaces the container too, so move the files **before** you start the new version. This is needed once per server. Between `git pull` and the last step, do not run any other `docker compose up` or `down`.

1. Pull the new code and build the image while the old version is still running:

   ```bash
   cd /opt/skylab/app
   git pull --ff-only origin main
   docker compose build backend
   ```

2. Stop the services that write files, then copy both directories out of the old container. `stop` keeps the container; `down` would delete it. "Could not find the file" means nothing of that kind was ever uploaded, and you can continue:

   ```bash
   docker compose stop backend worker
   mkdir -p ~/skylab-uploads/data ~/skylab-uploads/backend/data
   docker compose cp backend:/app/data/. ~/skylab-uploads/data/
   docker compose cp backend:/app/backend/data/. ~/skylab-uploads/backend/data/
   find ~/skylab-uploads -type f | wc -l        # number of files saved
   ```

3. Fill the new volumes through a one-off container. It creates the volumes and leaves the old container alone. It also runs as the application user, so the files get the right owner (files put back with `docker compose cp` would belong to root, and the backend could no longer replace or delete them):

   ```bash
   tar -C ~/skylab-uploads -cf - data backend/data \
     | docker compose run --rm -T --no-deps backend tar -xf - -C /app
   docker compose run --rm -T --no-deps backend \
     sh -c 'find /app/data /app/backend/data -type f | wc -l'        # must not be lower than the number above
   ```

4. Continue with the start command from the standard upgrade. Do this last: a migration may need the uploaded files, so they have to be in place when `prestart` runs.

Afterwards open a template attachment and a class material in the browser, and only then delete `~/skylab-uploads`. Later upgrades keep the volumes and need none of this. Never add `-v` to `docker compose down` on a server: it deletes the uploads together with the database.

If the "Deploy to PVE Test" workflow performs this upgrade, it goes straight to starting the new version. Before you run it, do step 2 in the runner's checkout. After it has finished, put the files back there with `tar -C ~/skylab-uploads -cf - data backend/data | docker compose exec -T backend tar -xf - -C /app`.

## New environment variables

Compare the template with your file after pulling:

```bash
diff <(grep -oE '^#? ?[A-Z_]+=' .env.example | tr -d '# ' | sort) \
     <(grep -oE '^[A-Z_]+=' .env | sort)
```

Variables that only exist in `.env.example` are new. Most have defaults; the [environment variable reference](/operations/environment) shows which ones are required. The same applies to `vllm-service/litellm/.env` when you run the AI stack.

## Checking the migration state

```bash
docker compose exec backend alembic current      # revision the database is at
docker compose exec backend alembic history | head
docker compose exec backend alembic heads        # must print exactly one head
```

- `current` equals `heads` after a successful upgrade.
- `heads` reads the migration scripts in the image, not the database. More than one head means the code has unmerged migration branches and `upgrade head` refuses to run; merge the heads in code first.
- If `current` fails with "Can't locate revision", the database was migrated by code this checkout does not contain (this happens on shared development databases). Do not force it; find the code that created that revision first.
- A failed migration rolls back its transaction, so the database stays at the revision `current` reports. Fix the cause, then run the start command above again; `prestart` continues from there.

Migrations connect to PostgreSQL directly instead of through PgBouncer, because they run DDL in long transactions. Nothing has to be configured for that; `prestart` is already wired that way (`POSTGRES_SERVER=db`).

## Rolling back

There is no automatic downgrade. If a release has to be reverted:

1. `docker compose down` (keep the volumes: no `-v`).
2. Restore the database dump taken before the upgrade (see [Backup and restore](/operations/backup#restoring-the-database)).
3. `git checkout <previous commit>`, then rebuild and start with the same command as in the standard upgrade.

Uploaded files stay in their volumes. If the previous commit is older than [those volumes](#keeping-uploaded-files), its `docker-compose.yml` does not mount them and the files seem to be gone: archive them before step 1 ([Backing up uploaded files](/operations/backup#backing-up-uploaded-files)) and, after step 3, unpack the archive into the running container with `docker compose exec -T backend tar xzf - -C /app < <archive>`. They are then inside the container again, so follow [Keeping uploaded files](#keeping-uploaded-files) at the next upgrade.

Rolling back the code without restoring the database is only safe when the new migrations were additive, which the changelog does not guarantee.

## Breaking changes to know about

These changes can require an operator action. If you upgrade across them, do the action in the table.

| Change | Action |
| --- | --- |
| LDAP connections verify the server certificate and host name | Mount the campus CA into `backend` and `worker` and set `LDAP_CA_CERT_FILE`; see [Deployment](/guides/deployment#_6-ldap-active-directory-over-tls). |
| SMTP connections verify the server certificate and host name | If the mail server uses a private CA or a self-signed certificate, mount the campus CA into `backend` and `worker` and set `SMTP_CA_CERT_FILE`; see [Deployment](/guides/deployment#smtp-over-tls). If you use `SMTP_SSL=true` for port 465, also set `SMTP_TLS=false`: with both enabled the backend refuses to start. |
| Compose no longer defaults an empty `SMTP_HOST` to MailCatcher | Local environments that relied on the old default send no mail after the upgrade. To keep using MailCatcher, set `SMTP_HOST=mailcatcher`, `SMTP_PORT=1025`, `SMTP_TLS=False`, `SMTP_SSL=False` and `EMAILS_FROM_EMAIL` in `.env`; outside `local`, a `mailcatcher` host counts as no mail configured. |
| `SECRET_KEY` also encrypts stored credentials | Never edit it by hand; rotate with `backend/scripts/rotate_secret_key.py`. |
| Gateway moved from HAProxy / Traefik / certbot to nginx, certificates supplied by the administrator | Re-run the installer on a Debian 13 gateway (it stops the old HAProxy / Traefik services), then enter the certificate paths on the "HTTPS certificate" tab of the "Gateway VM" page. Certificates certbot already issued can be reused by entering `/etc/letsencrypt/live/<name>/fullchain.pem` and `privkey.pem`; renewing them is then up to you. |
| Proxmox settings moved from `.env` to per-connection records | `PROXMOX_*` variables are ignored; configure connections on the "PVE Management" page. |
| The built-in nginx trusts `X-Real-IP` / `X-Forwarded-Proto` only from `SKYLAB_TRUSTED_PROXY` | Set the variable to the gateway's address when SkyLab is served through it. |
| Database normalised to 3NF (October 2026) | Class machines that were never recorded in a batch task show as "not provisioned" after the upgrade; rebuild them from the class workspace. |
| Templates are platform templates; PVE-side conversion removed | Existing PVE templates keep working; new templates are created from the "Templates" page without converting the source machine. |
| Uploaded files moved to the volumes `app-upload-data` and `app-course-file-data` (December 2026) | Copy the files out of the old `backend` container **before** starting the new version, otherwise they are deleted with it; see [Keeping uploaded files](#keeping-uploaded-files). |
| Outbound allow rules in the firewall no longer override the blocked subnets (December 2026) | Needed if "Default Blocked Subnets / IPs" is set. On the "IP Management" page, click "Edit Subnet Config" and then "Update Config" without changing anything; this puts the allow rules that already exist on the machines behind the blocking rules. Allow rules that administrators wrote for a blocked subnet before the upgrade stop working too, because they carry no marker. Create them again as an administrator afterwards; the platform then starts their comment with `SkyLab:admin-allow`, and they take effect. See [Firewall](/manual/firewall). |
| Smaller limits on the size of a request (December 2026) | The API used to accept up to 256 MB per request. Now it accepts 2 MiB, or 64 KiB without a login; larger requests get 413. Only the upload endpoints accept more, each with its own limit, up to 101 MiB for class materials. The AI API (`/api/v1/ai-proxy`) accepts `AI_API_MAX_REQUEST_BODY_BYTES`, which can be raised to 16 MiB at most. Check your scripts that send large requests, and if your own reverse proxy in front of SkyLab limits the request size, make sure it allows at least 101 MiB. All limits are in `backend/app/core/request_body_limit.py`. |
| `/ws/vnc/{vmid}` ignores `vnc_port` and only accepts a `vnc_ticket` the same user has just obtained (December 2026) | Only matters if you wrote your own client for this endpoint; see [VNC console](/reference/websocket#vnc-console). |
| LXC containers in teaching environments are always unprivileged (December 2026) | Nothing to do for existing environments: one that was stored with the privileged setting is published and built as unprivileged. Scripts that send `custom_unprivileged: false` have to stop doing so, because the API refuses it. |
| Quick practice machines no longer count towards the personal quota (December 2026) | Nothing to do. If you raised quotas to make room for quick practice, you can lower them again. |
| Port forwarding accepts only TCP and UDP (December 2026) | Have the owner or an administrator delete rules with another protocol, such as sctp. Earlier versions accepted them and set them up on the gateway as TCP. They are no longer written to the gateway, and every sync logs one ERROR per rule in the backend log until they are deleted. |
| Passwords that users chose for cloned machines are turned into hashes (January 2027) | **Cannot be undone**, so back up the database first. For machines cloned from a template with a version from before October 2026, these passwords were still stored in a form that could be decrypted. After the upgrade SkyLab no longer shows them, and a forgotten password has to be reset. The machines keep their current password, and passwords generated by SkyLab stay visible to the owner. |
| A new machine is not created if the blocked subnets cannot be applied to it (January 2027) | Nothing to do. Earlier versions created the machine anyway and only logged an error. If creation now fails with "Failed to configure default firewall rules", look for the reason in the backend log and check the PVE connection. |
| Old and new names of a renamed AI model share one capacity (January 2027) | Only matters if `vllm-service/models.json` uses `legacy_aliases`. Run `bash scripts/prepare-ai-stack.sh --start` once to rewrite the LiteLLM configuration; until then the two names are still counted separately. |
| A machine can only send packets from the IP address assigned to it (January 2027) | The limit is on by default. Containers, and VMs that take their address through cloud-init, get it the next time they are started from the platform, or when you save the subnet configuration on the "IP Management" page. Before upgrading, find the machines that use other addresses on their first network card, such as a virtual IP, or that forward packets for other machines: those packets will be blocked until you add the addresses to the machine's `ipfilter-net0` IPSet in PVE. Also check that templates without cloud-init are marked "Platform can't set password", because VMs made from an unmarked one may lose their network. To keep the limit off, set `FIREWALL_IPFILTER_ENABLED=false` in `.env` before you start the new version; see [Source IP restriction](/manual/firewall#source-ip-restriction-administrators). |
| The AI API accepts requests of up to 8 MiB by default (January 2027) | The default used to be 1 MiB, too small for most images. If your `.env` contains `AI_API_MAX_REQUEST_BODY_BYTES=1048576`, copied from an earlier `.env.example`, change it to `8388608`; otherwise the old limit stays. |
| A machine whose creation was interrupted is deleted even if it is running (January 2027) | Nothing to do for new machines. If the backend or worker stopped after starting a machine but before registering it, the platform builds an approved request again and deletes the first machine. Machines left behind by earlier versions are not deleted: look on the "Resource Management" page for machines that exist only on PVE, and delete the ones nobody uses. |
| Machines whose internet line was deleted are really cut off (January 2027) | Earlier versions removed the line but left such a machine able to reach the internet. Within about 10 minutes of the upgrade, the platform blocks outbound traffic on every machine whose internet line was deleted and not created again. If one of them should be online, create "Let a machine reach the internet" for it again. |

## Upgrading the gateway and the desktop client

- The gateway VM is updated from the "Install services" tab of the "Gateway VM" page: "Reinstall" runs the `gateway/install.sh` shipped in the backend image, so upgrade SkyLab first. Reinstalling empties the generated nginx files; "Sync rules to Gateway" writes the rules back (the tab does it by itself when it sees the installation finish). The installer refuses anything but Debian 13.
- SkyLab Connect checks GitHub (`SkyLab-tw/SkyLab-Connect`) for a newer release when it starts and offers the new installer. `DESKTOP_CLIENT_DOWNLOAD_URL` only decides where the platform's download link points; a client release needs no backend change.

## Upgrading the AI stack

LiteLLM runs in the Compose stack with its own `vllm-service/litellm/.env`; the vLLM engines run outside Compose. After pulling, run `bash scripts/prepare-ai-stack.sh --start` instead of `docker compose up -d --build`: it re-reads `vllm-service/models.json`, rewrites the LiteLLM configuration and the Prometheus targets, recreates the LiteLLM container, syncs the service key's model allowlist and then runs `docker compose up -d --build`. The LiteLLM image defaults to `litellm/litellm:latest`, and `up` does not pull a newer `latest` by itself: run `docker compose pull litellm` to update it, or pin a tested tag with `LITELLM_IMAGE` in `vllm-service/litellm/.env`. See the [AI API user manual](/guides/ai-api-user-manual#_5-changing-connections-restarting-and-rolling-back).

## Standalone desktop client

SkyLab Connect source, Windows builds and desktop CI live in [SkyLab-tw/SkyLab-Connect](https://github.com/SkyLab-tw/SkyLab-Connect). Platform downloads use `GET /api/v1/desktop-client/download`; the backend redirects to `DESKTOP_CLIENT_DOWNLOAD_URL`, whose default points to the new repository. An explicit `VITE_DESKTOP_CLIENT_DOWNLOAD_URL` overrides that endpoint; leave it empty to follow the backend setting, including when `VITE_API_URL` points to a separate API origin.

For existing deployments, update the previous release URL to `https://github.com/SkyLab-tw/SkyLab-Connect/releases/latest/download/SkyLab-Connect-Setup.exe` when redeploying. GitHub redirects preserve the previous download and update URLs. Client source is no longer built or searched for inside this platform repository.

The `/api/v1/desktop-client/auth/*` and `/api/v1/desktop-client/wireguard/*` endpoints remain platform APIs. A repository rename does not change the device-login or tunnel protocol.
