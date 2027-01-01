# AI Check

AI Check helps a teacher check assignments on every student's class machines: you describe what to check, the AI assistant turns that into check items, the platform builds check scripts from the approved checklist, runs them on the student machines over SSH, and you review the results and reply to each student. Sidebar: Teaching → Class Management, open a class, then the **AI Check** tab. Path: `/class-management/<classId>/ai` (the selected week is kept in the address as `?week=<weekId>`).

## Who can use it

- **Teachers** can use AI Check in the classes they own.
- **Administrators** can open it in any class.
- Students do not open this page. They see each week's check on that week's page of their course, and the reply you leave them.

## Before you start

- The class must be **active**: it passed review and every student's machines are built. Before that, the tab shows a locked notice.
- The class needs weeks. They come from the schedule; topics and publishing are set in the class's **Weekly Content** tab (see [Class workspace](/manual/class-workspace)). In a class that meets more than once a week, every session is listed on its own with the day next to the week number (for example **Week 3 · Tue**) and has its own check; wherever this page says "week", it means one such session.
- To **run** checks, the week must be **published** in **Weekly Content**, and the student machines must be powered on.
- Checks run over SSH on the student machines. If a machine cannot be reached, or lacks Python or the `timeout` utility, the result shows an execution error instead of a grade.

## Step by step

### Find your way around the page

- **Left column:** the tabs **Task settings** and **Teacher review**, and the list of weeks. Each week shows its number, topic, date, **Check created** or **No check yet**, and **Not published** if the week is still a draft.
- **Middle:** the checklist of the selected week (in **Task settings**) or the review of its results (in **Teacher review**).
- **Right (Task settings only):** the **AI Check** assistant.

You can drag the borders between the columns to resize them; the widths are remembered in your browser.

![Find your way around the page](/manual-shots/en/ai-judge/s01.webp)

### Create this week's check

1. Click a week in the left column.
2. If it has no check yet, click **Create this week's check**. Each week has exactly one check.
3. The **Task settings** tab opens with an empty checklist.

![Create this week's check (numbers match the steps above)](/manual-shots/en/ai-judge/s02.webp)

### Ask the assistant for check items

1. In the **AI Check** panel on the right, describe what to check. Say **which machine**, **what to check** (a service is running, a file contains something, a program prints something, another machine is reachable, and so on), and **where the file is** when the check reads or runs a file.
2. To start from a rubric document, click **+** next to the input box or drag a file onto the panel. Accepted types: `.md`, `.txt`, `.docx`, `.pdf`; up to 5 attachments at a time. Save legacy `.doc` files as `.docx` before uploading. Each attachment shows **Processing** and then **Read**; click **×** on it to remove it before sending.
3. Press Enter (or the send button) to send. Shift+Enter adds a new line.
4. The assistant replies in the chat. When information that only you know is missing (the machine, a file location, a service name, the pass condition), it asks instead of guessing. Answer in the chat.
5. When the request is complete, a proposal appears above the checklist.

![Ask the assistant for check items (numbers match the steps above)](/manual-shots/en/ai-judge/s03.webp)

### Apply or ignore a proposal

1. The **AI proposal** box shows how many items are ready and how many are selected. Each row says the item will be added or changed, and may show a preview of the command.
2. When you attached a rubric, items that could not be turned into checks are listed without a check box, marked **Missing info**, **Can't auto-check** or **Analysis failed** with the reason.
3. Untick the items you don't want, then click **Apply**. Only applied items are saved to the checklist.
4. Or click **Ignore** and confirm. Nothing from the proposal is applied; you need to ask the AI again to get a new one.

You must apply or ignore the current proposal before you can build scripts.

![Apply or ignore a proposal (numbers match the steps above)](/manual-shots/en/ai-judge/s04.webp)

### Read and adjust the checklist

Each row of the checklist has:

| Column | Meaning |
| --- | --- |
| # | Item number, with an arrow to expand the item's check settings |
| Checkpoint | The item's title. You can edit it in place. |
| Check method | How the item is checked, plus the targets it uses (for example a path or a command) |
| Auto-check support | **Auto check**, **Missing info**, **Teacher check** or **Teacher review / can't run** |
| (delete) | Removes the item after confirmation; the change is saved right away and cannot be undone |

Click the arrow, or an empty part of the row, to expand the check settings under the check method. They are generated by the AI and read-only (the ⓘ next to **Check method** says so too); to change them, tell the assistant on the right. They show which machine the item is checked on and each check step (for example **Run a command** with the full command), with when it passes (**Passes when**) and its time limit. When needed they also show what is still missing, **Judged by** (for example **Teacher review**), and what happens **If the script can't check it**.

An item whose badge shows **Missing info** with a **Needs update** tag has check settings that changed since the last review; **Build scripts** asks the AI to recheck it first. Renaming a checkpoint alone does not need a recheck.

Checklist changes are saved automatically. If a save fails, a **Not saved** banner appears with the reason and a **Retry save** button; your edits stay on screen. Until the save succeeds, messages are not sent to the assistant.

![Read and adjust the checklist](/manual-shots/en/ai-judge/s05.webp)

### Build the check scripts

1. Click **Build scripts** under the checklist. The button goes through **Saving…**, **Reviewing items…** and **Building scripts…**.
2. The AI reviews **every item** of the checklist, not only the ones you changed.
3. If every item is ready, the reviewed corrections are saved automatically (clicking **Build scripts** counts as accepting this review round), the scripts are built for each machine, and the page switches to **Teacher review**.
4. If something is still missing or cannot be collected safely, building stops. The notice and the chat explain what is missing; an **AI review proposal** may appear with suggested changes. Apply them, add the missing details in the chat, and click **Build scripts** again.

The button looks dimmed while a proposal is waiting or the checklist is empty; clicking it tells you what to do first.

![Build the check scripts (numbers match the steps above)](/manual-shots/en/ai-judge/s06.webp)

### Run the checks

1. Open the **Teacher review** tab. The notice at the top shows the active script set: the checklist version it was built from and how many machines it covers.
2. Choose how much to run:
   - **Run all** opens **Run all checkpoints**, which lists the machines the scripts run on. Click **Run** to run every script on each student's matching machine.
   - **Check reported students (N)** runs only for students who marked the week as done; other students' results stay as they are.
   - Expand a student and click **Check this student** to run only for that student.
3. While the run is in progress, each machine shows its status (**Waiting**, **Running**, **Completed**, **Failed**, **Cancelled**), **Preparing machines…** at first, and how many steps are done.
4. Only one run per week can be in progress. If the page could not confirm that a run was accepted, it shows a notice and reconnects to the run by itself; **Confirm this run again** retries the same run without starting another one.

![Run the checks (numbers match the steps above)](/manual-shots/en/ai-judge/s07.webp)

### Review the results

1. The summary shows how many students **Marked done** and the **Check results**: passed, failed, execution errors and items still to confirm.
2. Sort the list with **Sort**: **Needs attention first** or **Student ID / account**.
3. Each student row shows whether the student reported the week done (**Reported done**, **Reported N/M** or **Not reported**), **Replied** if you already replied, one chip per machine with a power dot (**Running**, **Powered off**, **Power state unknown**), and an overall badge (**Passed**, **Not passed**, **N to confirm**, **Not checked**, **Execution error**).
4. Click a student to expand. Each machine shows its checkpoints; checkpoints that all passed are collapsed.
5. For a check marked **Awaiting teacher review** or **Needs attention**, click **Passed** or **Failed**. Click **View raw evidence** to see the collected output.
6. If a machine was off, it shows **Error: powered off**; turn it on and run the check again. Other execution errors (SSH connection, host environment, timeout, result transfer) are shown separately from the student's grade, with a hint on what to check.

![Review the results (numbers match the steps above)](/manual-shots/en/ai-judge/s08.webp)

### Reply to a student and save

1. Under the student's results, type **This week's reply to the student** (optional). The student sees it on this week's page.
2. Click **Save** (or press Ctrl+Enter in the reply box). Your pass/fail decisions and the reply for that student are saved together.
3. If new results arrive while you have unsaved decisions or replies, a notice asks you to save first; **Discard unsaved reviews or replies and load** drops the drafts and loads the new results.

![Reply to a student and save (numbers match the steps above)](/manual-shots/en/ai-judge/s09.webp)

### Move, copy or delete a week's check

1. In the week list, click **⋯** next to a week that has a check.
2. Choose:
   - **Move to another week** — pick an empty week and click **Save week**. Students then see the check in that week.
   - **Copy to another week** — pick an empty week and click **Duplicate**. Only the checklist is copied; the conversation, scripts and run results are not.
   - **Delete** — confirm. The check moves to the [Recycle Bin](/manual/recycle-bin) together with its scripts and run results, and can be restored for 30 days. The week becomes empty, so you can create a new check for it; once the week has a new check, the old one can no longer be restored.
3. Moving and copying are disabled when every week already has a check.

![Move, copy or delete a week's check (numbers match the steps above)](/manual-shots/en/ai-judge/s10.webp)

### Clear the conversation or view the source file

- Click **Clear chat** in the assistant header and confirm **Clear the conversation?** to remove the conversation, pending attachments and unapplied proposals. The checklist is not affected.
- When the checklist was created from an uploaded rubric file, a **Sources** button appears in the assistant header; it lets you download the original file.

![Clear the conversation or view the source file](/manual-shots/en/ai-judge/s11.webp)

## Fields and options

| Field | Meaning | Notes |
| --- | --- | --- |
| Message to the assistant | What to check, on which machine, where the file is | Enter sends; Shift+Enter is a new line |
| Attachment | Rubric document for the assistant to read | `.md`, `.txt`, `.docx`, `.pdf`; up to 5 at a time |
| Checkpoint | Title of a check item | Editable in the table |
| Passed / Failed | Your decision for a check that needs teacher review | Saved with **Save** |
| This week's reply to the student | Feedback the student sees on the week's page | Optional; up to 4000 characters |
| Sort | Order of the student list | **Needs attention first** or **Student ID / account** |

## Limits and behaviour to know

These are the rules of the AI Check workflow (the full rules, in Chinese, are in the [AI teacher check contract](/zh-TW/guides/ai-teacher-judge-contract)):

- **Each step is separate.** A proposal is not written to the checklist until you apply it; an applied checklist is not a script until you build; a built script has not run until you run it; collected evidence is not a pass until it is judged.
- **What you need to give:** the machine, what to check and, for checks that read or run a file, its location (a full path such as `/srv/homework/main.py`, or a directory plus a file name). Checks of a service status or a program version do not need a path. You never have to fill in commands or technical parameters yourself.
- **The AI does not guess.** If the machine, file location, service or pass condition is unknown, it asks.
- **System judgement vs teacher review.** An item is either judged by the system against a clear pass condition, or its evidence is collected for you to judge (**Teacher check**). The AI does not switch an item to teacher review on its own to get around a missing condition; it asks whether you want a rule or prefer to review the evidence yourself.
- **Checks only look; they do not change the machine.** Starting, restarting or enabling a service is not part of a check. Reading a file collects its text up to a size limit; it is not a download of binary files or whole directories.
- **Scripts are built only when no item is Missing info or Teacher review / can't run.** Items are rechecked as a whole every time you build.
- **The active script set stays until a new build succeeds.** If you change the checklist after building, the notice says the changes await a successful build and runs keep using the previous set. If any machine's script fails to build or fails validation, no part of the new set is kept.
- Runs require a published week and an active script set. Machines must be on; a powered-off machine is skipped and marked **Error: powered off**.
- If you switch tabs, change week, or go back to class management with an unsaved proposal, message, attachment or review, you are asked before leaving.

## Related

- [Class workspace](/manual/class-workspace) — the other tabs of the class, including **Weekly Content**
- [Class Management](/manual/class-management) — the list of your classes
- [Courses](/manual/courses) — where students see the week's check and your reply
- [AI teacher check contract (Chinese)](/zh-TW/guides/ai-teacher-judge-contract) — the detailed workflow and the rules the page enforces
