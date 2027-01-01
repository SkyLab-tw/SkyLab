# IP Management

IP Management holds the machine subnet that every VM and LXC gets its static IP from, and lists every address in that subnet that is in use and what it is used for. Sidebar: Admin Settings → IP Management. Path: `/ip-management`.

## Who can use it

Administrators only. Teachers and students never see this page; their machines simply receive an address from the subnet configured here.

## Before you start

- Know the lab network on the PVE side: the subnet in CIDR form, its gateway address, the Linux bridge the machines attach to (for example `vmbr1`) and, if used, the VLAN ID.
- Decide the address of the Gateway VM inside that subnet. If the SkyLab host itself also sits in the subnet, note its address too so it is never handed to a machine.
- Until a subnet is configured, nobody on the site can create a VM or LXC.

## Step by step

### Create the subnet configuration

1. Open the page. When nothing is configured yet, it shows "Subnet not configured yet".
2. Click **Create Subnet Config**.
3. Fill in **Subnet CIDR**, **Gateway IP**, **Bridge Name** and **Gateway VM IP**. These four are required.
4. Optionally fill in **VLAN ID**, **Main system IP**, **DNS Servers**, the external port pool, **Public entry host** and **Default Blocked Subnets / IPs** (see the table below).
5. Click **Create Config**. A "Subnet configuration saved" notice appears and the platform starts assigning addresses from the new subnet.

![Create the subnet configuration (numbers match the steps above)](/manual-shots/en/ip-management/s01.webp)

### Change the subnet configuration

1. Click **Edit Subnet Config** in the page header.
2. Change the fields you need and click **Update Config**.
3. If **Subnet CIDR** is greyed out, the subnet is in use (see "Limits and behaviour to know"); hover over it to see why.
4. When you save, the blocked subnets are applied to every machine's firewall. If some machines could not be updated, an error notice lists how many failed and their VMIDs; those machines are not blocked yet. Save again later or check the PVE connection. Changing the external port pool also updates the Gateway firewall's allowed range over SSH. If that update fails, a warning appears: the settings are saved, but the Gateway firewall was not updated, so newly assigned forwarded ports may be unreachable. Re-run the Gateway installation, or fix the Gateway connection and save again — every save retries the sync, even when the range itself has not changed.

![Change the subnet configuration (numbers match the steps above)](/manual-shots/en/ip-management/s02.webp)

### Delete the subnet configuration

1. Click **Edit Subnet Config**, then **Delete Subnet Config**.
2. Confirm with **Delete**.
3. Deletion only succeeds when no VM or LXC still holds an address and no class or quick practice reservation is left. Afterwards VM and LXC creation is disabled site-wide until a new subnet is created.

![Delete the subnet configuration (numbers match the steps above)](/manual-shots/en/ip-management/s03.webp)

### Look up who uses an address

1. Use the search box ("Search by IP, VMID, or description") to filter the table.
2. Next to the search box you see the subnet that is in effect, its bridge and, if set, its VLAN.
3. The table shows **IP Address**, **Purpose**, **VMID**, **Allocated At** and **Description**, 50 rows per page. Below the table, click a page number or the arrows (**Previous page**, **Next page**) to page through; the total count is shown on the left.

The table is read-only. Addresses are assigned when a machine is created.

When a machine is permanently deleted, its address is not given to another machine right away. Its purpose first changes to **Released, clearing rules** while the platform removes the firewall rules on other machines that still point to it. Once they are gone, the address leaves the table and can be assigned again, usually after a few minutes. If the platform cannot read the rules of some machine, for example because its node is offline, the address stays held and the platform keeps retrying, at most 15 minutes apart; the backend log lists the machines it could not check.

![Look up who uses an address (numbers match the steps above)](/manual-shots/en/ip-management/s04.webp)

## Fields and options

| Field | Meaning | Notes |
| --- | --- | --- |
| Subnet CIDR | Range machines get their addresses from, for example `10.10.0.0/24` | Required. Prefix from `/8` to `/31`; `/32` is rejected |
| Gateway IP | Default gateway of the subnet | Required. Must be inside the subnet |
| Bridge Name | PVE bridge the machines' network cards attach to | Required. Default `vmbr1` |
| VLAN ID | 802.1Q tag on the machines' network cards | Optional, 1–4094; blank means no VLAN. Only applies to machines created afterwards |
| Gateway VM IP | Address of the Gateway VM | Required. Must be inside the subnet and differ from the Gateway IP |
| Main system IP | Address of the SkyLab host inside the subnet | Optional. Reserved, never given to a machine; the platform also keeps a rule on every machine that allows SSH (port 22) from this address, and removes it when the field is cleared |
| DNS Servers | Name servers for the machines | Optional, separated by commas, for example `8.8.8.8,1.1.1.1` |
| External port pool: start / end | Range used to hand out external ports for teaching environment port forwarding, one per student | Required. Default 30000–39999; between 1024 and 65535, start not greater than end |
| Public entry host | Host name or IP students see in the "host:port" address of a forwarded port | Optional, up to 255 characters |
| Default Blocked Subnets / IPs | Networks every machine is not allowed to reach | Optional, one per line or separated by commas, for example `192.168.100.0/24` |

**Purpose** values in the table:

| Purpose | Meaning |
| --- | --- |
| VM / LXC | Address of a machine; the VMID column shows which one |
| Gateway VM | The Gateway VM IP from the configuration |
| Gateway | The Gateway IP from the configuration |
| Main system | The Main system IP from the configuration |
| Reserved | Address held back from assignment |
| Class reserved | Address set aside for a class whose machines are not built yet |
| Quick practice reserved | Address set aside for a quick practice session |
| Released, clearing rules | Address of a deleted machine, held until the firewall rules on other machines that point to it are removed; the VMID column is empty |

The three cards above the table show **Total Subnet IPs**, **Available** and **Allocated**. **Allocated** includes machines, the gateway addresses, every reservation and the addresses of deleted machines that are still being cleared; **Available** is what new machines can still get. When it reaches zero, no new machine can be created.

## Limits and behaviour to know

- **Subnet CIDR** cannot be changed while any VM or LXC holds an address, or while a class or quick practice reservation exists. Delete those machines, or wait until the class machines are built or the class is sent back, first.
- Changing the subnet never renumbers existing machines, and a new **VLAN ID** is not written back to existing network cards.
- **Gateway IP**, **Gateway VM IP** and **Main system IP** must all be inside the subnet, must differ from each other, and must not already be assigned to a machine or reserved. An address that still shows **Released, clearing rules** is refused too; wait until it leaves the table, then save again.
- A blocked subnet must not overlap the lab subnet; otherwise machines would block their own gateway, DNS and neighbours, so saving is refused.
- Blocked subnets become outbound drop rules on every machine, placed before the rule that allows general outbound traffic and before the outbound allow rules users write themselves. They show as locked, platform-managed rules on the [Firewall](/manual/firewall) page.
- New machines get the blocked subnets before they start for the first time. If a rule cannot be applied, the machine is not created and the request or build shows as failed; check the PVE connection and try again.
- To let a single machine reach a blocked network, an administrator can write an outbound allow rule for that machine on the [Firewall](/manual/firewall#limits-and-behaviour-to-know) page. A blocked subnet added later overrides the earlier allow rules it overlaps. To allow the traffic again, delete the rule and add it again; turning it off and on, or changing only its note, does not bring it back.
- The **external port pool** is also the range the Gateway firewall allows in. Saving updates that range on the Gateway over SSH. If the Gateway is not installed or configured yet, no sync happens and that is not an error; install the Gateway afterwards. If the sync fails, a warning appears after saving — the settings are saved, but newly assigned forwarded ports are blocked until the sync succeeds. Re-run the Gateway installation or fix the connection and save again; saving again retries the sync even if the range has not changed. Ports already assigned outside the new range stay allowed, so existing forwards keep working; once no rule uses a port, a later save stops allowing it.

## Related

- [Gateway VM](/manual/gateway) — install and manage the Gateway VM whose address is set here
- [Firewall](/manual/firewall) — see the blocked-subnet rules on each machine
- [Teaching Environments](/manual/course-templates) — port forwarding that uses the external port pool
- [Deployment guide](/guides/deployment) — network layout of a SkyLab installation
