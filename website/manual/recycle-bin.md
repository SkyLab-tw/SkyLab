# Recycle Bin

Machines, templates, backups, teaching environments, files and the other things you delete or remove in SkyLab don't disappear right away. They move to the Recycle Bin and stay there for 30 days. During that time you can **Restore** an item to where it was, or **Delete forever**; after 30 days the platform deletes it permanently by itself. Deletions the platform carries out on its own (for example reclaiming a machine that expired, reclaiming machines when a class is archived, ending a quick practice) don't come here. Sidebar: click **Recycle Bin** near the bottom of the sidebar (it is on every page). Path: `/recycle-bin`.

## Who can use it

Every signed-in user: students, teachers and administrators.

- Everyone sees only the items **they deleted themselves**, and only they can restore them or delete them forever.
- When someone else deletes your thing, the item is in the Recycle Bin of the person who deleted it and of the administrators, not in yours. For example, if an administrator deletes a student's machine from [Resource Management](/manual/resource-management), the machine is not in the student's Recycle Bin.
- **Administrators** see the items everyone deleted, with an extra **Deleted by** column, and can restore or delete forever any of them.
- Items whose source is **User**, **User group** or **User feedback** are seen by administrators only.

## Before you start

- These are the things that go to the Recycle Bin when you delete or remove them: machines on [My Resources](/manual/my-resources) and [Resource Management](/manual/resource-management), templates and their attachments on [Templates](/manual/templates), backups on the **Backups** tab of [Resource Detail](/manual/resource-detail), [teaching environments](/manual/course-templates) and their documents, task files in the weekly content of the [class workspace](/manual/class-workspace), and checks and check scripts in [AI Check](/manual/ai-judge); for administrators, also the accounts and groups deleted on [User Management](/manual/admin-users) and the feedback deleted on the **User Feedback** page. Accounts that users delete themselves on [Account Settings](/manual/account) come here too, for an administrator to handle.
- Some deletions still happen right away and skip the Recycle Bin; see [Limits and behaviour to know](#limits-and-behaviour-to-know) below.
- The list refreshes every 30 seconds; you don't need to reload the page.

## Step by step

### Read the list

Each row is one deleted item, with the most recent deletion at the top.

1. **Name**: the name of the deleted item. The small text underneath adds detail, such as a machine's `VMID 10288`, the template an attachment belongs to, or "class name · class date" for a task file. For a machine deleted on someone else's behalf, the owner's name follows the VMID.
2. **Source**: a coloured badge that tells which feature the item was deleted from (see [What restoring and deleting forever do for each source](#what-restoring-and-deleting-forever-do-for-each-source) below).
3. **Deleted by**: who pressed Delete. Only administrators see this column; hover over a name to see the email address.
4. **Deleted at**. When the window is not wide enough, it moves under **Remaining** as "Deleted `<date>`". An administrator's list, which has the extra **Deleted by** column, often shows it this way, as in the picture.
5. **Remaining**: how many days are left before the item is deleted permanently, such as "29 days left", or "Less than 1 day" in its last day. With 3 days or less left, the text turns to the warning colour. Hover over it to see the exact time it will be deleted permanently.
6. **Actions**: the **Restore** and **Delete forever** buttons.

In a narrower window, **Deleted by** and then **Source** also move under the name. When the Recycle Bin holds nothing, the page shows "The Recycle Bin is empty" and "Deleted items stay here for 30 days, then they are deleted permanently."

![Read the list (numbers match the steps above)](/manual-shots/en/recycle-bin/s01.webp)

### Show one source only

1. Open the **Source** menu in the toolbar. The first entry is **All (`<n>`)**; under it are the sources the Recycle Bin holds right now, each with its number of items.
2. Choose a source and the list shows only that source's items. Choose **All** to see everything again. When the last item of the source you chose is restored or deleted forever, the menu goes back to **All** by itself.

![Show one source only (numbers match the steps above)](/manual-shots/en/recycle-bin/s02.webp)

### Restore an item

1. Click **Restore** on the item's row. Restoring doesn't ask for confirmation.
2. A message reads **Restored**, the row leaves the list, and the item is back where it was. For example, a restored machine shows up again on My Resources with the same IP address and public services as before, but it is not started. For a machine that has expired or will be deleted soon, a warning appears instead of **Restored**; see below.

If the item can't go back, a message explains why and the item stays in the Recycle Bin. For example, a group can't be restored while a new group has the same name. See the [table below](#what-restoring-and-deleting-forever-do-for-each-source) for what each source needs.

While expiry reclamation is turned on, a restored machine that has already expired is not deleted right away. It is kept for a new period that starts when you restore it: the longer of **Deletion Grace Period (days)** and **Warn Before Expiry (days)** on [Resource Policies](/manual/governance), 7 days by default. A machine that has not expired yet, but would be deleted before the **Warn Before Expiry (days)** time is up, is kept for at least that many days. In both cases:

- The warning you see when you restore it gives the expiry date and says in how many days, at the earliest, the machine may be permanently deleted. It stays on screen longer than other messages.
- The machine's owner is emailed.
- To keep the machine, request an extension before that time; see [Request an expiry extension](/manual/resource-detail#request-an-expiry-extension). Otherwise the platform deletes it permanently, and this time it does not go to the Recycle Bin.

The **Undo** button on the message shown right after a deletion restores items the same way and shows the same warnings.

![Restore an item (numbers match the steps above)](/manual-shots/en/recycle-bin/s03.webp)

### Delete an item forever

1. Click **Delete forever** on the item's row.
2. The confirmation dialog is titled **Delete “`<name>`” forever?**. For a machine it says "The machine will be deleted from PVE, and its disks, IP address and backups will be cleared with it. This can't be undone."; for other items it says "Once deleted permanently, it can't be restored." Click **Delete forever** if you are sure.
3. A message reads **Deleted permanently** and the row leaves the list. Deleting a machine forever queues its deletion; you can follow the removal from PVE on the [Background Jobs](/manual/jobs) page. If it can't be queued, the machine returns to its machine list.

![Delete an item forever (numbers match the steps above)](/manual-shots/en/recycle-bin/s04.webp)

### Restore or delete several items at once

1. Tick the checkbox at the start of each row, or tick the header checkbox to select every item currently listed. Hold Shift while clicking to select a range. Once at least one item is ticked, clicking a row ticks it too.
2. The toolbar turns into a batch bar that shows "`<n>` selected", with **Restore** and **Delete forever** on the right.
3. **Delete forever** asks for confirmation first. The dialog gives the number of items and lists their names (up to five, then "and `<n>` more"); when the selection includes machines, it also warns that they will be deleted from PVE and that their disks, IP addresses and backups will be cleared with them. Click **Delete `<n>` forever** if you are sure. **Restore** doesn't ask for confirmation.
4. The items are handled one at a time, and the batch bar shows the progress, for example "Restoring… 1 / 3". One failure doesn't stop the others. When it finishes, the selection is cleared and a message says how many items were handled; if some failed, it gives the number that succeeded and the number that failed, with the reason of the first failure. If some of the restored machines have expired or will be deleted soon, a separate warning says how many need an extension and lists them (up to five, then "and `<n>` more").
5. Click × next to the count (**Clear selection**), or press Esc, to leave the batch bar.

![Restore or delete several items at once (numbers match the steps above)](/manual-shots/en/recycle-bin/s05.webp)

## Fields and options

| Field | Meaning | Notes |
| --- | --- | --- |
| Name | The deleted item's name and detail line | The detail depends on the source: a VMID, the template or teaching environment it belongs to, a class name and date, an account's email and so on |
| Source | Which feature the item was deleted from | Machine, Template, Template attachment, Backup, Teaching environment, Environment document, Task file, User group, User, User feedback, AI Check, Check script |
| Deleted by | Who pressed Delete | Administrators only; hover to see the email address |
| Deleted at | When the item moved to the Recycle Bin | Moves under **Remaining** in a narrow window |
| Remaining | Whole days left before the item is deleted permanently | Warning colour at 3 days or less; hover to see the exact time |
| Source (toolbar) | Show only one source's items | Lists only the sources the Recycle Bin holds now, each with its count |

## What restoring and deleting forever do for each source

| Source | While in the Recycle Bin | On restore | On delete forever |
| --- | --- | --- | --- |
| Machine ([My Resources](/manual/my-resources), [Resource Management](/manual/resource-management)) | The machine is shut down and stays on PVE as it was: disks, VMID, IP address, and the NAT and reverse proxy rules that publish it are all kept. It disappears from every list and can't be started, connected to or reconfigured, not even by an administrator or the people it is shared with. Its quota, disks and IP address still count against the owner. A pending spec change or extension request for the machine is kept, but can be approved only after the machine is restored; no new requests can be submitted in the meantime | The machine returns to the lists with the same IP address and public services, and its original request record comes back too; it is not started. A machine that has already expired is kept for a new period, and is deleted permanently afterwards unless its expiry is extended (see [Restore an item](#restore-an-item)) | Its deletion is queued: the machine is deleted from PVE, its disks, IP address and backups (including any in the Recycle Bin) are cleared, and the quota is released. Progress is on [Background Jobs](/manual/jobs) |
| Template ([Templates](/manual/templates)) | It disappears from the template list, the request form and the clone menus; the template machine and its disk stay on PVE | The template returns to the list and can be used as before | The template machine and its disk are deleted from PVE in the background, together with its attachments; progress is on [Background Jobs](/manual/jobs). The reasons for refusing a deletion (machines made from it still exist, and so on) are checked again, and the deletion is refused if one applies. If the background deletion fails, the template returns to the template list with the error |
| Template attachment (the template's edit dialog) | The file is kept | The template must still exist (not deleted forever), and it must not already have the maximum number of attachments | The file is deleted |
| Backup (the **Backups** tab of [Resource Detail](/manual/resource-detail)) | The backup file stays on PVE's backup storage but leaves the backup list and can't be used to restore the machine; it still counts toward the machine's backup limit | It returns to the backup list | The backup file is deleted. This is refused while a backup or restore of the machine is running; try again later |
| Teaching environment ([Teaching Environments](/manual/course-templates)) | It disappears from the list | It returns to the list | It is deleted together with its versions and all its documents, including those still in the Recycle Bin |
| Environment document (a teaching environment's **Documents**) | The file is kept | It returns to its teaching environment | The file is deleted |
| Task file (weekly content in the [class workspace](/manual/class-workspace)) | The file is kept. The detail line reads "class name · class date" | It returns to the meeting it came from | The file is deleted |
| User group ([User Management](/manual/admin-users), administrators) | The member list is kept. The group's name is free, so a new group can take the same name | The group comes back with its members. If a group with the same name exists, restoring is refused and nothing is renamed for you: rename or delete the new group first | The group and its member list are deleted |
| User (deleting on [User Management](/manual/admin-users), or deleting your own account on [Account Settings](/manual/account); administrators) | The account is disabled and can't sign in, and its AI API keys are revoked; usage, request and audit records are kept, and the email address can't register again | The account goes back to the state it had before it was deleted (an account that was already disabled stays disabled). Revoked AI API keys don't come back, and the account is not put back on the rosters of classes still being set up that it was removed from | The account can no longer be restored; its data and records are still kept, and the email address still can't register again |
| User feedback (the **User Feedback** page, administrators) | Its images are kept and still use the storage space for feedback images | It returns to the feedback list | The feedback and its images are deleted, freeing the space |
| AI Check, Check script ([AI Check](/manual/ai-judge)) | A check is kept together with its check scripts and results; its week becomes empty, so a new check can be created for it | It can't be restored once its week has a new check; in other cases where it can't go back, a message explains why | It is deleted together with its check scripts and results |

## Limits and behaviour to know

- The retention period is fixed at 30 days and can't be changed. Items that reach 30 days are deleted permanently by the platform, with the same result as **Delete forever**.
- Deletions the platform carries out on its own skip the Recycle Bin and happen right away: reclaiming machines that expired, reclaiming machines when a class is archived, reclaiming a student's machines when the student is removed from a class, cleaning up records of machines that no longer exist on PVE, and ending a quick practice.
- These have no Recycle Bin and are still deleted right away, which can't be undone: snapshots, firewall rules, public services (reverse proxy), DNS records, GPU mappings, PVE connections, the IP subnet, WireGuard configs, SSH keys, quotas, shares, push subscriptions, AI API keys, cancelled requests, archived classes, ended quick practices, converting a machine to a template, and the items in an AI Check checklist.
- Two kinds of machine deletion are exceptions and are also immediate and permanent: leftover records of machines whose creation failed and that don't actually exist on PVE, and machines an administrator deletes on Resource Management that the platform has no record of (they exist only on PVE).
- An account that still owns machines, including machines in the Recycle Bin, can't be deleted. A PVE connection that still has machines, including machines in the Recycle Bin, can't be deleted either.
- Class and quick practice machines can't be deleted one by one. The platform reclaims them when a class is archived, when a student is removed from a class or when a quick practice ends, and they skip the Recycle Bin.
- When a timetable change would drop some class meetings and those meetings still have task files or AI checks in the Recycle Bin, the change is refused and the dates of those meetings are listed. Restore them or delete them forever first, then change the timetable.
- Moving an item to the Recycle Bin, restoring it and deleting it forever are all recorded in the audit log (see [Audit Log](/manual/audit)).

## Common questions

### I deleted a machine. Why didn't my quota go back up?

A machine in the Recycle Bin is still on PVE as it was, so it still uses your quota, disk space and IP address until it is deleted forever (or the 30 days are up). If your quota is full and you want to replace an old machine with a new one, delete it and then click **Delete forever** for it in the Recycle Bin.

### Why can't I find something that was deleted?

- Someone else deleted it: only the person who deleted it and the administrators see the item. For example, if an administrator deleted your machine, it isn't in your Recycle Bin; contact an administrator.
- The platform deleted it: deletions the platform carries out, such as reclaiming expired machines, archiving a class or ending a quick practice, don't come to the Recycle Bin.
- More than 30 days have passed: the item has been deleted permanently.
- That kind of thing has no Recycle Bin, such as snapshots or firewall rules (see [Limits and behaviour to know](#limits-and-behaviour-to-know)).

### Why was a restore refused?

When an item can't go back, a message explains why and the item stays in the Recycle Bin. Common cases:

- User group: a new group already has the same name. A group in the Recycle Bin doesn't hold on to its name, so a group with that name can be created in the meantime; to restore the old one, rename or delete the new group first.
- Template attachment: the template it belongs to has been deleted forever, or the template already has the maximum number of attachments.

### Why didn't some deletions go to the Recycle Bin?

Deletions the platform carries out on its own, the things that have no Recycle Bin (snapshots, firewall rules and so on), and two kinds of machine deletion are still immediate. See [Limits and behaviour to know](#limits-and-behaviour-to-know) for the full list.

### Why is my restored machine shut down?

A machine is shut down when it moves to the Recycle Bin, and restoring it doesn't start it. On [My Resources](/manual/my-resources), click **Start & Enter**, or choose **Start** in the power menu. If the machine is past its expiry date, the platform shuts it down again each time it is started; if its approved time window has ended, it can't be started at all. In both cases, request an extension first.

### Can I restore my own deleted account?

No. Once an account is deleted it can't sign in, so only an administrator can restore it from the Recycle Bin within the 30 days. The account goes back to the state it had before, but revoked AI API keys don't come back; request new ones.

## Related

- [My Resources](/manual/my-resources) — delete your own machines
- [Resource Management](/manual/resource-management) — administrators delete machines across the platform
- [Templates](/manual/templates) — delete templates and attachments
- [Background Jobs](/manual/jobs) — progress of deleting machines and templates forever
- [User Management](/manual/admin-users) — delete accounts and groups
