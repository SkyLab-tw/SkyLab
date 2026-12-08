# Desktop WireGuard Architecture and Deployment

SkyLab Connect uses WireGuard to build an encrypted L3 network from the desktop client to the Gateway VM. Once the desktop client has been authorized, it connects directly to the VM's real address and service port.

The desktop client is developed in its own repository and released at [SkyLab-tw/SkyLab-Connect](https://github.com/SkyLab-tw/SkyLab-Connect); this repository holds the backend API it calls (`/api/v1/desktop-client/...`) and the gateway side described below.

## Connection flow

1. The Desktop Client generates an X25519 key pair locally; the private key is stored only in encrypted form via Electron `safeStorage`.
2. The Client calls `POST /api/v1/desktop-client/wireguard/connect` with its login token, sending only the device ID and the public key.
3. The Backend uses the existing `resources/my` authorization logic to determine which running VMs the user is currently allowed to control.
4. The Backend adds the WireGuard peer through the Gateway's existing SSH management channel and installs a time-limited nftables ACL.
5. The Client installs a short-lived WireGuard tunnel whose routes cover only the VM subnet; SSH/RDP connect directly to `VM_IP:22` or `VM_IP:3389`.
6. When the user disconnects or logs out, the Client removes the local tunnel and the Backend removes the peer and the ACL at the same time.

The ACL tuple is `client_tunnel_ip . vm_ip . tcp_port`. LXC containers get SSH only; QEMU VMs get SSH and RDP. ACLs expire after eight hours by default, so the Gateway stops forwarding the traffic on its own even if it never receives the disconnect request.

## Gateway VM

Installer defaults (each one can be overridden with the environment variable of the same name at the top of `gateway/install.sh`; the one-click install on the "Install services" tab of the "Gateway VM" page fills them in from the detected interfaces and the backend's `WIREGUARD_*` settings):

- WireGuard interface: `wg0` / `10.250.0.1/16` (`WG_INTERFACE`, `WG_ADDRESS`)
- UDP listen port: `51821` (`WG_LISTEN_PORT`; `51820` is left to NetBird), received on `eth0` (`WG_INGRESS_INTERFACE`)
- VM network: `10.10.0.0/16`, sent out via `eth1` (`WG_VM_SUBNET`, `WG_VM_INTERFACE`)
- SNAT address: `10.10.0.2`, which must already be configured on `eth1` (`WG_SNAT_ADDRESS`)
- nftables table: `inet skylab_wg`
- systemd units: `wg-quick@wg0`, `skylab-wg-firewall.service`

The Gateway must run Debian 13 (trixie); the installer refuses any other system (including Debian 12, whose nftables is too old for `nft destroy table`) before changing anything. On a new Gateway, first confirm that the interfaces, addresses and UDP port do not conflict with anything, then run the installer from the "Install services" tab, or as root on the Gateway:

```bash
sudo ./gateway/install.sh
```

This is the only installation entry point for the Gateway. It installs nginx (port forwarding and domain reverse proxy), WireGuard, the nftables ACL and SNAT, and the Prometheus exporters; the HTTPS certificate is supplied by the administrator. The installer first backs up the network, firewall and service configuration to `/root/skylab-backups/`; it does not remove an existing NetBird installation and does not wipe the whole UFW ruleset. If `/etc/wireguard/wg0.conf` is not a file managed by SkyLab, the installer refuses to overwrite it.

The firewall or NAT upstream of the Gateway must also forward external UDP `51821` to the Gateway. If the Client and the Gateway are on the same routable network, the Gateway's internal address can be used directly.

A Gateway installed by an older version still uses the `campus_cloud_wg` rule table. Deploy the new Backend first (it can still operate the old rules), then reinstall from the "Install services" tab. The installer keeps the WireGuard keys, creates `skylab_wg` and `skylab-wg-firewall.service`, removes the old unit and table, and updates its UFW rules under both the old and the new names; do not rename the service or the table by hand. Reinstalling rebuilds the dynamic ACLs, so wait for the Backend to replay the authorizations or have the app reconnect. In UFW, the IPv4 and `(v6)` rows, and the SSH ACLs for different VM IPs, are separate rules, not duplicates.

## Backend configuration

```dotenv
WIREGUARD_ENDPOINT_HOST=vpn.example.edu      # DNS name or public IP the clients can reach
WIREGUARD_ENDPOINT_PORT=51821
WIREGUARD_INTERFACE=wg0
WIREGUARD_CLIENT_SUBNET=10.250.0.0/16
WIREGUARD_VM_SUBNET=10.10.0.0/16
WIREGUARD_KEEPALIVE_SECONDS=25
WIREGUARD_SESSION_TTL_SECONDS=28800
```

Apart from `WIREGUARD_ENDPOINT_HOST` these are the defaults; the reconciler settings (`WIREGUARD_RECONCILE_*`, `WIREGUARD_REVOKED_RETENTION_DAYS`, `WIREGUARD_ALLOW_INACTIVE_PEER_TRANSFER`) are listed in the [environment variable reference](/operations/environment).

`WIREGUARD_VM_SUBNET` is only a fallback for before IP management is configured. After that, the platform subnet from IP management is the source of truth for desktop routes, connection targets, Gateway ACLs and the SNAT installation.

In production, `WIREGUARD_ENDPOINT_HOST` should be a DNS name or public IP that the Client can reach. When it is empty, clients are given the Gateway address from the "Gateway VM" connection settings, which is the SSH management address and often not reachable from outside.

## Desktop Client

- **Windows (`x64`)**: Uses the tunnel service of the official WireGuard for Windows. The official Setup EXE bundles the official MSI, verified by SHA-256 and Authenticode, and installs it together with SkyLab Connect; if the portable EXE detects that WireGuard is not installed on the system, it prompts for UAC on the first connection and installs the same MSI. Students therefore do not need to download WireGuard separately beforehand.
- **macOS (Universal: `Intel x64` + `Apple Silicon arm64`)**: Bundles Universal builds of `wireguard-go`, `wg`, and the root-owned `skylab-wg-helper`. On the first connection, macOS prompts once for administrator authorization (Touch ID or password) to install the helper under `/Library/Application Support/SkyLabConnect/wireguard/` (`root:wheel`) and configure passwordless execution for subsequent tunnel start, stop, and exit cleanup operations.

WireGuard is a shared system networking component, so uninstalling SkyLab Connect does not remove WireGuard on Windows, to avoid breaking tunnels used by other applications. The third-party license notices ship alongside in the app resources at `wireguard/THIRD_PARTY_NOTICES.txt`.

The Client never sends its private key to the Backend (encrypted at rest via Electron `safeStorage` using macOS Keychain or Windows DPAPI), and it deletes the temporary plaintext configuration file immediately after generating the tunnel configuration.

## Manual config file (without the app)

Users who would rather not install SkyLab Connect can click **WireGuard Config** on the My Resources page and get a config file (`skylab-manual.conf`) to import into the official WireGuard. It runs on the same control plane: the same peer table, the same Gateway peer and time-limited ACLs, the same reconciler. The only difference is that the user comes back to the web page to activate it; no app renews it in the background. The user manual covers how to use it on [My Resources](/manual/my-resources).

| Action | API | Result |
| --- | --- | --- |
| Read the status | `GET /api/v1/wireguard/manual-config` | Whether a config exists, whether it is active, when it expires, and the machines reachable now |
| Generate or regenerate | `PUT /api/v1/wireguard/manual-config` | Sends only the public key; registers the peer, opens a lease and returns what the config file needs: the Gateway public key, the endpoint, the tunnel address and the routes |
| Activate or extend | `POST /api/v1/wireguard/manual-config/activate` | Opens a new lease with the registered public key; `config_outdated` says whether the downloaded file was written with older connection settings |
| Disconnect | `POST /api/v1/wireguard/manual-config/deactivate` | Removes the Gateway peer and ACLs immediately and keeps the registration |
| Remove | `DELETE /api/v1/wireguard/manual-config` | Removes the Gateway peer and ACLs first, and retires the registration only after that succeeds |

The design decisions behind it:

- **One per user.** The manual config takes the fixed `device_id = "manual"` in `wireguard_peers`, and the unique constraint on `(user_id, device_id)` guarantees one row per account, so no extra table or column is needed. A `device_id` sent by the app is at least 8 characters long and cannot collide with it. Each device running the app still has its own key and tunnel address, so several of them can connect at once, unaffected by the manual config. When the same config file is activated on two computers at once, both use the same key and the Gateway sends packets only to the one that completed a handshake last.
- **Same lease length, activated from the web page.** The lease is the same `WIREGUARD_SESSION_TTL_SECONDS` (eight hours by default). When it expires the reconciler removes the Gateway peer and ACLs; the user returns to the web page and clicks **Activate Connection**, which reopens access with the original key and tunnel address, so the config file never has to be downloaded again. The `refresh` call used by the app refuses a lease that has already expired, which is why the manual config has its own `activate`.
- **The tunnel address is kept for good.** A revoked peer is normally purged after `WIREGUARD_REVOKED_RETENTION_DAYS` days and its tunnel address is released; the manual config's row is never purged, because the address is already written in the file the user downloaded. Only regenerating (a new public key, the same address) or removing changes it.
- **Removing retires the row instead of deleting it.** Gateway ACLs are keyed by the tunnel address, and an ACL the database no longer knows about (an activation racing the removal, or a Gateway that was unreachable when a lease expired) would pass to whoever gets the address next. So once the Gateway peer is gone, the row becomes inactive and revoked, and its `device_id` changes to `manual/removed/` followed by a random string. That frees the one-per-user slot, so the user can generate a new config (with a new address) right away, while the old row is handled like any revoked app device: after `WIREGUARD_REVOKED_RETENTION_DAYS` the reconciler removes the peer from the Gateway once more and only then deletes the row and releases the address. Until then its public key cannot be registered again by anyone.
- **A config exists only once its key has opened a lease.** The browser keeps the private key only when generating succeeds, so a key whose first lease failed on the Gateway does not count: the status reports no config, and the user generates again (same row and address, new key). The lease writes the new key together with `last_connected_at`, which is how a registered key that never opened a lease is recognized. When regenerating fails, the previous key stays registered and its file still works after **Activate Connection**.
- **Outdated files are detected.** When the file is issued, `wireguard_peers.config_fingerprint` stores a SHA-256 of what it holds: the tunnel address, the Gateway public key, the endpoint, `AllowedIPs` and `PersistentKeepalive`. Every activation computes it again from the current settings, and when it differs (an administrator changed the endpoint or the VM subnet, or the Gateway was rebuilt with a new key) the response carries `config_outdated: true` and the dialog asks the user to generate a new file; the activation itself still goes through. The Gateway public key is read from the Gateway during the activation, so the status call cannot tell. Files issued before the fingerprint was recorded are never flagged.
- **No transfer between accounts.** `WIREGUARD_ALLOW_INACTIVE_PEER_TRANSFER` exists for one computer whose app signs in with another account. Every manual config shares the same `device_id`, so it never applies to them: a public key that belongs to another account's manual config, or to a removed one, is refused with a conflict.
- **The private key never leaves the browser.** The key pair is generated with the browser's WebCrypto (X25519) and the Backend receives only the public key. The config file is assembled in the browser and saved straight to disk, which is why it can be downloaded only at the moment it is generated. When the browser does not support X25519, or the site is not opened over https (there is no `crypto.subtle` then), the user pastes their own public key instead and the page lists the settings without a `PrivateKey` line.

`AllowedIPs` in the config file is only the VM subnet; what is actually let through is still decided by the Gateway ACLs: port `22` on the machines the user can currently control that are running, plus `3389` on QEMU VMs. After a machine starts or stops, the reconciler updates the ACLs on its next pass (every 60 seconds by default).

## Verification

Gateway health check:

```bash
systemctl is-active wg-quick@wg0 skylab-wg-firewall.service
wg show wg0
nft list set inet skylab_wg allowed_tcp
```

After connecting you should see one peer plus the time-limited ACLs that belong only to that user's VMs. After disconnecting, the peer and its ACLs should disappear immediately. When testing from the Client, connect directly to the VM IP.
