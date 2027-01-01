# Resource Detail

The detail page gathers everything about one machine: its status and login details, its screen (terminal or remote desktop), live and historical usage, spec changes, snapshots or backups, the operation history, and advanced settings such as lifecycle, firewall, boot options, login credentials and sharing. Open it by clicking a machine's row on My Resources. Path: `/my-resources/<vmid>`.

## Who can use it

Anyone who can see the machine on [My Resources](/manual/my-resources). What you see depends on your relation to the machine (shown as **Your access** on the Overview tab):

| Your access | Tabs you see | What you can change |
| --- | --- | --- |
| **Owner** (your personal machine) | All tabs | Everything described on this page |
| **Shared with you** | **Overview**, **Screen**, **Monitoring**, **Advanced Settings** | Nothing; a notice says you can start, stop and use the console but not change settings. Credentials are not shown, and Advanced Settings shows only the lifecycle |
| **Class member** (your class machine) | All tabs | Settings managed by the teacher are read-only or hidden; specs are fixed and the expiry cannot be extended |
| **Class teacher** | All tabs | Manages the students' class machines |
| **Administrator** | All tabs | Applies spec changes, adds or removes GPUs, and adjusts the expiry date directly instead of requesting them. Administrators usually open this page from [Resource Management](/manual/resource-management), at `/resource-mgmt/<vmid>` |

The VMID is shown only to teachers and administrators.

## Before you start

- Power actions (start, shut down, reboot) and deletion are on the [My Resources](/manual/my-resources) list. The only one on this page is **Start** on the **Screen** tab when the machine is off. The console is in both places: a button on the list, and the **Screen** tab here. A machine suspended for suspected mining can't be started, rebooted or reset until an administrator has reviewed it; see [Limits and behaviour to know](#limits-and-behaviour-to-know).
- Many actions run in the background. Their progress is visible on the [Background Jobs](/manual/jobs) page.

## Step by step

### Move between tabs

1. Use the tab bar under the title: **Overview**, **Screen**, **Monitoring**, **Specifications**, **Snapshots** or **Backups**, **Audit Log**, **Advanced Settings**. Tabs that do not fit are folded into **More** at the end of the bar. The address keeps the tab you are on, so reloading the page or opening it in another browser tab returns to the same tab.
2. Some tabs place their buttons (time range, **Create Snapshot**, **Create Backup**) at the right end of the tab bar, or on a row under it when the tab bar has no room left.
3. **Back to list** at the top right returns to My Resources.

![Move between tabs (numbers match the steps above)](/manual-shots/en/resource-detail/s01.webp)

### Read the Overview

1. The top card shows the machine's name, type, node, source badge, status (**Running**, **Stopped** or **Paused**) and the expiry: the date and how many days are left (red within 7 days), **Expires today**, **Expired `<n>` days ago**, or **No expiry**. A machine whose deadline comes from an approved time window shows **Available until `<date>`** instead, with **Not started** or **Ended** when it is outside the window.
2. Under it, chips show the IP address (click to copy), public URLs, the operating system and the environment type.
3. Four metric cards show **CPU**, memory, disk and **Uptime**. While the machine runs they show live usage, refreshed every 10 seconds; when it is stopped they show the allocated size.
4. **User Manual** appears when the machine was cloned from a template with attached documents. Click **Download** on a file.
5. **Environment Information** lists the node, environment type, operating system, expiry date, **Time window**, **Auto shutdown** (with the reason), **Idle since**, **Scheduled deletion** and **Your access**.
6. **Connection & Credentials** lists the IP address and public URLs (each with **Copy**) and, for everyone except shared users, the login details below.

![Read the Overview (numbers match the steps above)](/manual-shots/en/resource-detail/s02.webp)

### Find the login username and password

In **Connection & Credentials** on the Overview tab:

1. **Username** is the account to sign in with. Click **Copy** to copy it. If it says **Set by the template**, the account comes from the template (Admin for Windows templates; for other templates ask the template's creator).
2. **Password** depends on who set it:
   - A password the platform generated (for example after a reset where you let the system choose) is masked. Click **Show** to reveal it and **Copy** to copy it.
   - **Set by you**: you chose the password yourself. The platform keeps only a hash, so it can never show it. If you forget it, reset it under **Advanced Settings › Login credentials**.
   - **Takes effect after first boot** / **Shown after first boot**: the password is written to the machine the first time it boots.
   - **Template password**: the machine uses the password built into its template; ask your instructor or the template's creator.
   - **Not on record**: the platform has no password for this machine; reset it if you need one.
3. **Public Key** (click **Expand** to see it whole) and **Private Key** (masked; **Show**, **Download**, **Copy**) are the platform key pair for SSH, when the machine has one.

![Find the login username and password (numbers match the steps above)](/manual-shots/en/resource-detail/s03.webp)

### Watch usage on the Monitoring tab

1. Choose a time range next to the tab bar: **Last 1 Hour**, **Last 1 Day**, **Last 1 Week**, **Last 1 Month** or **Last 1 Year**.
2. The cards at the top show **CPU Usage**, memory, disk and network.
3. Under **Historical Data**, switch the chart between **CPU**, memory and network (download and upload).

![Watch usage on the Monitoring tab (numbers match the steps above)](/manual-shots/en/resource-detail/s04.webp)

### Request a spec change

1. Open **Specifications**. The card shows the current CPU cores, memory and disk, each with a slider and a number box; a marker on each slider shows the current value.
2. Move the sliders or type values. Below each slider you see the change compared with the current value.
3. Fill in **Reason for Request** (at least 10 characters).
4. Click **Submit Request**. A notice "Spec change request · In Review" appears and the form locks until the request is finished or cancelled.
5. An administrator reviews it on [Request Review](/manual/request-review).
6. When the notice turns to "Approved · Ready to Apply", click **Apply New Specs** and confirm **Shut down and apply**. A running VM is shut down, reconfigured and started again (about 1–3 minutes). Container CPU and memory changes apply live without a restart. Save your work inside the machine first.
7. While the change is being applied the notice reads **Applying** and updates by itself.

If the apply fails, the notice shows the reason and an **Apply Again** button. If it is interrupted by a service restart, the notice shows the reason, but **Apply Again** does not appear until the protection period ends (about 30 minutes, longer for a GPU change that has to move the machine); wait for the protection period to end, then the button appears. **Cancel Request** withdraws a request that is pending, ready, or failed. You can also apply or cancel from [My Requests](/manual/my-requests). While the machine is suspended for suspected mining, clicking **Apply New Specs** is refused; the request is kept, and you can apply it once an administrator has cleared the machine (see [Limits and behaviour to know](#limits-and-behaviour-to-know)).

Administrators see **Apply Changes** instead: the change is applied at once without a request (a running VM needs a reboot before CPU and memory changes take effect).

GPUs are requested separately, on the **GPU** card under this form; see "Request or change GPUs" below.

![Request a spec change (numbers match the steps above)](/manual-shots/en/resource-detail/s05.webp)

### Take and restore snapshots

The **Snapshots** tab appears only when the storage holding the machine's disks supports snapshots.

1. Click **Create Snapshot**. Enter a **Name** (required; 2 to 40 characters, starting with an English letter and using only English letters, digits, underscores and hyphens) and an optional **Description**, then click **Create**.
2. To go back to a snapshot, click **Restore** on its row and confirm. Changes made after that snapshot are lost.
3. To remove one, click **Delete** and confirm. This cannot be undone.

Badges on the list:

- **Protected**: the initial snapshot `skylab-init`, used by one-click reset. Only an administrator can delete it.
- **Evidence**: a snapshot taken automatically when suspected mining was detected. Only an administrator can delete it, and it does not count toward your snapshot limit.

If the machine's GPUs have been changed through the platform, restoring a snapshot does not bring back the GPUs it had then: they are put back as they were after the latest GPU change. When that is not possible the restore still finishes, and a warning says so: "The machine is running, so its GPUs were not reattached" (a snapshot that includes the machine's memory leaves it running, and its GPUs are not touched), or "The machine was restored, but its GPUs were not reattached" with the reason.

While the machine is suspended for suspected mining, restoring a snapshot is refused; see [Limits and behaviour to know](#limits-and-behaviour-to-know).

![Take and restore snapshots (numbers match the steps above)](/manual-shots/en/resource-detail/s06.webp)

### Reset the machine to its initial state

1. On the **Snapshots** tab, click **One-Click Reset** next to the tab bar.
2. Confirm **Reset**. The machine is restored to the initial snapshot and rebooted; every change since then is lost. The reset runs in the background.

**One-Click Reset** is disabled when the machine has no initial snapshot. Teachers and administrators can create one with **Create Initial Snapshot**. While the machine is suspended for suspected mining, the reset is refused; see [Limits and behaviour to know](#limits-and-behaviour-to-know).

If the machine's GPUs have been changed through the platform, the reset puts them back as they were after the latest GPU change before the machine starts. If that fails, the reset still completes, but its completion notification is a warning that gives the reason; the machine may have no GPU until it is fixed.

![Reset the machine to its initial state (numbers match the steps above)](/manual-shots/en/resource-detail/s07.webp)

### Back up and restore (when snapshots are not available)

When the machine's storage cannot take snapshots and the cluster has a backup storage configured, a **Backups** tab replaces **Snapshots**.

1. Click **Create Backup**, add an optional **Description** (up to 120 characters), and click **Create**. A backup saves the machine's whole disk contents and takes a few minutes. A container is shut down during its backup and started again afterwards.
2. To restore, click **Restore** on a backup and confirm. The machine is shut down and fully restored to that point; all later changes are lost, and the machine is unavailable for a few minutes.
3. To remove a backup, click **Delete** and confirm. The backup moves to the [Recycle Bin](/manual/recycle-bin) and a message reads "Backup moved to the Recycle Bin"; you can restore it within 30 days, after which it is deleted permanently.

While a backup or restore runs, a notice says so and the buttons are disabled; the list refreshes when it finishes. **Create Backup** is disabled once you reach your backup limit ("Backup limit (`<n>`) reached; delete an old backup first").

Restoring a backup treats GPUs the same way as a reset: if the machine's GPUs have been changed through the platform, they are put back as they were after the latest GPU change, and if that fails the restore still completes with a warning notification that gives the reason.

A backup also contains the machine's old firewall settings. Before restoring, the platform records the machine's current firewall rules, and before the machine starts it puts those rules back: rules the backup brings back that you have since removed are deleted, rules you added since the backup are restored, and the order is kept. It then removes any connection rules that point to machines that have since been deleted, makes sure that the firewall is on and still blocks inbound traffic by default, and re-applies the current blocked subnets and platform SSH rules. If part of this fails, the restore still completes, but the completion notification is a warning, and [Background Jobs](/manual/jobs) shows it too. Common such warnings include:

- **Old firewall rules were not fully removed**: a rule may still let in an address that a deleted machine used. You don't need to do anything; the platform cleans up again later.
- **Some rules point to machines that could not be confirmed to still exist**: these rules are kept for now. You don't need to do anything; the platform checks them again later.
- **The default firewall protection could not be confirmed**: it is checked again the next time you start the machine from the platform. To have it checked sooner, shut the machine down and start it again (a reboot does not run the check).
- **The current firewall rules could not be read before the restore**: the rules from the backup were not replaced with the pre-restore rules. Check the Firewall tab to see whether the rules are still the pre-restore ones, and do not assume that rules you removed are gone or that rules you added since the backup are still there until you have checked.
- **The firewall rules were not fully restored to their pre-restore state**: some rules may not have been deleted or restored. Check the rules and their order on the Firewall tab.
- **The blocked-subnet, platform SSH, or Gateway rules were not applied**: the current blocked-subnet, platform SSH, or Gateway full-access rules may not have all been applied to the machine. Check the relevant rules on the Firewall tab; blocked subnets are set by administrators, so contact an administrator if you are unsure.
- **The inbound rules for published services were not restored**: the published-service records are still there, but the inbound firewall rules may not have been restored, so the address may not be reachable. Check the inbound rules on the Firewall tab.
- **The login password or platform key was not written back to the machine**: reset the login password and platform key and try again; for a container restored while shut down, if queueing the password for the next start failed, reset the login password after starting it.

While the machine is suspended for suspected mining, restoring a backup is refused; see [Limits and behaviour to know](#limits-and-behaviour-to-know). Even if the machine is still running, only an administrator can restore a backup while it has an open mining incident, because a restore erases the evidence snapshot.

A backup in the Recycle Bin keeps its file on PVE and still counts toward this machine's backup limit; it just isn't listed and can't be used to restore. So **Create Backup** can be refused even though the list shows fewer backups than the limit; the message then says how many are in the Recycle Bin. Delete them forever in the Recycle Bin before creating a new one.

![Back up and restore (when snapshots are not available) (numbers match the steps above)](/manual-shots/en/resource-detail/s08.webp)

### Review the Audit Log

1. Open **Audit Log**. The number on the tab is the total count of records for this machine.
2. The table lists the latest 100 records with **Time**, **Operator** (**System** for automatic actions), **Action** and **Details**: power actions, spec changes, GPU changes (**GPUs changed**) and moves to another node (**Moved to another node**), snapshots and backups, firewall changes, credential updates, sharing and transfers, and more.

![Review the Audit Log (numbers match the steps above)](/manual-shots/en/resource-detail/s09.webp)

### Request an expiry extension

1. Open **Advanced Settings**. The **Lifecycle** card shows **Expiry date**, **Auto stop** (with the reason), **Idle detection** (only while running) and **Scheduled deletion**.
2. Click **Request extension**.
3. Pick a **New expiry date** (later than the current one, at most one year from today) and write a **Reason** (at least 10 characters).
4. Click **Submit request**. The card shows "Extension request under review" with **Withdraw request**.
5. When an administrator approves it, the expiry date and the approved time window of your request are both extended at once; no further action is needed.

The button appears only when the machine has an expiry date or a time window, and not for class machines. On a machine with GPUs, the extension is refused only when someone else's approved GPU request, not started yet, needs one of its GPUs in the added period and there is no remaining slot for that GPU in that period; if there is still a slot available, the extension is allowed. The message says from which day. The check looks at every GPU actually attached to the machine on PVE, including ones added later through a GPU change, and runs again when an administrator approves the request.

A machine restored from the [Recycle Bin](/manual/recycle-bin#restore-an-item) that has expired, or that would have been deleted soon, shows a time in the future under **Scheduled deletion**, with "The machine will be permanently deleted after this time; to keep it, request an extension before then". Once the extension is approved, the scheduled deletion is cleared. A machine that is already in the deletion queue shows "Queued for deletion; data cannot be recovered" instead.

Teachers get one more option in this dialog, **Change to no expiry**: tick it and there is no date to pick, because the request is to remove the expiry date altogether. It is still reviewed by an administrator; while it is pending the card reads "Requested to change the expiry date from … to no expiry; waiting for an administrator to review." Once approved, the machine no longer has an expiry date and is not stopped for expiring. Students do not have this option.

Administrators see **Adjust expiry date** on this card instead of **Request extension**: they change the date, or change the machine to no expiry, directly and without a review. See "Adjust a machine's expiry date" in [Resource Management](/manual/resource-management).

![Request an expiry extension (numbers match the steps above)](/manual-shots/en/resource-detail/s10.webp)

### Manage the machine's firewall

1. In **Advanced Settings**, the **Firewall** card shows whether the firewall is on, the default policy (for example "Default: inbound block, outbound allow"), the machine's public URLs, a small topology map and the rule table.
2. Each rule shows **Direction** (**Inbound** / **Outbound**), **Protocol**, **Port**, **Source / Destination**, **Action** and **Note**.
3. Click **Add rule** to open the connection dialog. Choose **Expose a service** (by URL, external port or firewall only), **Let a machine reach the internet**, **Connect two machines**, or **Write a rule myself** (a raw Proxmox rule; this one is preselected).
4. On your own rules, use the **Enabled** switch to turn a rule off or on, or the delete icon to remove it.

Rules marked **Managed by a connection** (lock icon) are created by connections and cannot be edited here; change them through the connection. See [Firewall](/manual/firewall) for the full rules model.

![Manage the machine's firewall (numbers match the steps above)](/manual-shots/en/resource-detail/s11.webp)

### Change boot options (VMs only)

1. In **Advanced Settings › Boot options**, the **Boot order** list shows the devices the VM boots from. Drag them, or use the up/down arrows, to reorder; remove a device or add one from the chips below.
2. Click **Save boot order**. It takes effect on the next boot; removing everything falls back to the Proxmox default.
3. Under **ISO image**, pick an image from **Select an ISO…** and click **Mount**. To boot from it, move the CD-ROM slot to the top of the boot order and reboot.
4. Click **Eject** and confirm to remove the disc.

After a host restart, only machines that were running are started again automatically; this needs no setting.

![Change boot options (VMs only) (numbers match the steps above)](/manual-shots/en/resource-detail/s12.webp)

### Reset the login password

1. In **Advanced Settings › Login credentials**, click **Reset password**.
2. Choose **Generate** to let the system create a password, or **Set my own** and type a **New password** (at least 8 characters, no spaces; Windows machines also show the Windows rules). The rules are ticked off as you type.
3. Click **Generate password** or **Set password**. When the VM is running, the dialog warns that it reboots automatically to apply the password; save your work first.
4. The new password appears in the card with **Copy**; click **Got it** once you have noted it. A system-generated password stays visible on the Overview tab; a password you chose is not kept and cannot be shown again.

Containers must be running to change credentials ("start it first").

![Reset the login password (numbers match the steps above)](/manual-shots/en/resource-detail/s13.webp)

### Manage SSH keys

1. **Regenerate key** (in the same card) creates a new platform key pair. On containers the old private key stops working immediately. On VMs the platform tries to remove the old key from the machine through the guest agent; if cleanup does not succeed, the old private key can still sign in and must be deleted by hand, and the new key takes effect only after a reboot. The new private key appears in the card with **Copy** and **Download**; keep a copy. It can also be found on the Overview tab later.
2. Under **Authorized public keys**, paste your own public key (ssh-ed25519 or ssh-rsa) and click **Add key**.
3. To remove a key, click its delete icon and confirm. The **Platform key** cannot be removed here.

On VMs, credentials are applied through cloud-init: key changes take effect after a reboot.

![Manage SSH keys (numbers match the steps above)](/manual-shots/en/resource-detail/s14.webp)

### Share the machine or transfer ownership

1. In **Advanced Settings › Sharing and transfer**, type the other person's sign-in email and click **Share**. People you share with can only power the machine on and off, use the console and view monitoring.
2. To stop sharing, click **Revoke** next to the person and confirm.
3. To hand the machine over, click **Transfer**. Enter the **New owner's sign-in email**, optionally tick **Keep my start/stop access after the transfer**, type the machine name to confirm, and click **Transfer ownership**. You lose all configuration rights and return to the list.

Class machines cannot be shared or transferred. The new owner's quota must have room for the machine.

![Share the machine or transfer ownership (numbers match the steps above)](/manual-shots/en/resource-detail/s15.webp)

### Use the machine's screen

1. Open the **Screen** tab. A VM shows its remote desktop and a container its terminal: the same screen the **Enter** button on My Resources opens, placed in the page instead of a window.
2. The bar above the screen shows the machine's name, the connection status and the screen's own buttons: **Ctrl+Alt+Del** and **Paste text** for a VM, **Clear screen** and **Reset terminal** for a terminal, and the fullscreen icon. When it is too narrow, the buttons other than fullscreen move into **More actions** (⋮). If the screen can't connect or the connection drops, it offers **Reconnect**.
3. Click inside the screen to give it the keyboard, then work as usual.
4. When the machine cannot be used, the tab says why instead of connecting: it is not running, it is still starting, or it is outside its approved time window. When the machine is off you can click **Start** right there; the screen appears by itself once the machine is running.

The tab has its own address (`?tab=screen`), so you can reload it, or open it in another browser tab to see two machines side by side. Leaving the tab disconnects. A container's terminal is kept for a while (15 minutes by default), so coming back brings its screen back.

![Use the machine's screen (numbers match the steps above)](/manual-shots/en/resource-detail/s16.webp)

### Request or change GPUs

Only VMs can have GPUs; a container has no GPU card. You can ask for a GPU on any VM, even one made from a template that does not need a GPU.

1. Open **Specifications**. Under the CPU, memory and disk card, the **GPU** card shows what the machine has now, for example "Current: NVIDIA RTX A4000", or "No GPU at the moment".
2. Choose a GPU under **Select GPU**. Each entry shows the model, its memory and how many are free ("[available/total available]"). Only GPUs in the machine's own PVE cluster are listed, and those you can't have right now are greyed out, for example when there is no free slot or the machine cannot be moved to the GPU's node. If the machine already has a GPU, **No GPU** asks for it to be removed. When the GPU offers several sizes, also pick a **vGPU Profile**; the smallest one that can be created is chosen for you.
3. If the GPU is on another node, a note under the list says so: when the change is applied, the machine shuts down, moves to that node and starts again, and the larger the disk, the longer the move takes.
4. Fill in **Reason for Request** (at least 10 characters) and click **Submit Request**. The notice "Spec change request · In Review" appears with the change, for example "GPU: NVIDIA RTX A4000 → NVIDIA GeForce RTX 4090; move to pve-03", and the whole tab locks until the request is finished or cancelled.
5. An administrator reviews it on [Request Review](/manual/request-review). When the notice turns to "Approved · Ready to Apply", click **Apply New Specs** and confirm **Shut down and apply**. Save your work inside the machine first.
6. While the change is being applied the notice reads **Applying** and updates by itself. The machine is shut down if it is running, the GPU it no longer needs is removed, the machine moves to the new node if it has to, the new GPU is attached, and the machine starts again if it was running before.

The machine needs the matching GPU driver to use the GPU. If the driver is not installed, install it inside the machine yourself.

A GPU change is a request of its own: it can't be combined with a CPU, memory, disk or expiry change, and a machine has only one open request at a time. You can ask for one GPU per machine. A machine with two or more GPUs is managed by an administrator: the card only lists them, with "Multiple GPUs are managed by an administrator".

Once approved, the request holds the GPU's slot for you and, when the machine has to move, room for it on the new node. The reservation does not expire: it lasts until you apply the change or the request is cancelled. While the machine is suspended for suspected mining, clicking **Apply New Specs** is refused, as with a spec change; see [Limits and behaviour to know](#limits-and-behaviour-to-know).

The machine is moved only when a GPU change is applied, and only between nodes of the same PVE cluster. It is moved while shut down, together with its disks, so a large disk takes longer; the platform waits for the move for two hours by default (set by `GPU_MIGRATE_TIMEOUT_SECONDS`). A move that takes longer counts as a failed apply, but the move task on PVE is not cancelled: the message says it is still running in PVE and to check again later, and once it finishes the machine may be on the new node. The GPUs taken off for the move stay off in that case; once the move has finished, click **Apply Again**: a machine already on the new node is not moved again, and only the missing GPU is attached. Snapshots and backups are never deleted to make a move possible. A machine that cannot be moved can't get a GPU on another node; the check is made when you choose, again when the request is approved and again when it is applied, and the message gives the reasons:

- The machine has passthrough devices configured outside the platform.
- It has an open mining incident.
- A deletion, reset, backup or restore is in progress.
- Its backups are stored locally on the node and would no longer be readable after the move.
- It has backups, and the new node has no storage with the same name for its disks, so those backups could no longer be restored after the move.
- The new node does not have enough CPU or memory for the machine, or has no storage with enough room for its disks.
- PVE does not allow the move; PVE's own reason is shown.

When the settings of some machines on a node cannot be read at the moment, the platform cannot tell how many GPUs that node still has free, so for now it counts the node as having no free slots: any GPU change that leaves the machine with a GPU on that node, including removing one of several, is refused with a message saying so, and you can try again later. Removing all GPUs is not affected.

While a GPU change is being applied, these actions on the machine are refused with "A GPU change is being applied; please wait for it to finish": start, shut down, reboot and the other power actions, reset, backup and restore, deleting the machine, creating, deleting or restoring snapshots, resetting the login password or SSH keys, changing the boot order or mounting an ISO, transferring ownership, converting it to a template, an administrator's direct spec change, and cancelling the request. A machine with a recurring usage window is not started by its schedule during that time.

If the apply fails before the machine has moved, or the move itself fails, the platform tries to attach the original GPU again; a move that took too long is the exception, as described above. If it fails after the machine has already moved, the machine stays on the new node and the original GPU is not attached again, so the machine may have no GPU for now; **Apply Again** then only attaches what is missing. Either way, the platform tries to start a machine that was running again; if starting it fails, the error says so and asks you to start it yourself; a machine that is in the Recycle Bin by then is not started. The notice shows the error and **Apply Again**, so you can try again. If an earlier attempt was cut off, **Apply Again** may be refused for a while; the message says after how many minutes to try.

No one, administrators included, can change the GPUs of these machines; the card shows the reason instead of the form:

- Class and quick practice machines: "This machine's GPUs cannot be changed individually".
- The source machine of a template, including a machine that is being converted to a template and the staging machine of an update cycle in progress: "The source machine of a template cannot have its GPUs changed".
- A machine that exists only on PVE and is not registered on the platform: "This machine is not registered on the platform, so its GPUs cannot be changed".

A machine in the [Recycle Bin](/manual/recycle-bin) cannot have its GPUs changed either. If the machine still ends up in the Recycle Bin before a change finishes, the change is completed but the machine is not started again. When the platform has no GPU to offer and the machine has none, the card has no form and only says "No GPUs are available right now" under "No GPU at the moment".

A reset, a snapshot restore or a backup restore keeps the GPUs as they were after the latest GPU change; see the sections above for the warning you get when that is not possible.

Administrators change GPUs directly on this card. Each GPU the machine has gets its own row with **Remove**, and **Add GPU** under the list attaches the GPU chosen in **Select GPU**. There is no reason to write and no review, and a machine can have several GPUs, up to 16. When the new GPU is on another node, every GPU the machine keeps needs a free slot on that node too. Both buttons ask for confirmation first ("If the machine is running, it shuts down first and starts again after the change.", plus the node when the machine has to move), and the change starts at once. If the GPUs on the card are out of date, for example because they were changed in another tab, the change is refused with "The GPUs attached to this machine have just changed. Check the list and try again." and the card loads the current GPUs again; check them and try again. The owner sees it on this tab, on [My Requests](/manual/my-requests) marked **Direct admin change**, and in [Background Jobs](/manual/jobs). If it fails, the owner or an administrator can click **Apply Again**; only an administrator can cancel it.

![Request or change GPUs (numbers match the steps above)](/manual-shots/en/resource-detail/s17.webp)

## Fields and options

| Field | Meaning | Notes |
| --- | --- | --- |
| Specifications: **CPU Cores** | Cores of the machine | 1–32. A container without a core limit shows "Unlimited"; moving the slider sets a limit |
| Specifications: **Memory** | RAM in GB | 0.5–64 GB in 0.5 GB steps |
| Specifications: **Disk** | Disk size in GB | Can only grow, up to 1000 GB |
| Specifications: **Reason for Request** | Why you need the change | At least 10 characters |
| GPU: **Select GPU** | The GPU you ask for | VMs only; only GPUs in the machine's PVE cluster. **No GPU** asks to remove the current one |
| GPU: **vGPU Profile** | The size of a vGPU | Only for GPUs that offer several sizes; the smallest that can be created is preselected |
| GPU: **Reason for Request** | Why you need the GPU | At least 10 characters; administrators have no reason field |
| Snapshot **Name** | Snapshot identifier | Required, 2 to 40 characters, starting with an English letter and using only English letters, digits, underscores and hyphens; `skylab-init` and names starting with `mining-` are reserved |
| Snapshot **Description** | Free text | Up to 255 characters |
| Backup **Description** | Free text | Up to 120 characters |
| Extension **Change to no expiry** | Ask to remove the expiry date | Teachers only; no date to enter once ticked, and an administrator still reviews it |
| Extension **New expiry date** | The date to extend to | Later than the current expiry, at most one year from today |
| Extension **Reason** | Why you need more time | At least 10 characters |
| **New password** | Your own login password | At least 8 characters, no spaces; Windows rules on Windows machines |

## Limits and behaviour to know

- Your requested spec changes must fit in your remaining quota: each slider's maximum is your current value plus what is left. When the quota is used up you can only keep or lower the value. Administrators have no quota.
- A machine can have only one open spec change or extension request at a time.
- Class and quick practice machines are built from an environment version; their specs and GPUs cannot be changed individually.
- The number of snapshots you can keep is limited by the administrator; `skylab-init` and evidence snapshots do not count. Backups have their own limit.
- If a snapshot or backup action fails because the storage no longer supports it, the page checks again and may hide the tab.
- A personal machine whose approved time window has ended is shut down and cannot be started, but it is not deleted; extend it from **Lifecycle** or submit a new request. A machine past its expiry date is stopped, then queued for deletion after a grace period.
- A machine with no expiry shows **Unlimited** as its **Expiry date** on the **Lifecycle** card and has no **Request extension** button; to give it an expiry date, ask an administrator to adjust it.
- Idle machines (CPU stays low for a long time) are shut down after a grace period; **Idle detection** shows how long the machine has been idle.
- A machine the platform has suspended for suspected mining is held until an administrator has reviewed it. Until then, only an administrator can start, reboot or reset it, restore a snapshot or a backup, apply a spec or GPU change, or turn it into a template. Anyone else sees "This machine was suspended for suspected mining. It cannot be started, rebooted, reset, restored from a backup or rolled back to a snapshot until an administrator has reviewed it", and scheduled boots skip the machine. If the administrator decides that it was used for mining, the machine stays held and the message says so. Contact an administrator if you think this is a mistake. How administrators review such a machine is described in [Resource Monitoring](/manual/monitoring#handle-a-mining-incident).

### Request state, disk targets and cancellation

Disk changes use an absolute `requested_disk` target in GB. The backend reads the current disk again before calculating the increment and rejects a target that is not larger; the deprecated relative `disk_size` `+NG` field is rejected by the admin update API. On this page, if the request list cannot be refreshed, apply and cancel actions are disabled until the state is known; interrupted requests also fail closed when their action flags are missing.

Cancellation is recorded separately from the original review. My Requests and Request Review show the canceller, cancellation time and note; the original `reviewer_id` and `reviewed_at` are preserved. For compatibility with older clients, the legacy `review_comment` is overwritten with the cancellation marker, so the original review note is not retained. GPU move requests also preserve the selected target storage and recheck it before applying; legacy requests are backfilled and capacity-checked in the same allocation transaction.

## Related

- [My Resources](/manual/my-resources) — power actions, console and deletion
- [My Requests](/manual/my-requests) — your spec change and extension requests in one list
- [Firewall](/manual/firewall) — the network topology and connection model
- [Background Jobs](/manual/jobs) — progress of resets, backups and deletions
- [Resource Policies](/manual/governance) — expiry, idle and snapshot policies set by administrators
