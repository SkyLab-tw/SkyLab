# Request Review

Request Review is where an administrator approves or rejects the two kinds of requests users submit: **Creation Request** (a new VM or LXC container for a usage window) and **Spec Change** (more CPU, memory or disk, a GPU change, a later expiry date, or a teacher's request to change an existing machine to no expiry). Sidebar: Review → Request Review. Path: `/request-review`.

AI API key requests are handled separately in [AI API review](/manual/ai-api-review). Machine deletions are carried out automatically by background jobs and never appear here.

## Who can use it

Administrators only. Listing all requests, loading the resource assessment and submitting a review are all refused for anyone else.

## Before you start

- A creation request must have a usage window with a start time before it can be assessed or approved.
- The resource assessment needs the PVE connections to be reachable, because it checks the nodes and the machines currently running.

## Step by step

### Pick a list

1. The page opens on **Pending**, your work queue. Pending requests are listed in full (up to 1,000 creation requests and 1,000 spec changes).
2. Switch to **Approved**, **Rejected**, **Expired** or **All** to look at past decisions. These tabs show up to the latest 100 creation requests and 100 spec changes.
3. The number on each tab is the request count for that status. Spec changes never become **Expired**, so that tab only holds creation requests.
4. The list refreshes automatically in the background.

![Pick a list (numbers match the steps above)](/manual-shots/en/request-review/s01.webp)

### Find a request

1. Type in the search box (**Search host, applicant or status**). It matches the request type, host name, applicant name and email, status, specs, time and GPU.
2. Requests are sorted newest first. The icon tells them apart: a computer for a VM, a terminal for an LXC container, and a slider for a spec change.
3. Approved spec changes also show their apply progress in gray under the status badge: **Awaiting apply**, **Applying**, **Applied** or **Apply failed**.

![Find a request (numbers match the steps above)](/manual-shots/en/request-review/s02.webp)

### Look at a request

1. Click a request in the list. The panel on the right shows:
   - **Request Type**: Creation Request or Spec Change.
   - **Spec / Summary**: for a creation request, CPU / RAM / disk (or rootfs for LXC); for a spec change, each change as "from → to", including a new expiry date. A teacher's request to change to no expiry shows "unlimited" as the new value, and its title in the list reads "Change to No Expiry".
   - **Time**: the usage window of a creation request (start – end; a teacher's or administrator's request for a machine with no end date shows "From" the start time, "no end date"), or the submission time of a spec change.
   - **Operating System** (creation request) or **Change Type** (spec change).
   - **GPU**: the GPU mapping requested, or **Not requested**.
   - **Node / VMID**: for a pending creation request, the node the platform projects for it; for a spec change, the machine's VMID.
   - **Reason / Notes** from the requester. Long text is folded; click **Show more** to expand it.
2. The panel only shows the request you clicked. It never switches to another request on its own when the list refreshes; if the request leaves the list, the panel is cleared.
3. For a pending creation request, the page loads the resource assessment (**Loading resource assessment...**). If it cannot be built, an error is shown in red and the request cannot be approved. If the assessment finds that no node can host the request, the reason is written next to **Approve**.

![Look at a request (numbers match the steps above)](/manual-shots/en/request-review/s03.webp)

### Approve a creation request

1. Click the pending request and wait for the assessment to finish.
2. Optionally write the reason in **Review Notes**.
3. Click **Approve**. The button is only enabled once the assessment has finished and found enough capacity on a node for the whole usage window. When it is disabled, the reason is shown next to it: either no node can host this request for the window, or another approved request with an overlapping window can no longer be placed on any node (the message names that request).
4. On approval the platform reserves the projected node for that window, taking into account the other approved requests that overlap it. If the request asks for a GPU, only nodes that carry that GPU mapping and still have a free slot are considered.
5. What happens next:
   - If the window has already started, provisioning starts right away in the background.
   - Otherwise the scheduler creates the machine when the window starts. The requester follows it on [My Requests](/manual/my-requests) and the machine appears in [My Resources](/manual/my-resources).

![Approve a creation request (numbers match the steps above)](/manual-shots/en/request-review/s04.webp)

### Approve a spec change

1. Click the pending spec change. Optionally fill in **Review Notes**.
2. Click **Approve**. The platform checks that the extra CPU, memory and disk still fit the requester's quota.
3. A CPU, memory or disk change only takes effect after the requester clicks **Apply New Specs** on the machine's **Specifications** tab. Until then the request shows **Awaiting apply**. While it is applied the machine goes through shutdown → reconfigure → start.
4. An expiry date change takes effect as soon as you approve it. So does a change to no expiry: once approved, the machine no longer has an expiry date.
5. If the machine has been deleted, the panel says **This machine has been deleted and the request cannot be approved; please reject it.** and only **Reject** works.

![Approve a spec change (numbers match the steps above)](/manual-shots/en/request-review/s05.webp)

### Reject one request

1. Click the pending request.
2. Write the reason in **Review Notes** (optional, but it is what the requester sees).
3. Click **Reject**.

![Reject one request (numbers match the steps above)](/manual-shots/en/request-review/s06.webp)

### Reject several requests at once

1. Tick the checkbox next to each pending request. Only pending requests can be ticked. Hold Shift to tick a range, or use the select-all box in the batch bar.
2. The toolbar becomes a batch bar with **Approve** and **Reject**. Batch **Approve** works the same way as the steps below: it approves the requests one at a time, oldest first, so each placement sees the capacity the earlier ones reserved, and it skips spec changes whose machine has been deleted. A request that cannot be placed fails and stays ticked with the reason.
3. Click **Reject**. The dialog lists the requests to be rejected (up to five, then "and N more") and has one **Review Notes** field, saved on every request.
4. Click **Reject N**. A progress line shows how far it has got. Requests that failed stay ticked so you can try again.

![Reject several requests at once (numbers match the steps above)](/manual-shots/en/request-review/s07.webp)

### Check a past decision

1. Open the **Approved**, **Rejected**, **Expired** or **All** tab and click a request.
2. **Review Notes** shows your note and when it was reviewed, or **No notes entered**.
3. For an approved spec change, **Apply Result** shows **Specs applied** (with the time), **Applying (shutdown → reconfigure → start)**, **Waiting for the requester to click Apply**, or the error if applying failed.

![Check a past decision (numbers match the steps above)](/manual-shots/en/request-review/s08.webp)

### Approve a GPU change

A GPU change asks to give a VM a GPU, to change its GPU for another one, or to remove it. Users submit it from the machine's **Specifications** tab (see [Resource Detail](/manual/resource-detail)), and it is reviewed like other spec changes, with these differences.

1. Click the pending GPU change. **Change Type** reads **GPU**, **Spec / Summary** shows "GPU `<now>` → `<requested>`" ("None" when there is no GPU on that side), and **GPU** lists the GPUs requested.
2. **Node / VMID** shows two nodes, for example "pve-02 → pve-03", when the machine has to move to the node with that GPU: the node the machine is on now, and the node it will be moved to when the change is applied. Without a move it shows the VMID.
3. Click **Approve**. The platform checks again, with the machine as it is now, that the GPU still has a free slot and that the machine can still be moved; if not, the approval is refused and the message says why. The node to move to is worked out again at this point, so it can differ from the one shown before. GPU changes are not checked against quotas.
4. Once approved, the GPU's slot is reserved for the request and, when the machine has to move, so are the CPU, memory and disk it needs on the new node. The reservation does not expire: it lasts until the requester applies the change on the machine's **Specifications** tab or the request is cancelled, and until then the request shows **Awaiting apply**. The requester can cancel it too; to release a change nobody is going to apply, cancel it yourself with **Cancel Request** on that tab.
5. GPU changes an administrator made directly on a machine's **Specifications** tab are listed here too, already approved. The requester is the machine's owner; "Changed directly by an administrator (`<name>`)" follows the owner's name and replaces the reason. There was no review, so it has no **Review Notes** box.

![Approve a GPU change (numbers match the steps above)](/manual-shots/en/request-review/s09.webp)

## Fields and options

| Field | Meaning | Notes |
| --- | --- | --- |
| Pending Review | Waiting for a decision | Only status that can be approved, rejected or ticked |
| Approved | Approved by an administrator | Spec changes also show apply progress |
| Rejected | Rejected by an administrator | |
| Cancelled | Withdrawn by the requester | Appears under All |
| Expired | The usage window ended before the request was decided, or before a machine was created | Creation requests only |
| Review Notes | Your note to the requester | Optional; cleared when you pick another request |
| Node / VMID | Projected node (creation) or VMID (spec change) | The projected node comes from the assessment. A GPU change that moves the machine shows "current node → new node" instead |

## Limits and behaviour to know

- **Approve** stays disabled for a creation request while the assessment is loading, when it failed, or when no node has room for the window. In the last two cases the reason is shown next to the button.
- A creation request whose usage window has already ended cannot be approved.
- A request that someone else has already reviewed cannot be reviewed again; reload the list.
- Pending requests whose window ends without a decision are marked **Expired** automatically, and so are approved requests whose window ends before a machine is created.
- Spec change approval checks the requester's quota; GPU changes are not checked against quotas. When an administrator changes CPU, memory, disk or the expiry date directly on a machine's detail page, no request is created and nothing appears here; a direct expiry change also closes that machine's pending extension request, which then leaves **Pending**. A GPU change an administrator makes directly does create a request, already approved, so its progress can be followed here, on the owner's My Requests and in Background Jobs.
- A creation request with no end date, once approved, holds the node's resources and the requested GPU from its start time onward, and the resource assessment is calculated over that range. Before approving, make sure the machine really has to run long term.
- When an expiry is extended or removed, the approval is refused if someone else's approved GPU request, not started yet, falls in the added period; the message says from which day that request starts.

### Cancellation and direct changes

An administrator cancelling a direct GPU change preserves the original `reviewer_id` and `reviewed_at`. The request separately records `cancelled_by_id`, `cancelled_at` and `cancel_comment`, and the UI shows the canceller and cancellation details in their own section. For compatibility with older clients, the legacy `review_comment` is overwritten with the cancellation marker, so the original review note is not retained. Direct-specific confirmation is used for administrator cancellation; ordinary cancellation behavior is unchanged.

## Related

- [My Requests](/manual/my-requests) — where users submit creation requests and follow them
- [Resource Detail](/manual/resource-detail) — where users submit spec changes and apply them
- [Class Review](/manual/batch-review) — approving whole-class provisioning
- [GPU Management](/manual/gpu-management) — the GPU mappings requests refer to
- [Resource Scheduling](/manual/scheduler) — placement settings used by the assessment
- [Resource Policies](/manual/governance) — quotas checked on spec changes
