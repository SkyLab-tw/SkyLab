# GPU Management

GPU Management lists the PCI resource mappings (GPU mappings) configured on each PVE connection, how much of each is still free, and which VMs are currently using it. The mapping names here are what users pick when they request a GPU. Sidebar: Admin Settings → GPU Management. Path: `/gpu-mgmt`.

## Who can use it

Administrators only. The page lives in the administrator settings sidebar, and the mapping list and delete action are refused for anyone else.

## Before you start

- GPU mappings are created in PVE itself, in the datacenter's resource mapping settings. This page cannot add new mappings; it only lists and removes them.
- At least one PVE connection must be reachable. Mappings from every reachable connection are listed together.

## Step by step

### Find a mapping

1. Type in the search box (**Search by node, model or PCI address**). It matches the mapping name, the description, node names and PCI addresses.
2. For example, type a node name to see only the GPUs on that host.
3. If nothing matches, **No GPUs match the search** is shown with a button to clear the search.

![Find a mapping (numbers match the steps above)](/manual-shots/en/gpu-management/s01.webp)

### Read a mapping row

1. **Mapping**: the mapping name users choose in the request form. The small text below says **SR-IOV**, **Passthrough**, **vGPU**, or **Type unknown**. vGPU is an mdev card that does not use SR-IOV, splitting one card across multiple VMs; when PVE's mdev lookup fails and the type cannot be determined, it shows **Type unknown**. For vGPU it also shows the mdev profile and the VRAM each instance gets, for example "(4 GB each)".
2. **Description**: the description set in PVE.
3. **Node / PCI**: each node with the PCI addresses in this mapping.
4. **Available / Total**: how many instances can still be assigned, out of the total capacity.
5. **VMs In Use**: one chip per VM attached to this mapping. A green dot means the VM is running; hover over a chip to see its VMID. A VM can have more than one GPU (an administrator adds them on the machine's **Specifications** tab, see [Resource Detail](/manual/resource-detail)); when it has several from this mapping, its chip shows how many, for example "×2", and each of those GPUs counts as one instance in use.
6. **Status**: **Available** (none in use), **x/y in use**, **Full**, or **Unknown** when the total is 0.

![Read a mapping row (numbers match the steps above)](/manual-shots/en/gpu-management/s02.webp)

### Expand a long PCI list

1. When a mapping has more than three PCI addresses, consecutive addresses on the same node are compressed into ranges such as `0000:15:00.2 – 15:03.7`.
2. Click the chip at the end (**N VF(s)** for SR-IOV, **N device(s)** for passthrough) to open a row below with every address, grouped by node.
3. Click the chip again to fold it.

![Expand a long PCI list (numbers match the steps above)](/manual-shots/en/gpu-management/s03.webp)

### Read capacity and VRAM

1. For SR-IOV, the total is the number of instances that can actually be created, which may be lower than the number of VFs. When the two differ, the VF count is shown under **Available / Total**.
2. When VRAM information is available, it is shown under the counts: **VRAM in use** used / total, or **VRAM total … · usage unknown** when the usage cannot be read.

![Read capacity and VRAM (numbers match the steps above)](/manual-shots/en/gpu-management/s04.webp)

### Remove a mapping

1. Click the trash button (**Remove Mapping**) in the **Actions** column.
2. Confirm **Delete GPU Mapping** ("Delete mapping "name"?").
3. The mapping is deleted on PVE and the list reloads.

![Remove a mapping (numbers match the steps above)](/manual-shots/en/gpu-management/s05.webp)

## Fields and options

| Field | Meaning | Notes |
| --- | --- | --- |
| Mapping | Name of the PVE PCI resource mapping | Shown to users in the GPU choice of the request form |
| SR-IOV / Passthrough / vGPU / Type unknown | How the GPU is shared | SR-IOV splits a card into VFs; passthrough gives a whole device to one VM; vGPU is an mdev card that does not use SR-IOV, splitting one card across multiple VMs; Type unknown means PVE's mdev lookup failed, so the type cannot be determined |
| mdev profile | vGPU profile of the mapping | With per-instance VRAM when known |
| Available / Total | Free instances / total capacity | SR-IOV total may be lower than the VF count |
| VMs In Use | VMs whose configuration uses this mapping | Green dot = running |
| Status | Available, x/y in use, Full, Unknown | Unknown when the total is 0 |

## Limits and behaviour to know

- Removing a mapping does not check whether any VM is using it. VMs still configured with that GPU will fail to start afterwards.
- If several PVE connections have a mapping with the same name, the deletion is refused rather than removing it on every cluster.
- The counts on this page reflect VMs that exist on PVE now. Approved requests whose machines have not been created yet are not counted here; they are deducted from the GPU choices users see in the request form for the overlapping time window, and request approval only places a GPU request on a node that still has a free slot for that mapping. GPU changes that are approved but not applied yet hold their slots too, with no time window: they are deducted from the GPU choices whatever period is chosen, but not from the counts on this page.
- When SkyLab attaches a GPU to a machine it creates, it also turns on PCI-Express (`pcie=1`) if that machine's machine type is q35. PVE only supports PCI-Express on q35, so on any other machine type (PVE defaults to i440fx) the GPU is attached as a plain PCI device. A created machine keeps the machine type of the template it is cloned from.
- The page refreshes automatically in the background.

## Options and reservations

GPU option reads and write validation share the same machine-level adjustability policy. Options are evaluated per concrete vGPU profile, so a blank default that would be a no-op does not hide a valid alternate profile. Reservations are scoped by `(connection_id, node, mapping_id, mdev_profile)`; approved GPU moves also reserve the selected target storage. If exact storage footprints cannot be read during move validation, the operation fails closed.

For fixed-spec class machines, class members can read the current GPU card with `adjustable=false` and `locked_reason="fixed_spec"`; they cannot read `/gpu-options` or perform GPU writes. Once a mapping delete request is sent, all cached resource-detail GPU and option reads are invalidated in a `finally` block, whether the request succeeds or fails.

## Related

- [Request Review](/manual/request-review) — GPU requests are placed on nodes that still have a free slot
- [My Requests](/manual/my-requests) — where users choose a GPU mapping
- [PVE Management](/manual/pve-connections) — the connections whose mappings are listed
- [Templates](/manual/templates) — templates that require a GPU
