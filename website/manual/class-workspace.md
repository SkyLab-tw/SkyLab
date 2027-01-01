# Class workspace

The class workspace is where a teacher runs one class from set-up to the last session: the roster, the teaching environment, weekly content, provisioning, live monitoring of student machines and, once the class is active, AI Check. Sidebar: Teaching → Class Management, then open a class. Path: `/class-management/<classId>` and `/class-management/<classId>/<section>`.

## Who can use it

- **Teachers** can open the workspace of the classes they own.
- **Administrators** can open any class.
- Students cannot open this page; they see the published weeks of their classes on their own course page.

The page header shows the term and location, the class name, and a line with the number of students, the number of sessions and the weekly time slots (every one of them, for a class that meets more than once a week). The tabs under the header depend on the class status:

| Class status | Tabs |
| --- | --- |
| Being set up, waiting for review, provisioning, partly failed, archived | A step bar: **Class Overview**, **Add Students**, **Teaching Environment**, **Weekly Content**. A check mark means the step is set (students added, environment applied, at least one week has a topic). |
| Active (passed review and every machine built) | Plain tabs: **Class Overview**, **Add Students**, **Teaching Environment**, **Weekly Content**, **Class Monitoring**, **AI Check**. |

Opening an active class from the class list (without a section in the address) takes you straight to **Class Monitoring**; other classes open on **Class Overview**. Each tab has its own address (`/overview`, `/students`, `/machines`, `/weekly`, `/progress`, `/ai`), so a refresh or bookmark returns to the same tab.

When the window is too narrow for the whole tab bar of an active class, the tabs that do not fit (usually **Class Monitoring** and **AI Check**) move into **More** at the right end of the bar; open **More** to choose one. This happens sooner in English, where the tab names are longer. The tab you are on always stays on the bar.

## Before you start

- Create the class first in [Class setup](/manual/class-setup); the workspace opens for an existing class.
- Besides student accounts, other teachers' accounts can be added by email or CSV and become students of this class; administrator accounts, the teacher who owns the class, and accounts that are deactivated, deleted, still awaiting an administrator's approval or rejected cannot be added. While the class is being set up, students who have not registered yet can be added in advance; students added late, once the class is active, must have finished registering (see [Add students](#add-students)).
- At least one published course environment must exist (see [Teaching Environments](/manual/course-templates)), or you create one from the **Teaching Environment** tab.

## Step by step

### Read the class overview

1. Open the **Class Overview** tab.
2. The status card at the top tells you where the class is and what to do next:
   - **N setup items remaining** — the checklist below it shows **Student list** and **Teaching environment** as **Done** or **Pending**. The button takes you to the missing step (**Add students** or **Choose course environment**).
   - **Waiting for provisioning review** — settings are locked and an administrator must approve the build.
   - **Building the environment for the whole class** — the page refreshes the build progress on its own; each provisioning job shows its status and how many machines succeeded or failed.
   - **Some machines or network settings failed** — see [Recover from a partly failed build](#recover-from-a-partly-failed-build).
   - **Class is ready** — the class is active.
   - **Class has ended** — the class is archived.
3. The **This week's class** (or **Next class**, **Current week**, **Final week**) card shows the week number (with the day, for a class that meets more than once a week), topic, date and file count. **View all weeks** opens **Weekly Content**.
4. The machine row shows either how many machines will be provisioned (before submission) or how many are ready (after). Click it to open **Teaching Environment**.
5. Expand **Class info** to see the **Course period**, the **Boot lead time** before class and the **Shutdown after class** grace period.

![Read the class overview (numbers match the steps above)](/manual-shots/en/class-workspace/s01.webp)

### Edit the class and schedule

Available only while the class is still being set up (before you submit for provisioning).

1. Click the **⋯** button at the top right and choose **Edit class & schedule**.
2. Change the class information (**Class name**, **Term**, **Class location**, **Start date**, **End date**) or the **Fixed class schedule** (**Weekly time slots**, **Boot lead time**, **Shutdown after class**). Each row under **Weekly time slots** is one weekly meeting with its day, start time and end time: **Add time slot** adds a row, and the **×** at the end of a row removes it.
3. Click **Save changes**.

![Edit the class and schedule (numbers match the steps above)](/manual-shots/en/class-workspace/s02.webp)

### Add students

While the class is being set up, you can change the roster freely. Submitting for provisioning locks it: the **Import CSV**, **Import from group** and **Add students** buttons are no longer shown, and **Machines have been requested, so the roster is locked** appears instead. Once the class is active, you can still add students late by email (see "Add students after the class is active" at the end of this section).

**Build a set of machines for the teacher too**, above the roster, decides whether the teacher who owns the class also gets a set of machines identical to the students'. It is ticked by default when the class is created, and a change is saved right away. The set does not count as a student, but it is included in the number of machines the class builds. After you submit for provisioning the box is no longer shown; if the class has a teacher's set, the roster heading notes **including the teacher's set** next to the machine count.

To paste email addresses:

1. Open **Add Students** and click **Add students** (when the roster is empty, the button is in the middle of the list).
2. Enter the emails, separated by commas or line breaks.
3. Click **Add students**. A notice reports how many students were added, which accounts were not found, and which can't be added (administrator accounts, or the teacher who owns this class), as well as values that are not valid emails and accounts that can't be used right now (deactivated, deleted, still awaiting approval or rejected, with the reason).

To import a CSV file:

1. Click **Import CSV** and choose a `.csv` file.
2. The first column of each row is read as an email or a student ID. A bare student ID gets the student email domain that the administrator set (without one, use full email addresses); a header row named `email`, `學號` or `帳號` is skipped.
3. A notice reports how many were added, how many accounts don't exist and how many can't be added.

When students have not registered yet (for example, you need the machines ready before the first class): emails without an account stay in the **Add students** dialog and **N emails have no account yet** appears; when you import a CSV, those emails are brought into the same dialog. Check that the emails are spelled correctly, then click **Add to roster now**. The students are added to the roster, marked **Not registered**, and their machines are built as usual. Once a student registers or signs in with the same email, they can use their machines right away. The same notes apply as in [Class setup](/manual/class-setup#students-not-registered).

Add students after the class is active (for example, a student who joins after the add/drop period):

- The roster shows **Roster locked; you can add N more students late** (administrators see **Roster locked; you can still add students late**). Click **Add students**, enter the emails, then click **Add and build machines**. A notice reports how many were added (**Added N students; building their machines**) and which accounts were not found or can't be added.
- Each student you add gets a set of machines identical to their classmates' right away, without administrator review. A student added late can't be removed afterwards, so check the emails before you add them.
- Only accounts that have finished registering can be added late. An email with no account, or whose account has not finished registering (for example, another class added the email to its roster in advance and the student has not registered yet), is listed as not found and is not added; ask the student to register first, then add them again. Other teachers' accounts can be added late too; administrator accounts and the teacher who owns the class cannot. Accounts that are deactivated, deleted, still awaiting approval or rejected are not added late either, no machines are built for them, and the notice says why.
- On the roster, a student added late is marked **Added late**, and the **Machines** column shows **Building N/M** until all of their machines are built. Once they are built, their network settings (such as the firewall) still have to be applied; meanwhile the column shows **Setting up network**, and the student shows as ready only after that finishes. If a machine could not be built, it shows **Failed N/M**; if the machines were built but their network settings (such as the firewall) could not be applied, it shows **Network settings failed**. In either case, click **Retry**: only that student is processed again, and it does not use up another late addition. If a build makes no progress for 30 minutes (for example, because the build service stopped), the system marks it as failed automatically within about a minute, and you can then retry it the same way.
- The machines are built powered off. During class time, the system starts them within about a minute; outside class time they stay off, and from then on they follow the class schedule like their classmates' machines.
- How many students can be added late to a class is limited by an administrator in [Resource Policies](/manual/governance) (5 by default). Every student added late to the class counts, whoever added them. When the limit is used up, the roster shows **Late-addition limit (N) reached; contact an administrator** and **Add students** is disabled; to add more, ask an administrator to add them for you. When the limit is set to 0, the roster shows **Only administrators can add students late to this class** instead. Administrators are not bound by the limit.
- The build progress and **Retry** are shown only while the class is active; after the class is archived, a student added late keeps only the **Added late** mark. **Import CSV**, **Import from group**, removing students and **Build a set of machines for the teacher too** remain available only while the class is being set up.

![Add students (numbers match the steps above)](/manual-shots/en/class-workspace/s03.webp)

### Import students from a group

1. Click **Import from group**.
2. Choose a group an administrator has set up (for example one school class); the menu shows how many students each group has.
3. Click **Import**. The group's current students are added and anyone already on the roster is skipped. Teacher or administrator accounts in the group are listed in the notice and not added. Student accounts that are deactivated, still awaiting approval or rejected are not added either, and the notice says why.

The import copies the group as it is now: later changes to the group, or deleting it, do not change this class.

![Import students from a group (numbers match the steps above)](/manual-shots/en/class-workspace/s04.webp)

### Find and remove students

1. Type a name or email in the search box above the list to filter it.
2. To remove one student, click the remove button at the right of the row and confirm.
3. To remove several, tick their check boxes (or the box in the header to select every visible row). The search bar turns into a batch bar; click **Remove** and confirm. If some removals fail, the failed students stay selected so you can retry.

Each row shows the student, the **VMID** of their class machines, the **Machines** column (how many of their machines are ready, or **Not built yet**) and the **Joined** date.

![Find and remove students (numbers match the steps above)](/manual-shots/en/class-workspace/s05.webp)

### Choose the teaching environment

1. Open **Teaching Environment**. While the class is being set up, the **Choose a Published Course Environment** card lists every published course environment.
2. Click a card to apply it. Every student gets the same set of machines.
3. If an environment contains a machine that is not yet bound to an available machine template or base image, it cannot be applied and a message names the machine.
4. If none fits, click **Create new course environment**. The course environment editor opens; after you publish, you return here with the new environment marked as suggested. Click it to apply.
5. Below the cards, the **Machines and topology** card shows how many machines each student gets, the number of links between machines and the number of public services.

![Choose the teaching environment (numbers match the steps above)](/manual-shots/en/class-workspace/s06.webp)

### Read the applied environment

After you submit for provisioning, the environment is locked (**Settings locked**) and the tab shows:

- **Per student** (machine count), **Students**, the CPU, memory and disk **Per student**, and the same for the **Whole class** — the whole-class figure is what the course will consume, and it includes the teacher's set when there is one.
- The public services the environment declares. Each student gets their own URL or their own external port, and sees the connection details on the course page once the class starts.
- A read-only topology canvas. Click a line to see its port details; click **Internet Lines** at the top left to show each machine's outbound internet connection. The legend shows **Inbound**, **Outbound** and **Internal** lines.

![Read the applied environment](/manual-shots/en/class-workspace/s07.webp)

### Submit for provisioning

1. Make sure the roster and the teaching environment are set. The status card runs a capacity check and shows the machines, CPU, memory, disk and IP addresses the class needs.
2. If the check passes, click **Confirm and submit for provisioning**. If it does not pass, the card lists the issues and the button stays disabled.
3. Confirm **Submit for review**. The roster, course environment and schedule are locked and the request goes to an administrator (see [Class Review](/manual/batch-review)). Once the class is active, students can still be added late (see [Add students](#add-students)).
4. After approval, the class shows **Building the environment for the whole class** until this round of building ends, even if some machines have already failed. If any machine failed, the card then changes to **Some machines or network settings failed**; see [Recover from a partly failed build](#recover-from-a-partly-failed-build).

![Submit for provisioning (numbers match the steps above)](/manual-shots/en/class-workspace/s08.webp)

### Recover from a partly failed build

When the status card says **Some machines or network settings failed**:

1. Click **Retry failed items** to resubmit only the students whose machines aren't complete. The resubmitted machines go to an administrator for review again and are built once approved. If the retry finishes the class, it becomes active.
2. If no machine was created at all, you can instead click **Unlock and return to editing** and confirm **Release and return**. Reserved capacity and IP addresses are released and you can change the students, environment or schedule and submit again.

![Recover from a partly failed build (numbers match the steps above)](/manual-shots/en/class-workspace/s09.webp)

While machines are still being built, the card keeps showing **Building the environment for the whole class** and there is no retry button, even if the failed count on a provisioning job is already above zero. **Retry failed items** appears after every machine in this round has finished. If your page is out of date and you click it while machines are still being built, the retry is refused with "Machines for this class are still being created. Wait for this round to finish, then retry."

If a machine failed partway through (for example, creating it timed out or the connection to PVE dropped), a half-built machine may still be on PVE and hold the student's reserved IP address. The platform removes the leftover and frees the address by itself, usually within 10 to 20 minutes, or longer if PVE is still working on the machine or cannot be reached. If the retry runs before then, that student's machine fails again; wait a while and retry once more. If it still fails, contact an administrator.

### Edit weekly content

1. Open **Weekly Content**. Every class session from the schedule is one row. A class that meets more than once a week has a row for each session, labelled with its week and day (for example **Week 3 · Tue**). The top right shows how many of the rows students can currently see.
2. Type the **Topic / task** for the week. This is the title students see on the course page.
3. Drag files into **Task files** or click to choose them. Each file is saved to the server as soon as its upload finishes. Click **×** next to a file name to move it to the [Recycle Bin](/manual/recycle-bin) immediately; a message reads **Moved "`<file name>`" to the Recycle Bin; you can restore it within 30 days**, and a restored file returns to its week.
4. Switch the week between **Draft** and **Publish**. Students only see a published week's topic and files; once you publish and save, students on the roster see it right away, without waiting for the machines to be built and whatever the class date is. If the topic is empty when you click **Publish**, the topic field is highlighted and you are asked to add one first.
5. Click **Save weekly content**. Topics and publishing status are stored only when you save; if you switch tabs or leave the page with unsaved changes, you are asked to confirm first, and leaving without saving loses them (uploaded files are already stored). A published week with an empty topic cannot be saved.

![Edit weekly content (numbers match the steps above)](/manual-shots/en/class-workspace/s10.webp)

### Monitor the class

**Class Monitoring** is available only when the class is active. Before that, the tab shows a locked notice.

1. The **Student Usage Heatmap** updates every 10 seconds. The badge at the top right shows **Updates every 10 seconds**, **Loading live data** or **Update failed**.
2. If each student has several machines, click a machine's name on the left (the name it has in the teaching environment) to choose which one to look at. Switch the metric between **CPU** and **RAM** on the right.
3. The summary shows how many machines are **Powered on**, the **Average** usage and how many students are under **High load**.
4. Each tile is one student (seat number and name). Darker means busier; light red is high load (80% or more); a dashed border means powered off; a dotted border means no data yet. Hover a tile to see the email, machine and value.
5. The **Needs attention** list shows students under high load (highest first) and students whose machine is off while others are on. If every machine is off, it shows a single note instead.

![Monitor the class (numbers match the steps above)](/manual-shots/en/class-workspace/s11.webp)

### Open a student's machine

1. In the heatmap or the **Needs attention** list, click a running student machine.
2. For a VM, a live view of the student's desktop opens. Click **Take control** to use the keyboard and mouse on the student's screen, and **Release control** to give it back. Use **Fullscreen** if needed.
3. For an LXC container, a terminal to the container opens. It is the same terminal the student is using: you see what is on the student's screen, and what you type appears there too.
4. Close the window when you are done; control is released automatically when the view closes.

![Open a student's machine (numbers match the steps above)](/manual-shots/en/class-workspace/s12.webp)

### Broadcast a demo to the class

1. In **Demo broadcast**, pick one of your own running VMs from the drop-down. If none is running, the drop-down says no VM is available.
2. The VM's screen is broadcast to the class. The broadcast continues while you switch to other tabs.
3. Click **End broadcast** to stop it.

![Broadcast a demo to the class (numbers match the steps above)](/manual-shots/en/class-workspace/s13.webp)

### Start or shut down the whole class

1. In **Class power**, click **Start all** or **Shut down all**. The count includes every class machine, including your own teacher set.
2. **Shut down all** asks for confirmation first, because students may lose unsaved work.
3. The commands are sent in batches; progress is shown next to the buttons, and a notice reports how many succeeded or failed.

![Start or shut down the whole class (numbers match the steps above)](/manual-shots/en/class-workspace/s14.webp)

### Extend the class

1. Click **⋯** → **Extend**.
2. In **Extend the course**, pick a new **Extend class end date** later than the current end date.
3. Click **Extend**. New sessions are added to the schedule and the machines' expiry dates are pushed back to the new end date. Machines that were queued for deletion after expiring are taken out of the queue; a machine whose deletion has already started can't be kept and is left as it is.

![Extend the class (numbers match the steps above)](/manual-shots/en/class-workspace/s15.webp)

### Archive the class and reclaim machines

1. Click **⋯** → **Archive and reclaim**.
2. Confirm. Future scheduling stops, unfinished provisioning is cancelled and every machine in the class is reclaimed; reclaimed machines are deleted right away and skip the Recycle Bin. The class and course records are kept.
3. If some resources could not be submitted for reclamation, the status card shows **Retry reclamation**. Click it to resubmit the remaining resources. Machines with an open mining incident are kept until an administrator has reviewed it, then reclaimed automatically; a notice tells you how many.

After archiving, the **⋯** menu disappears and the schedule, roster and machines can no longer be changed; **Weekly Content** stays editable (add topics, upload or delete files, switch publishing), and students see the updates.

![Archive the class and reclaim machines (numbers match the steps above)](/manual-shots/en/class-workspace/s16.webp)

## Fields and options

| Field | Meaning | Notes |
| --- | --- | --- |
| Boot lead time | How early the class machines start before class | Options: **Boot on time**, 5, 10, 15 or 30 minutes early |
| Shutdown after class | Grace period before machines shut down after class | Options: **At class end**, 10, 30 or 60 minutes after |
| Emails (Add students) | Student emails, separated by commas or line breaks | Other teachers' accounts are accepted; administrator accounts, the teacher who owns this class, and deactivated accounts or registrations not yet approved are not; while the class is being set up, emails without an account need a separate click on **Add to roster now**; once the class is active, only registered accounts can be added late, they can't be removed, and their number is limited |
| CSV file | First column: email or student ID | Maximum 1 MB; UTF-8 or Big5 |
| Group (Import from group) | A group set up by an administrator | Only its usable student accounts are added |
| Topic / task | Title of the week shown to students | Required before a week can be published |
| Task files | Files attached to the week | Up to 100 MB per file |
| Draft / Publish | Whether students can see the week | Saved with **Save weekly content** |
| Extend class end date | New end date | Must be later than the current end date |

## Limits and behaviour to know

- Students can be imported or removed only while the class is being set up. Submitting for provisioning locks the roster, the environment and the schedule. Once the class is active, students can only be added late by email, and students added late cannot be removed.
- A student marked **Not registered** still gets machines; the mark disappears once they finish registering with the same email. Students cannot be removed after you submit for provisioning, so check those emails for typos first.
- Adding students late is all or nothing: if capacity or IP addresses run short (only the cluster the class already uses counts), the whole addition is refused and the roster stays as it was.
- **Edit class & schedule** is only in the menu before you submit for provisioning; **Extend** and **Archive and reclaim** are available until the class is archived.
- The course period (start to end, including extensions) can be at most 104 weeks.
- A class has 1 to 7 weekly time slots; two time slots on the same day cannot overlap, and the course period must contain at least one class day.
- Week 1 is the calendar week (Monday to Sunday) of the first session. In a class that meets more than once a week, the sessions of one calendar week share a week number, and each has its own topic, files, publishing status and AI Check.
- Changing the dates or the time slots in **Edit class & schedule** regenerates the sessions. Each time slot keeps its sessions in order: its first session stays its first session, its second stays its second, and so on, with their topics, files, publishing status and AI Check; only their dates and week numbers change. Week numbers are counted again from the first session, so adding, removing or moving a time slot can change the week number shown on the sessions of the other time slots, but not their dates or content. A new time slot, or one that now meets more often, gets empty sessions. When a time slot now meets fewer times (for example after a shorter period or a move to another day), its last sessions no longer fit, and a removed time slot loses all of its sessions. These are deleted when they are still empty; when any of them already has a topic, files, a published status or an AI Check, the change is refused and the dates of those sessions are listed. The change is also refused, with the dates listed, while task files or AI checks of those sessions are still in the [Recycle Bin](/manual/recycle-bin); restore them or delete them forever there first, then change the schedule.
- **Class Monitoring** and **AI Check** open only after the class passes review and every student's machines are built.
- **Start all** and **Shut down all** work only while the class is active. Machines started outside class time shut down automatically when the practice time is up.
- While a class is waiting for review or provisioning, the page refreshes itself every few seconds.
- A live view of a student's machine is closed on the server when you close the window or leave the page.

## Related

- [Class Management](/manual/class-management) — the list of your classes
- [Class setup](/manual/class-setup) — create a new class
- [Teaching Environments](/manual/course-templates) — build and publish the course environment a class uses
- [AI Check](/manual/ai-judge) — the class's **AI Check** tab
- [Class Review](/manual/batch-review) — where administrators approve class provisioning
- [Courses](/manual/courses) — what students see for their classes
- [Multi-machine environment SOP](/guides/multi-machine-environment-sop) — designing multi-machine teaching environments
