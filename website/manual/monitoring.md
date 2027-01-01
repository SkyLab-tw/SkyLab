# Resource Monitoring

Resource Monitoring brings together the health of the platform's own components, the usage of every connected Proxmox VE cluster, active alerts and mining incidents on one page. Sidebar: Monitoring & Logs → Resource Monitoring. Path: `/monitoring`.

## Who can use it

Administrators only. The sidebar entry and the page are hidden from teachers and students.

## Before you start

- At least one PVE connection must be set up for the cluster cards, the node table and the top-5 tables to show data (see [PVE Management](/manual/pve-connections)). The system health card and the alert and mining tabs work even when PVE cannot be reached.
- Alert thresholds and mining detection are configured on the [Resource Policies](/manual/governance) page, not here.
- The **View details in Grafana** button only appears when the optional monitoring stack is deployed (see the [Monitoring guide](/guides/monitoring)).

The page only collects and displays status. It does not send alert notifications by itself; an administrator has to come here to look into problems. Data refreshes about every 30 seconds while the browser tab is visible.

## Step by step

### Check the health of the platform

1. Look at the **System health** card at the top. The badge next to the title is the overall status.
2. The row of components shows each dependency with its status and response time: **Database**, **Redis**, **Background worker**, each PVE connection (shown by its connection name), the Gateway and, when configured, the **AI gateway (LiteLLM)** and each AI model. Hover over a long name or detail to read it in full.
3. The summary on the right of the title bar tells you how many scheduled tasks need attention, or that all of them are healthy. Click the title bar to expand the details.
4. In the expanded view, each background loop (**Main scheduler**, **Web Push notifications**, **WireGuard sync**) shows its status and when it last ran.
5. The task table lists every scheduled task with **Status**, **Last run**, **Last success**, **Failures in a row**, **Duration** and **Last error**. Tasks with problems are listed first.
6. Click the title bar again to collapse the card. The choice is remembered in this browser.

If Redis is unavailable, a note says that only the heartbeats recorded by the backend process serving you are shown.

![Check the health of the platform (numbers match the steps above)](/manual-shots/en/monitoring/s01.webp)

### Read the cluster overview

1. Below the health card, three cards show **CPU Usage**, **Memory Usage** and **Disk Usage** summed across all PVE connections. A fourth card shows **Nodes Online**, **VM Running** and **LXC Running**; the number after the slash is the total.
2. Only when no data has ever been loaded and PVE cannot be reached do these cards show "Unable to fetch monitoring data; please check the Proxmox connection status." Once data has been loaded, the cards keep the last successfully fetched figures and show a note above them: "The latest data is unavailable; showing the last successfully fetched data." If only some PVE connections are unavailable, the note instead says "Some PVE connections are unavailable, so these usage figures may be incomplete." The health card and the alert tabs stay available.

![Read the cluster overview (numbers match the steps above)](/manual-shots/en/monitoring/s02.webp)

### Review and acknowledge active alerts

1. Open the **Active Alerts** tab. The number on the tab is the count of active alerts.
2. Each alert shows its scope (**Cluster**, **Node**, VM or **Platform**), the cluster it belongs to when there are several, the target, and either the metric value with its threshold or, for platform alerts, the message from the backend.
3. Click **Acknowledge** to mark an alert as seen. The alert then shows "Acknowledged" but stays on the list until the condition clears.

![Review and acknowledge active alerts (numbers match the steps above)](/manual-shots/en/monitoring/s03.webp)

### Handle a mining incident

Machines whose CPU stays maxed out for a long time are detected automatically. With automatic suspension turned on in Resource Policies, the platform takes an evidence snapshot and suspends the machine (a VM is paused, an LXC is stopped); it then raises an alert and emails the administrators and the teachers of the owner's classes. Class machines and GPU machines get the evidence snapshot but are not suspended. Whether a VM has a GPU is read from the GPUs actually attached to it on PVE, so a GPU added or removed later counts. If that cannot be read, the machine is not suspended automatically that time either; the evidence snapshot, alert and email still go out, and the alert and email add a note that the GPU status could not be read and someone should check by hand. The final decision is always made by an administrator here.

1. Open the **Mining Incidents** tab. The number on the tab is the count of open incidents (status **Detected** or **Suspended**); open incidents are listed first.
2. Check the row: **VMID** (click it to open the resource detail page and look at the machine's purpose and CPU history), **Owner**, **Avg. CPU**, **Observation Window**, **Evidence Snapshot** ("No evidence snapshot" when there is none — automatic suspension may be turned off, the snapshot may still be being taken, or taking it may have failed), **Status** and **Detected At**.
3. Decide:
   - If it is mining, click **Ban**, then **Confirm Ban**. The owner's account is disabled (it can no longer sign in) and the machine stays suspended to preserve evidence; if an administrator had started it again before the review, it is stopped once more. An administrator can re-enable the account later in [User Management](/manual/admin-users).
   - If it is a false positive, click **Dismiss as False Positive**. In the dialog, optionally tick **Also add this resource to the exemption list (won't be detected again)** and enter a **Note (optional)**, then click **Confirm Dismiss**. The platform tries to get the machine running again (one that is already running is left alone) and deletes the evidence snapshot.
4. Closed incidents stay on the list with status **Banned** or **Dismissed**. If resuming the machine or deleting the snapshot failed, or a ban could not confirm that the machine is stopped or could not turn off **Start at boot**, a warning notice appears and the reason is shown under the status; follow it: start the machine by hand, check yourself that it has stopped, or turn the option off on PVE.

Below the incident table, **Mining detection exemptions** lists the machines that are currently exempt from mining detection. Each row shows the VMID (click it to open the resource detail page), an **Exempt** badge and a **Remove exemption** button; an incident row for an exempt machine also shows **Exempt** next to its status. Click **Remove exemption**, then **Confirm removal** in the confirmation dialog to end the exemption. The machine is then monitored for mining again, so future high CPU load may create a new incident.

While an incident is **Suspended**, the machine is held for review and only an administrator can operate it as usual. When anyone else, including the owner, tries one of the actions below, it is refused with "This machine was suspended for suspected mining. It cannot be started, rebooted, reset, restored from a backup or rolled back to a snapshot until an administrator has reviewed it":

- starting, rebooting or force-resetting the machine, or resetting it to its initial state;
- restoring a snapshot or a backup;
- applying an approved spec or GPU change.

Machines the platform would otherwise delete by itself also wait for the review, so the evidence is still there when you look at it. This covers machines whose expiry grace period has run out, and machines being reclaimed because a class was archived, a student was removed or a quick practice ended. They wait while any incident is open, **Detected** or **Suspended**, and are deleted automatically within about 15 minutes of the last incident being closed.

Turning the machine into a template (creating it or retrying the conversion) is stricter: while any incident is still open, **Detected** or **Suspended**, it is refused with 409 for everyone, including administrators. Close the incident first, then convert.

Spec and GPU change requests for the machine can still be approved; that does not affect the review. While a VM is still paused, though, not even an administrator can apply a change that needs a shutdown, and the request shows why. Apply the change once the machine is running again, that is, after the incident has been dismissed or an administrator has started the machine.

Scheduled boots for usage windows and class sessions skip the machine as well, without notifying anyone. A machine whose incident is only **Detected** is not held for the actions above; only turning it into a template is still blocked until the incident is closed.

What happens after the decision:

- **Dismissed**: the hold ends and everyone can use the machine as before.
- **Banned**: the machine stays held, and only administrators can do the things above, even after the owner's account has been re-enabled; the message then says that an administrator confirmed the mining. To release the machine, exempt it from mining detection. A closed incident has no button for this, so an administrator has to call the API: `PUT /api/v1/mining-incidents/exemptions/<vmid>` with `{"exempt": true}` (see [REST API](/reference/api)).

![Handle a mining incident (numbers match the steps above)](/manual-shots/en/monitoring/s04.webp)

### Look at usage per node

1. The **Node Usage** card shows "online/total online" in its title bar. Click the title bar to expand or collapse the card; the choice is remembered in this browser.
2. Each row shows the node with the PVE connection it belongs to, **Status**, CPU, **Memory** and **Disk** usage, the number of VMs and LXCs, and **Uptime**.
3. Click an online node's row to expand its CPU and memory trend for the last day. Click it again to close it. Offline nodes cannot be expanded.

![Look at usage per node (numbers match the steps above)](/manual-shots/en/monitoring/s05.webp)

### Find the heaviest machines

1. At the bottom, **Top 5 CPU Usage** and **Top 5 Memory Usage** list the running VMs and LXCs that use the most, with **VMID**, **Name**, **Node** and **Type**.

![Find the heaviest machines (numbers match the steps above)](/manual-shots/en/monitoring/s06.webp)

### Open Grafana

1. Click **View details in Grafana** in the page header.
2. Grafana opens in a new tab and signs you in as an administrator, so you can browse longer-term metrics and dashboards.

![Open Grafana (numbers match the steps above)](/manual-shots/en/monitoring/s07.webp)

## Fields and options

| Field | Meaning | Notes |
| --- | --- | --- |
| Component status | **Healthy**, **Degraded**, **Down**, **Needs attention**, **Disabled** or **Unknown** | **Disabled** means the component is not configured (for example Redis turned off) |
| Task status | **Healthy**, **Failing**, **Stalled**, **Intermittent failure** or **Not run yet** | Problem tasks are sorted to the top |
| Failures in a row | Consecutive failed runs of a scheduled task | Starts again from zero after a successful run |
| Avg. CPU | Average CPU of the machine over the observation window | The threshold and the window are set in Resource Policies |
| Evidence Snapshot | Snapshot taken when the incident was detected | Deleted when the incident is dismissed |
| Exemption | Turns off mining detection for that machine | Set when dismissing an incident; listed below the incident table, where **Remove exemption** ends it |
| Note | Free text kept with a dismissed incident | Up to 1024 characters |

## Limits and behaviour to know

- **Acknowledge** does not close an alert; alerts disappear on their own when the condition is gone.
- **Ban** and **Dismiss as False Positive** are only offered for open incidents. A closed incident cannot be reopened from this page.
- If automatic suspension is turned off in Resource Policies, incidents stay **Detected** without a snapshot or suspension, and every action is manual.
- When PVE does not confirm an automatic suspension, the platform checks the machine itself. If the machine has stopped or is paused, the incident is marked **Suspended** as usual; if that cannot be confirmed, it stays **Detected** and an administrator has to deal with the machine by hand.
- Automatic suspension also turns off the machine's **Start at boot** option on PVE. If that fails, the incident is still marked **Suspended**, but the "Suspended for mining" record in the [Audit Log](/manual/audit) says "onboot could not be turned off" and the backend log has an error. Turn the option off on PVE yourself; otherwise the machine starts by itself when its PVE host reboots. A ban turns the option off again; if that fails, the reason is shown under the incident's status.
- Node trends always cover the last day and refresh every 60 seconds while a row is expanded.
- The health card and the alert tabs do not depend on PVE, so they keep working while the cluster overview shows an error.

## Related

- [Resource Policies](/manual/governance) — alert thresholds, mining detection and automatic suspension
- [Resource detail](/manual/resource-detail) — inspect a machine flagged in an incident
- [User Management](/manual/admin-users) — re-enable an account after a ban
- [PVE Management](/manual/pve-connections) — fix a connection shown as down
- [Monitoring guide](/guides/monitoring) — deploy the optional Prometheus / Grafana stack
