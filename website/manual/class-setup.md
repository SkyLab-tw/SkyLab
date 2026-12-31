# Create Class

Class setup is a five-step wizard that creates a class: its fixed weekly schedule, the student roster, the teaching environment every student gets, optional weekly topics, and a final capacity check before you submit the class for provisioning. Sidebar: Teaching → Class Management → **Create class**. Path: `/class-setup` (a saved draft continues at `/class-setup?classId=<id>&step=<n>`).

## Who can use it

- **Teachers** create and set up their own classes.
- **Administrators** can do the same, and can open any class's draft.
- Students cannot open this page; opening the address sends them back to the home page.

## Before you start

- Student accounts and other teachers' accounts can both be added to the roster (a teacher can be a student in another teacher's class, for example in teacher training). Administrator accounts, the teacher who owns the class, and accounts that are deactivated, deleted, still awaiting an administrator's approval or rejected are not added. Students who have not registered yet are fine: you can add their emails to the roster first, their machines are built as usual, and they use them as soon as they register (see [When students have not registered yet](#students-not-registered) in step 2).
- You need a published teaching environment offered for formal courses. If there is none, you can create one from step 3 (see [Teaching Environments](/manual/course-templates)).

## Step by step

### Move through the wizard

1. The step bar at the top shows **Class & Schedule**, **Student List**, **Teaching Environment**, **Weekly Tasks** and **Confirm Creation**. A check mark means that step is saved on the server.
2. Each step is saved only when you click **Save and continue**. **Previous** goes back one step.
3. Class, students and teaching environment are required; later steps stay locked until they are saved. **Weekly Tasks** is optional, so once the required steps are saved you can go straight to **Confirm Creation**.
4. If you switch steps (with **Previous** or the step bar) while the current step has unsaved changes, you are asked to confirm and the changes are discarded.
5. On steps 1–4, the **Class draft** panel shows each step's progress, the **Estimated machines** (students × machines per student, plus the teacher's set when **Build a set of machines for the teacher too** is ticked) and **Ready to provision N/2 complete**. Click a row to jump to any unlocked step.
6. **Back to class management** leaves the wizard. Saved steps stay as a draft in [Class Management](/manual/class-management).

![Move through the wizard (numbers match the steps above)](/manual-shots/en/class-setup/s01.webp)

### Step 1: Class and schedule

1. Enter the **Class name** (required).
2. Enter the **Class location**; it is shown on students' daily schedule.
3. Set the **Start date**, **End date** and **Term**. The term is filled in from the start date (for example `115-1`); change it if you need to. Left blank, it is saved as **Unspecified**.
4. Under **Weekly time slots**, choose the day of the week and the start and end time of the class. If the class meets more than once a week, click **Add time slot** for each further meeting and set its day and time; the **×** at the end of a row removes that time slot. The line under the rows shows how many sessions the schedule gives in the course period (for example **27 sessions in this period**), or the reason the schedule cannot be saved yet.
5. Expand **Advanced settings** if needed:
   - **Boot lead time** — how early machines start before class: **On time**, 5, 10, 15 or 30 minutes.
   - **Shutdown after class** — when machines shut down: **At class end**, or 10, 30 or 60 minutes after.
6. Click **Save and continue**. The class is created as a draft, and the sessions are generated from the schedule: one for each time slot in every week between the start and end dates.

![Step 1: Class and schedule (numbers match the steps above)](/manual-shots/en/class-setup/s02.webp)

### Step 2: Student list

1. Paste student emails into **Student email**, separated by new lines, commas or semicolons. The label shows **Ready to add N emails**.
2. Or click **Import CSV** and choose a file. It is imported immediately, without clicking save.
3. Or click **Import from group**, choose a group an administrator has set up (for example one school class) and click **Import**. The menu shows how many students each group has. Only the group's students are added; teacher or administrator accounts in the group are listed in the notice and skipped. Student accounts that are deactivated, still awaiting approval or rejected are not added either, and the notice says why.
4. **Current class students** lists the students already saved to the class. Duplicate accounts are skipped automatically.
5. To remove a student, click the icon next to them and confirm **Remove student**.
6. **Build a set of machines for the teacher too**, below the roster, is ticked by default: the teacher who owns the class also gets a set of machines identical to the students', for demonstrations or for trying the environment first. It is created and reclaimed with the class. Untick it if you don't need it; the change is saved right away, without clicking save.
7. Click **Save and continue**. Accounts that cannot be added stay in the box, highlighted in red, and a message lists which were **not found** and which **can't be added** (administrator accounts, or the teacher who owns this class), as well as values that are not valid emails and accounts that can't be used right now (deactivated, deleted, still awaiting approval or rejected, with the reason). Fix or delete them, then continue. An address book entry such as "Wang Xiaoming &lt;s1@school.edu&gt;" is read as the email inside the angle brackets, and the same email in different letter case counts once.

You need at least one student to continue; the teacher's set does not count as a student.

<a id="students-not-registered"></a>**When students have not registered yet** (for example, you need the machines ready before the first class): after you click **Save and continue** or import a CSV, emails without an account stay in the box and **N emails have no account yet** appears. Check that these emails are spelled correctly, then click **Add to roster now**. The students are added to **Current class students**, marked **Not registered**, and their machines are built as usual. Once a student registers or signs in with the same email, they can use their machines right away. When the whole class is unregistered, import the CSV and one click adds everyone.

![Step 2: Student list (numbers match the steps above)](/manual-shots/en/class-setup/s03.webp)

### Step 3: Teaching environment

1. Choose one card from the list. Only published environments offered for formal courses are listed (for a teacher, only the ones they created). Each card shows the name, version, purpose, machines per student and total CPU, RAM and disk.
2. Click **Save and continue**. The button stays disabled until you select one (**Select a class template to continue**).

If no environment fits:

1. Click **Create a new class template**. The first two steps are already saved as a draft.
2. Build and publish the environment in the editor. After publishing you return to this step with the new environment selected (**New teaching environment published. Confirm it to apply it to the class.**).
3. Or click **Continue later** to go back to class management; the class is kept as a draft.

When no environment has been published at all, the page shows **No published class templates yet** with **Create a template now**.

![Step 3: Teaching environment (numbers match the steps above)](/manual-shots/en/class-setup/s04.webp)

### Step 4: Weekly tasks

1. Each row is one session, with its week number and date taken from the schedule. In a class that meets more than once a week, the row also names the day (for example **Week 3 · Tue**), and the time as well when two time slots fall on the same day. Type a topic or checkpoint for the sessions you want; the header shows **N/M weeks configured**, or **N/M sessions configured** for a class that meets more than once a week.
2. Leave **Publish weeks that have a topic** ticked to make those weeks visible to students right away. Untick it to keep them as drafts; you can publish them one by one later in the class's **Weekly Content**.
3. Click **Save and continue**. This step is optional, and course files can be added later in the class.

![Step 4: Weekly tasks (numbers match the steps above)](/manual-shots/en/class-setup/s05.webp)

### Step 5: Confirm and submit

1. The top card runs a capacity check based on the number of students (plus the teacher's set when **Build a set of machines for the teacher too** is ticked), the environment specs and the course period:
   - **Running capacity check…** while it runs.
   - **Capacity is sufficient, ready to submit** with the totals to reserve: **Machines**, **CPU**, **RAM**, **Disk** and **IPs**.
   - **Capacity check not yet passed** with the reasons.
   - **Some steps are not finished** when students or an environment are missing; **Go to `<step>`** takes you there.
2. The four summary rows (**Class & schedule**, **Student list**, **Teaching environment**, **Weekly tasks**) show **Done**, **Pending** or **Optional**. Click a row to go back and change it.
3. Click **Finish setup and submit for provisioning**. It is enabled only after the capacity check passes.
4. The class opens in its [Class workspace](/manual/class-workspace) with the message **Class setup is complete and submitted for provisioning review.** An administrator then approves it in [Class Review](/manual/batch-review), and a machine set is built for every student (and one for the teacher, if ticked).

If you are not ready, click **Submit later**; the class opens in its workspace and you can submit from there.

![Step 5: Confirm and submit (numbers match the steps above)](/manual-shots/en/class-setup/s06.webp)

### Use the AI Assistant

While you are on this page, the **AI Assistant** knows which step you are on, whether the class is saved, how many students it has, whether an environment is saved, how many published environments are available and, on the last step, why submitting is blocked. Ask it what to do next and it answers from that state. It only guides you; it never saves, creates or submits anything for you. A question can be up to 100 characters; the count beside the send button shows how many you have typed. See [Built-in AI assistant](/guides/ai-assistant).

![Use the AI Assistant](/manual-shots/en/class-setup/s07.webp)

## Fields and options

| Field | Meaning | Notes |
| --- | --- | --- |
| Class name | Name of the class | Required, up to 255 characters |
| Class location | Room shown on students' daily schedule | Optional, up to 255 characters |
| Start date / End date | Course period | End not before start; at most 104 weeks; the end date at the latest class end time must not already have passed (such a class would be archived as soon as it is created) |
| Weekly time slots | When the class meets each week: one row per meeting, with its day, start time and end time | 1 to 7 time slots; each must end after it starts; two time slots on the same day cannot overlap; the course period must contain at least one class day, otherwise no session can be scheduled (for example a period of only Saturday to Sunday with a Monday time slot); a new class starts with one time slot, Monday 13:10–16:00 |
| Term | Academic term | Up to 80 characters; default from the start date |
| Boot lead time | Minutes machines start before class | **On time**, 5, 10, 15, 30; default 10 |
| Shutdown after class | Minutes machines run after class | **At class end**, 10, 30, 60; default 30 |
| Student email | Emails to add | New lines, commas or semicolons |
| Add to roster now | Adds emails that have no account yet to the roster | Appears only when emails in the box have no account |
| Import CSV | File of students | First column only; see below |
| Import from group | A group set up by an administrator | Adds the group's students as they are now |
| Build a set of machines for the teacher too | Builds the class's teacher a set of machines identical to the students' | On by default; saved as soon as you change it |
| Publish weeks that have a topic | Make filled-in weeks visible to students | On by default |

## Limits and behaviour to know

- CSV import reads the first column of each row. A header row of `email`, `學號` or `帳號` is skipped. A value without `@` is treated as a student ID and gets the student email domain that the administrator set under User Management → Registration settings; when no domain is set, a file with bare student IDs is rejected and the IDs are listed in the error. The file must be UTF-8 or Big5 and at most 1 MB.
- Importing from a group copies its students at that moment. Adding people to the group or deleting it later does not change the class roster. Only administrators can create groups and change their members (see [User Management](/manual/admin-users)).
- Students can be imported or removed only while the class is still being set up, and **Build a set of machines for the teacher too** can only be changed during that stage as well. Submitting for provisioning locks the roster; once the class's status is **Ready for class**, you can still add registered students late by email in the class workspace, and a set of machines is built for each of them right away (see [Add students](/manual/class-workspace#add-students)).
- **Add to roster now** only adds the emails that are still in the box and had no account when you last saved; an email you have edited needs another **Save and continue**. A value that is not a valid email (for example a student ID you pasted by hand) is not added and stays in the box. At most 500 emails can be added this way at a time.
- A student who was added in advance gets the machines only after registering with the **same email**: Google sign-in, email registration or the school account (LDAP) all work, depending on what the platform offers. Whether they then wait for administrator approval follows the platform's [registration settings](/guides/registration-and-google-login). Until then the account cannot sign in, and administrators see it as **Email not verified** in [User Management](/manual/admin-users). If the platform later turns off every way to register, these accounts can no longer finish registering, and administrators cannot enable them either; when they are no longer needed, an administrator can delete them, which also takes them off the rosters of classes still being set up.
- **Add to roster now** does not appear when the platform offers no way to register; ask an administrator to create the accounts first.
- Submitting for provisioning locks the roster, so students can no longer be removed, and a misspelled email takes up a set of machines nobody uses: look through the students marked **Not registered** once more before you submit.
- The teacher's set is built for the teacher who owns the class: when an administrator sets up a class for another teacher, that teacher gets the machines, not the administrator. It does not count as a student, but it is included in the estimated machines and in the capacity check.
- A new class starts on the coming Monday and runs for four months by default; change the dates as needed.
- Week 1 is the calendar week (Monday to Sunday) of the first session. Sessions in the same calendar week share a week number, so a class that meets on Tuesday and Thursday has two sessions in each week, each with its own topic, files, publishing status and AI Check.
- Coming back to step 1 and changing the dates or the time slots regenerates the sessions. Each time slot keeps its sessions in order: its first session stays its first session, its second stays its second, and so on, with their topics, files, publishing status and AI Check; only their dates and week numbers change. Week numbers are counted again from the first session, so adding, removing or moving a time slot can change the week number shown on the sessions of the other time slots, but not their dates or content. A new time slot, or one that now meets more often, gets empty sessions. When a time slot now meets fewer times (for example after a shorter period or a move to another day), its last sessions no longer fit, and a removed time slot loses all of its sessions. These are deleted when they are still empty; when any of them already has a topic, files, a published status or an AI Check, the change is refused and the dates of those sessions are listed.
- Submitting locks the students, the environment and the schedule (students can still be added late once the class's status is **Ready for class**). After that, opening the class's setup address takes you to the class workspace instead.
- If the class cannot be opened (someone else's class, deleted, or a network error), you see **Can't open this class** with **Retry** or a way back to class management.

## Related

- [Class Management](/manual/class-management) — your class list and drafts
- [Teaching Environments](/manual/course-templates) — create and publish the environment a class uses
- [Class workspace](/manual/class-workspace) — manage the class after setup
- [Class Review](/manual/batch-review) — administrators approve class provisioning
- [Multi-machine environment SOP](/guides/multi-machine-environment-sop) — planning multi-machine classes
