# Firewall

The Firewall page draws your machines as a topology map: every line is a connection the firewall allows, such as a service exposed to the outside, a machine allowed to reach the internet, or two machines allowed to talk. From here you add, edit and remove connections, publish services by URL or external port, and view or edit each machine's own firewall rules. Sidebar: Network → Firewall. Path: `/firewall`.

## Who can use it

Everyone who is signed in, with a different set of machines:

| Role | Machines on the map | What can be changed |
| --- | --- | --- |
| Student | Own machines, including the class machines assigned to them | Own personal machines. Class machines are read-only: their rules can be viewed but not changed, and they cannot be used in a new connection |
| Teacher | Own machines plus every student machine in the classes they teach | Own machines and the machines of their classes |
| Administrator | Every machine | Every machine |

When a student tries to draw a line to or from a class machine, a message says the class teacher manages that machine's firewall.

## Before you start

- You need at least one VM or LXC; with none, the map shows "No firewall resources to display".
- Publishing a service by **URL** only appears once an administrator has finished the Cloudflare and Gateway setup (see [Domain Management](/manual/domain) and [Gateway VM](/manual/gateway)). Until then only **External port** and **Firewall only** are offered.

## Step by step

### Read the map

1. Each box is a machine; the **Internet** box stands for everything outside the lab.
2. Line colours follow the legend at the bottom left: **Inbound** (internet to machine), **Outbound** (machine to internet) and **Internal** (machine to machine). The label on a line shows the ports it opens.
3. Outbound lines are hidden by default because almost every machine has one; click **Internet Lines** to show them.
4. Click a line to open **Connection details**: the two ends, the kind, **One-way** or **Two-way**, and under **What it opens** each port with how it is exposed (**Published URL**, **Port forward** or **Firewall only**) and its protocol. A published URL has an **Open URL** link.
5. Click a machine to open its rules panel. While a machine is selected, only its own lines are drawn; click **Deselect** (or an empty part of the map) to show everything again.

The map refreshes on its own about every 30 seconds.

![Read the map (numbers match the steps above)](/manual-shots/en/firewall/s01.webp)

### Create a connection by dragging

1. Hover over the source machine; connection dots appear on its edges.
2. Press on a dot, keep the mouse button down and drag to a dot on the destination machine (or the **Internet** box), then release.
3. The **New connection** dialog opens with the right kind already chosen: machine to machine opens **Connect two machines**, **Internet** to machine opens **Expose a service**, machine to **Internet** opens **Let a machine reach the internet**.
4. Fill in the ports and click **Create connection** (or **Publish**).

![Create a connection by dragging (numbers match the steps above)](/manual-shots/en/firewall/s02.webp)

### Create a connection with the button

1. Click **Add Connection** in the page header.
2. The dialog opens with four cards, one for each kind described below. Choose one, then fill in the form.

![Create a connection with the button (numbers match the steps above)](/manual-shots/en/firewall/s03.webp)

### Let a machine reach the internet

1. Choose **Let a machine reach the internet**.
2. Pick the machine in **Which machine**.
3. Click **Create connection**. The machine may then open outbound connections on any port.

![Let a machine reach the internet (numbers match the steps above)](/manual-shots/en/firewall/s04.webp)

### Connect two machines

1. Choose **Connect two machines**.
2. Pick **From** and **To**.
3. Choose **Direction**: **One-way** (only From can connect to To) or **Bidirectional**.
4. Enter at least one port with its protocol; use **Add port** for more rows. ICMP-type protocols need no port.
5. Click **Create connection**.

![Connect two machines (numbers match the steps above)](/manual-shots/en/firewall/s05.webp)

### Expose a service to the outside

1. Choose **Expose a service** and pick the machine in **Which machine**.
2. Under **How to expose it**, choose one of:
   - **URL**: enter **Which port does your service run on?** (default 80), keep or untick **Enable HTTPS**, type a **Hostname prefix** (leave it blank to use the bare domain; it must be a single part with no ".", so use "-" to separate words) and choose the **Domain suffix**. The dialog checks right away whether the address is free and blocks it if it is taken, whether by SkyLab or by a record that already exists in Cloudflare. Tick **Allow search engines such as Google to index this URL** only if you want the site to turn up in search results, for example a personal site; it is off by default.
   - **External port**: for each row enter the **External port** others will use, the **Internal port** the service listens on and the **Protocol** (tcp or udp); use **Add mapping** for more. Others connect through "campus gateway IP:external port". If an external port is already taken you are asked to choose another.
   - **Firewall only**: enter the ports and protocols to open in the machine's firewall, with no URL or port forwarding.
3. Click **Publish**.

If several ports are published at once and one of them fails, the ones that succeeded are kept and removed from the form, and the message tells you which port failed.

To change search engine indexing later, click the line from **Internet** to the machine and use the **Let search engines index** switch next to the URL in **Connection details**. It takes effect at once and does not change the address. The switch only appears on machines whose firewall you can manage.

![Expose a service to the outside (numbers match the steps above)](/manual-shots/en/firewall/s06.webp)

### Edit a published service

1. Click the line from **Internet** to the machine to open **Connection details**.
2. Click the edit button beside one of its ports. The dialog opens with that port's current settings.
3. Change the URL, the external port, or how the service is published, then save. Only that one port's publication changes; the other ports on the line are untouched.

If applying the new settings fails, the platform tries to restore the original service to avoid leaving the port unpublished.

The same edit button appears in the resource detail page's firewall card for a machine you can manage.

![Edit a published service (numbers match the steps above)](/manual-shots/en/firewall/s07.webp)

### Write a raw firewall rule

1. Choose **Write a rule myself** (or click **Add Rule** in a machine's rules panel, which opens this directly with the machine fixed).
2. Set **Direction** (**Inbound** or **Outbound**), **Action** (**Allow**, **Drop** or **Reject**), **Protocol** (**Any**, tcp, udp or icmp) and **Port** (for example `22` or `8000:8010`; not used for icmp or Any).
3. Optionally enter **Source IP or subnet** (for inbound) or **Destination IP or subnet** (for outbound), for example `10.10.0.0/24`; blank means any. Add a **Note** if you like; it cannot start with `SkyLab:`, which is reserved for the rules the platform manages.
4. Click **Add rule**.

Raw rules are written straight to the machine's Proxmox firewall and do not appear on the map. If you write an inbound allow rule with no source restriction, the dialog suggests **Use "Expose a service" instead**, because only connections created that way are tracked and drawn.

Users who are not administrators cannot use an outbound allow rule to open a network that an administrator has blocked. If the whole destination lies inside a blocked network, the rule is refused with a message. Any other outbound allow rule is created, but the blocked networks still take precedence: a rule with a blank destination, for example, does not let the machine reach them. If you need to reach a blocked network, contact an administrator; see [Limits and behaviour to know](#limits-and-behaviour-to-know).

![Write a raw firewall rule (numbers match the steps above)](/manual-shots/en/firewall/s08.webp)

### Manage a machine's rules

1. Click the machine on the map. The rules panel slides in.
2. **Firewall Settings** shows the firewall **Status** and the **Default inbound** and **Default outbound** policies.
3. **Rules** lists every rule in order: position, IN or OUT, action (or **Disabled**), source and destination, protocol and port, and note.
4. Rules with a lock icon are managed by SkyLab (connections, published services, blocked subnets and other platform rules). Change them through connections and publishing, not here.
5. For your own raw rules, use the **Enabled** switch to turn a rule off or on, or the delete button to remove it after confirming. A rule whose note starts with `SkyLab:admin-allow` was made by an administrator, and only an administrator can turn it off or on or delete it.
6. **Open resource detail (mini topology and published services)** jumps to the machine's detail page.

On a class machine, a student sees "This is a class machine. Rules are view-only here; ask your class teacher to change the firewall." and no buttons.

![Manage a machine's rules (numbers match the steps above)](/manual-shots/en/firewall/s09.webp)

### Delete a connection

1. Click the line to open **Connection details**.
2. Click **Delete connection** and confirm with **Delete**. Every port the connection opened is removed. When deleting a connection between two machines, the reverse-direction connection is deleted too, and the confirmation dialog lists its ports (connections managed by an environment template are not affected).

Deleting the line from a machine to the **Internet** stops the machine from initiating outbound connections; only explicitly created machine-to-machine connections (and outbound allow rules you wrote yourself) remain usable. Creating **Let a machine reach the internet** again restores access. Restoring a backup taken while the line still existed does not bring the access back either.

Connections marked **Managed by environment template** belong to a teaching environment and cannot be deleted here.

![Delete a connection (numbers match the steps above)](/manual-shots/en/firewall/s10.webp)

### Arrange and filter the map

1. **Auto Arrange** lines machines up in a column with the **Internet** box beside them. Positions you drag are saved for next time.
2. **Group** wraps machines into boxes by class or by machine type. It is turned on by default when there are 12 or more machines; click a group's title button to collapse or expand it. In grouped mode the button becomes **Reset layout**, which discards the group positions you dragged (they are kept in this browser only).
3. **Connection Labels** shows or hides the port labels, **Mini Map** shows or hides the thumbnail, and **Exposed only** keeps only machines reachable from the internet.
4. Use the search box ("Search name or IP") and, when there is more than one group, the **All groups** list to narrow the map. A note at the bottom says how many machines are hidden; click **Clear filters** to show them again.

None of these buttons change any firewall rule.

![Arrange and filter the map (numbers match the steps above)](/manual-shots/en/firewall/s11.webp)

## Fields and options

| Field | Meaning | Notes |
| --- | --- | --- |
| Port | A port number from 1 to 65535 | Write a range as `8000:8010` |
| Protocol | tcp, udp, icmp, icmpv6 or sctp for connections; tcp or udp for external ports; a URL always uses tcp | ICMP-type protocols take no port |
| Direction (connection) | **One-way** or **Bidirectional** | Only for **Connect two machines** |
| How to expose it | **URL**, **External port** or **Firewall only** | **URL** only when the administrator has finished the domain and Gateway setup |
| Enable HTTPS | Serve the URL over HTTPS with the administrator's certificate | On by default |
| Allow search engines to index | Let Google and other search engines list the URL in their results | Off by default; while off, the Gateway sends `X-Robots-Tag: noindex` with every response |
| Hostname prefix / Domain suffix | The published address is prefix + suffix, for example `myapp.example.com`; the prefix must be a single part (Cloudflare's free certificate covers only one level) | The suffixes are the active Cloudflare zones |
| Action (raw rule) | **Allow**, **Drop** or **Reject** | — |
| Source / Destination IP or subnet | Limits a raw rule to an address or subnet | Blank means any |

## Limits and behaviour to know

- Students cannot change the firewall of class machines, and such machines are left out of the machine lists in the dialog.
- A connection writes rules on both of its ends, so you need control of both machines.
- Administrators can set **Default Blocked Subnets / IPs** on the [IP Management](/manual/ip-management) page. They become locked outbound drop rules on every machine, placed before the rule that allows general outbound traffic and before the outbound allow rules users write themselves, so a machine cannot reach those networks even with an outbound connection.
- An administrator can let a single machine reach a blocked network: write a raw outbound allow rule on that machine and enter the address or subnet to open as its destination (a rule with a blank destination opens nothing). The platform places the rule before the blocked networks and starts its note with `SkyLab:admin-allow`. A blocked subnet added later overrides the earlier allow rules it overlaps. To allow the traffic again, delete the rule and add it again; turning it off and on does not bring it back.
- When the main system IP is set on IP Management, every machine also carries a locked rule that allows SSH (port 22) from the SkyLab host.
- A URL that is already used by another machine, by the platform's own domain, or by an existing Cloudflare record cannot be published.
- Published URLs are not indexed by search engines unless their owner turns indexing on, and URLs published before this option existed start with it off. URLs that a course environment creates for students are never indexed. Leaving indexing off only asks search engines not to list the site: anyone with the URL can still open it, so use the firewall to keep a service private. A site that was already listed drops out of search results after the search engine next visits it.
- Group positions and collapsed groups are stored in this browser; single-machine positions are stored on the server.

### Reserved comments and administrator recovery

New user comments cannot begin with `SkyLab:` after surrounding whitespace is trimmed. Existing comments are checked for the reserved marker at the start of the string: recognized platform-managed formats remain protected through their normal management path, while a malformed reserved comment at the start of the string can be updated or deleted by an administrator through the rule APIs, with successful recovery audited. Non-admin resource managers cannot use that recovery path; leading whitespace does not make an existing comment a reserved platform marker.

The comment `SkyLab:admin-allow`, alone or followed by a colon and a note, is written by the platform on the rules administrators add to reach a blocked network. Such a rule is not a locked managed rule and does not count as malformed: administrators can turn it off or on and delete it in the rules panel, and nobody else can change it.

Class and quick-practice network comments use an opaque scope, which is not necessarily a UUID: forms such as `abc`, `c1`, `legacy-scope` and the current eight-character UUID prefix remain recognized managed rules. The regular connection parser does not treat those environment comments as ordinary connections; the topology parser handles them separately.

### Source IP restriction (administrators)

The platform limits a machine to sending packets only from the IP address it was assigned, so that nobody can change the IP inside a machine to pose as the Gateway or as another machine. This is on by default. To turn it off, set `FIREWALL_IPFILTER_ENABLED=false` in the deployment host's `.env` and run `docker compose up -d backend worker`; see the [environment variable reference](/operations/environment). Only the machine's first network card (`net0`) is limited.

- **Machines it applies to**: LXC containers, and VMs that take the assigned address through cloud-init (cloudbase-init on Windows). VMs made from a template marked **Platform can't set password** on the [Templates](/manual/templates) page are not limited.
- **Machines that already exist**: they are limited the next time they are started from the platform, or when you save the subnet configuration on the [IP Management](/manual/ip-management) page.
- **Machines the platform cannot confirm**: when it cannot tell whether a VM really uses the assigned address, for example a VM just created from a template that is not registered on the platform, it does not limit the VM, and checks again the next time the VM is started from the platform. If the VM's cloud-init settings in PVE contain the assigned address, a warning with the VMID is also written to the backend log. To limit such a machine anyway, create an IPSet named `ipfilter-net0` in its firewall in PVE and add its IP address.
- **Machines that need other addresses**: extra addresses on the same card (such as a virtual IP) and packets the machine forwards for others stop working. Add those addresses to the machine's `ipfilter-net0` IPSet in PVE; the platform leaves entries you added in place.
- **Turning it off**: machines that are already limited stay limited. After you turn the setting off, delete the `ipfilter-net0` IPSet of each machine in PVE; the platform does not create it again.

## Related

- [Resource detail](/manual/resource-detail) — the same connection dialog and the machine's published services
- [Gateway VM](/manual/gateway) — the nginx and HTTPS certificate behind published URLs and external ports
- [Domain Management](/manual/domain) — the Cloudflare zones offered as domain suffixes
- [IP Management](/manual/ip-management) — the lab subnet and blocked subnets
- [Class Workspace](/manual/class-workspace) — teachers managing their class machines
