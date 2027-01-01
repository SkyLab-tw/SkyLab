# PVE Management

PVE Management connects SkyLab to your Proxmox VE hosts. The upper part lists the PVE connections, each one an entry point to a single host or a whole cluster with its own resource settings; the lower part lists the nodes synced from all connections, which the platform chooses from when it places a new machine. Sidebar: Admin Settings → PVE Management. Path: `/pve-connections`.

## Who can use it

Administrators only.

## Before you start

- A Proxmox VE account the platform can use for the API (for example `root@pam`) and its password.
- If you want the platform to verify the PVE certificate and it is signed by a private CA, the CA certificate in PEM format.
- The names of the pool and storages you want new machines to use on that cluster, and, if machines get static addresses, the gateway IP and subnet of the machine network.
- If you completed the first-time setup wizard, your first connection already exists here.

## Step by step

### Add a connection

1. Click **Add Connection** (in the page header, or in the empty state when there are no connections yet).
2. Under **Connection Settings**, fill in **Name**, **Host**, **Port** (8006 by default), **API User** and **Password**. Adjust **API Timeout (seconds)** if needed.
3. To verify the PVE certificate, tick **Verify SSL certificate** and paste the CA certificate into **CA Certificate PEM**.
4. Under **This Cluster's Resource Settings**, set **Pool Name** and **ISO Storage** and, optionally, **Backup Storage**, **Task Check Interval (seconds)**, **Gateway IP** and **Default Node**.
5. Keep **Enable this connection** ticked. Tick **Set as default connection** if this should become the default.
6. Click **Save Connection**.
7. Click **Sync** on the new row so its nodes and storages appear.

The first connection you add becomes the default connection automatically. Saving does not contact PVE and does not sync; use **Test** and **Sync** afterwards.

![Add a connection (numbers match the steps above)](/manual-shots/en/pve-connections/s01.webp)

### Test a connection

1. Click **Test** on the connection's row.
2. A notice reports whether the saved settings can reach PVE.

Test only uses the settings that are already saved and changes nothing. To check new values, save them first and then test.

![Test a connection (numbers match the steps above)](/manual-shots/en/pve-connections/s02.webp)

### Sync nodes and storages

1. Click **Sync** on the connection's row.
2. When it finishes, a notice shows how many nodes and storages were found, and the **Nodes** list below is refreshed.

Sync again after you add or remove nodes in the PVE cluster.

![Sync nodes and storages (numbers match the steps above)](/manual-shots/en/pve-connections/s03.webp)

### Edit a connection

1. Click the pencil icon (**Edit**) on the row.
2. Change the fields you need. Leave **Password** blank to keep the current password, and leave **CA Certificate PEM** blank to keep the stored certificate. When a CA certificate is configured, **Remove CA certificate** removes the stored certificate; unchecking **Verify SSL certificate** also clears the stored CA certificate. Changing **Host**, **Port** or **API User**, unticking **Verify SSL certificate**, or removing the CA certificate requires re-entering the **Password**.
3. Click **Save Connection**.

![Edit a connection (numbers match the steps above)](/manual-shots/en/pve-connections/s04.webp)

### Make a connection the default

1. Click **Edit** on the row.
2. Tick **Set as default connection** and click **Save Connection**.

Only one connection is the default; the previous default loses its **Default** tag.

![Make a connection the default (numbers match the steps above)](/manual-shots/en/pve-connections/s05.webp)

### Delete a connection

1. Click the trash icon (**Delete**) on the row.
2. Confirm in the **Delete PVE Connection** dialog. The connection's node and storage records are removed as well.

The deletion is refused when the platform finds machines still on that connection; delete or move those machines first. Machines in the [Recycle Bin](/manual/recycle-bin) count too; delete them forever there first. It is also refused for the default connection while other connections exist; make another connection the default first.

![Delete a connection (numbers match the steps above)](/manual-shots/en/pve-connections/s06.webp)

### Force-delete a connection whose PVE is gone

1. Click **Delete** on the row and confirm.
2. If PVE cannot be reached, the platform cannot check for remaining machines and offers **Force Delete PVE Connection** with the reason.
3. Click **Force Delete** only if you are sure that PVE has been retired for good.

Any SkyLab machines still on that PVE can no longer be managed from SkyLab afterwards. The forced deletion is recorded in the audit log.

![Force-delete a connection whose PVE is gone (numbers match the steps above)](/manual-shots/en/pve-connections/s07.webp)

### Enable or disable a node

1. In the **Nodes** list, use the switch on the node's row.
2. The change takes effect immediately.

A disabled node shows **Disabled** and "Not accepting new VMs (existing VMs unaffected)". Existing machines on it keep running.

![Enable or disable a node (numbers match the steps above)](/manual-shots/en/pve-connections/s08.webp)

### Edit a node's priority

1. Click the pencil icon (**Edit**) on the node's row.
2. In **Edit node `<name>`**, change **Priority**. **Host** and **Port** are written by sync from PVE and are read-only in the edit window; the port follows the parent connection's settings, so to change the port, edit the connection and sync again.
3. Click **Save**.

![Edit a node's priority (numbers match the steps above)](/manual-shots/en/pve-connections/s09.webp)

## Fields and options

| Field | Meaning | Notes |
| --- | --- | --- |
| Name | Label for the connection, e.g. "Server Room A" | Required, up to 255 characters |
| Host | Address of the PVE host or cluster entry | Required, up to 255 characters |
| Port | PVE API port | 1–65535, default 8006 |
| API User | PVE account used for the API | Required, e.g. `root@pam` |
| Password | Password of the API user | Required when adding; blank keeps it when editing |
| API Timeout (seconds) | How long to wait for a PVE API call | 1–300, default 30 |
| Verify SSL certificate | Verify the PVE certificate | Off by default |
| CA Certificate PEM | CA that signed the PVE certificate | Shown only when verification is ticked; must be a valid PEM certificate |
| Pool Name | PVE pool that machines from this connection go into | Default `SkyLab` |
| ISO Storage | Storage for ISO images | Default `local` |
| Backup Storage | Storage for machine backups | Optional; blank means backups are not offered on this cluster. Machines that cannot use snapshots fall back to backups as restore points. A dedicated storage is recommended rather than one shared with your scheduled backups |
| Task Check Interval (seconds) | How often the platform checks a PVE task it is waiting for | 1–60, default 2 |
| Gateway IP | Gateway address of this cluster | Optional. The platform only uses it to protect the gateway: a machine that reports this address as its IP cannot be opened to the outside by URL or public port |
| Default Node | Node used preferentially when none is specified | Optional |
| Enable this connection | Whether the connection is in use | Shown as **Enabled** or **Disabled** in the list. For what happens to its machines while it is disabled, see [Limits and behaviour to know](#limits-and-behaviour-to-know) |
| Set as default connection | Makes this the default connection | Only one default |
| Node Host / Port | Node address written by sync from PVE; read-only in the edit window | Only updated by sync; the port follows the parent connection's settings, so changing the connection's port takes effect only after syncing again. When an address changes, the sync result warns about it; if all node addresses are unreachable, the platform falls back to the connection's host, but features that need SSH to a node (those that run commands inside LXC containers, such as resetting a container password) still require the node address to be reachable |
| Node Priority | Tie-breaker between nodes | A whole number from 1 to 10; lower wins; only used when placement scores are close; default 5 |

Each connection row shows the name (with a **Default** tag for the default connection), `host:port · API user`, the **Enabled** or **Disabled** state and the number of synced nodes. Each node row shows the node name (with a **Primary Node** tag where applicable), `host:port · Priority`, and **Online** or **Offline**.

## Limits and behaviour to know

- The pool, ISO and backup storage, gateway IP and default node apply only to machines created through that connection, so each cluster can use different values. Cross-cluster placement and scheduling parameters are on [Resource Scheduling](/manual/scheduler).
- **Online** and **Offline** show the result of the platform's most recent connection to the node (a sync, or opening an API connection to that cluster), not a live check.
- While a row is testing, syncing or deleting, its buttons are disabled.
- For live node usage, trends and alerts, open [Resource Monitoring](/manual/monitoring); this page does not show them.
- Which storages machine disks may use, along with storage speed tiers, priorities and enabling individual storages, is managed on [Storage](/manual/storage); the machine subnet is set on [IP Management](/manual/ip-management).
- When you disable a connection, or change its **Pool Name** so that its existing machines are no longer in the pool, the platform does not treat those machines as deleted: it neither clears their records nor creates them again. It can't operate them either, so scheduled boots and shutdowns, shutdown at expiry and reclaiming the machines of archived classes wait until the connection is enabled again or the pool name matches again.
- Delete a connection that you have disabled and that can never be reached again (see [Force-delete a connection whose PVE is gone](#force-delete-a-connection-whose-pve-is-gone)). As long as it exists, the platform can't be sure that a machine missing from PVE is really gone, whichever connection the machine was on, so its records are not cleaned up automatically.

## Related

- [Resource Scheduling](/manual/scheduler) — placement and overcommit settings shared by all connections
- [Storage](/manual/storage) — per-storage settings after a sync
- [IP Management](/manual/ip-management) — address allocation in the machine network
- [Resource Monitoring](/manual/monitoring) — live node metrics
- [Deployment guide](/guides/deployment) — preparing the server and secrets that encrypt stored PVE passwords
