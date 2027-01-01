# My Resources

My Resources lists every machine you can use: the VMs and containers you requested, machines other people shared with you, your class and course machines, and your quick practice environments. From here you open a machine's console, power it on and off, follow requests that are still being created, and open a machine's detail page. Sidebar: Resources → My Resources. Path: `/my-resources`.

## Who can use it

Every signed-in user: students, teachers and administrators.

- **Students** see their own machines, machines shared with them, and the class, course and quick practice machines assigned to them.
- **Teachers** also see the class machines of the students in classes they teach (source **Student machine**, with the student's name). Teachers and administrators see the VMID under each machine name, and get **Convert to template** in the power menu of their own personal machines.
- Administrators manage every machine on the platform from [Resource Management](/manual/resource-management); this page shows only the machines that concern them personally.

## Before you start

- To get a personal machine, submit a request on [My Requests](/manual/my-requests). Once it is approved and its time window starts, the machine appears here.
- Class and course machines are created by your teacher; quick practice machines are created from [Quick Practice](/manual/quick-practice). You do not request them here.
- The list refreshes by itself. While a machine is booting or a request is being created, it checks every few seconds; you do not need to reload the page.

## Step by step

### Check your quota

1. Look at the **My resource quota** card at the top. It shows four meters: **CPU** (cores), **Memory** (GB), **Disk** (GB) and **Instances**.
2. Each meter reads "used / limit". When there is no limit (for example for administrators) it shows "(unlimited)".
3. When any meter reaches 90% it turns red and a hint appears. To get more resources, delete machines you no longer need and permanently delete them from the Recycle Bin, or ask an administrator to adjust your quota.

Only personal machines count toward the quota. Class and course machines do not. A machine you deleted still counts while it is in the Recycle Bin, until it is deleted permanently (see [Recycle Bin](/manual/recycle-bin)).

![Check your quota (numbers match the steps above)](/manual-shots/en/my-resources/s01.webp)

### Read the machine list

Each row is one machine and shows the items below. When the window is too narrow for every column, **Environment / OS** moves under the name and **Expiry Date** under the status, as in the picture.

1. **Name**, with the type underneath: **Virtual Machine (VM)** or **Container (LXC)** (teachers and administrators also see the VMID).
2. **Source**: where the machine comes from (see the table below). Hover over the badge to see who owns it.
3. **Environment / OS**: the environment type and the operating system.
4. **Status** (see the table below).
5. **IP Address**. If the machine has public URLs, they appear under the IP as links that open in a new tab.
6. **Expiry Date**. The small text under the date is the exact cutoff in your local time. A machine without an expiry date but with an approved time window shows the end of the window instead; if that window is over, the date is marked **Time window ended**. **∞ No expiry** means neither applies.
7. **Actions**: the **Enter** button and the **More actions** (⋮) menu.

![Read the machine list (numbers match the steps above)](/manual-shots/en/my-resources/s02.webp)

### Open a machine's detail page

1. Click anywhere on the machine's row (not on a button or link).
2. The [Resource Detail](/manual/resource-detail) page opens at `/my-resources/<vmid>`.

![Open a machine's detail page (numbers match the steps above)](/manual-shots/en/my-resources/s03.webp)

### Enter a machine

1. Click the main button in the **Actions** column. Its label follows the machine's state:
   - Running: **Enter** connects right away.
   - Stopped: **Launch** starts the machine and connects once it is running; the button reads **Starting…** while you wait.
2. A window opens over the page: a terminal for containers, a remote desktop (console) for VMs. Close it with the × in its title bar. The same screen is also on the machine's [detail page](/manual/resource-detail), on the **Screen** tab.

If the machine is still not up after about 90 seconds, you are asked to click **Enter** again later. Choosing a power action from the ⋮ menu while you wait cancels the automatic connect. Outside the machine's approved time window the button is disabled; hover over it to see why.

![Enter a machine (numbers match the steps above)](/manual-shots/en/my-resources/s04.webp)

### Use the VM console

The console window shows the VM's screen, titled with the machine's name. Its title bar shows **Connecting** or **Connected**. Once connected it offers these buttons:

1. **Ctrl+Alt+Del**: sends the key combination to the VM (for example to reach the Windows sign-in screen).
2. **Paste text**: types the text on your computer's clipboard into the VM. You can also press Ctrl+Shift+V on the screen (Cmd+V on macOS).
   1. The text is typed in one character at a time, as if from a keyboard. The button shows **Typing xx%** and your keyboard pauses meanwhile; click the button again to stop.
   2. If the browser won't let the page read the clipboard when you click the button, you are asked to click the screen and press Ctrl+Shift+V instead (Cmd+V on macOS).
   3. Only letters, numbers and symbols are supported; characters such as Chinese are skipped. Switch the VM's input method to English first, and use a US keyboard layout in the VM so symbols come out right.
   4. Editors that auto-indent may mess up the indentation of pasted code; in vim, run `:set paste` first.
   5. Text only goes from your computer into the VM; text copied inside the VM can't be copied out. For copy and paste in both directions, use the [connection app](#download-the-connection-app).
3. The fullscreen icon (tooltip **Fullscreen** / **Exit Fullscreen**). Where the browser supports it, fullscreen also sends browser shortcuts such as Ctrl+W and Ctrl+T to the VM; hold Esc to leave fullscreen.

When the window is too narrow for the machine's name, **Ctrl+Alt+Del** and **Paste text** move into **More actions** (⋮) on the title bar. If the screen can't connect or the connection drops, it says why and offers a **Reconnect** button, so you don't need to reload the page.

During a class, if the teacher takes over your screen, an overlay reads "The teacher is taking over this screen" and your keyboard and mouse are disabled until the teacher releases it.

![Use the VM console (numbers match the steps above)](/manual-shots/en/my-resources/s05.webp)

### Use the container terminal

The terminal window is a shell inside the container, titled with the machine's name. Closing the window does not end what you were doing: SkyLab keeps the terminal connected for a while (15 minutes by default), and opening it again within that time brings back what was on the screen. A teacher or administrator who opens the same container sees the same screen and can type in it. Clicking beside the window does not close it; use the × in its title bar.

1. Select text and press Ctrl+Shift+C (or Ctrl+Insert) to copy it. Paste with Ctrl+Shift+V or Shift+Insert.
2. **Clear screen** clears the output on screen. If the display gets garbled (stray characters or stuck colors), use **Reset terminal**; programs on the machine aren't affected. When the window is too narrow, both move into **More actions** (⋮).
3. The fullscreen icon works as in the VM console.
4. If the connection drops, the screen shows **Connection Lost**. Click **Reconnect** to get the same screen back.

![Use the container terminal (numbers match the steps above)](/manual-shots/en/my-resources/s06.webp)

### Power a machine on or off

1. Click **More actions** (⋮) on the machine's row. The **Power Control** menu opens.
2. Choose an action:
   - **Start**: available when the machine is stopped or paused.
   - **Shutdown**: asks the operating system to shut down cleanly. Available while running.
   - **Reboot**: restarts the machine cleanly. Available while running.
   - **Force stop**: cuts the power immediately. Available while running or starting (useful when boot hangs).
   - **Force reset**: hard-resets the machine. Available while running. LXC containers have no **Force reset**; use **Reboot** instead.
3. The status changes right away; after **Start** and **Reboot** the row shows **Starting** until boot finishes.

Prefer **Shutdown** and **Reboot**; the forced actions can lose unsaved data inside the machine.

![Power a machine on or off (numbers match the steps above)](/manual-shots/en/my-resources/s07.webp)

### Delete a machine

1. Open **More actions** (⋮) and click **Delete**.
2. The confirmation dialog explains that the machine will move to the Recycle Bin and be deleted permanently after 30 days. Click **Delete** if you are sure.
3. A message reads **Moved "`<name>`" to the Recycle Bin** and the machine leaves the list.

The machine is shut down and kept on PVE as it was. Within 30 days you can restore it from the [Recycle Bin](/manual/recycle-bin), with the same IP address and public services as before. Until then it still uses your quota, disk space and IP address; to free them right away, click **Delete forever** for it in the Recycle Bin. Moving a machine to the Recycle Bin doesn't create a background job: the deletion is queued only when the machine is deleted forever (or the 30 days are up), and you can then follow it on the [Background Jobs](/manual/jobs) page.

**Delete** is not offered for class machines, for machines shared with you, or for single machines inside a course or quick practice environment.

![Delete a machine (numbers match the steps above)](/manual-shots/en/my-resources/s08.webp)

### Convert a machine to a template (teachers and administrators)

1. Open **More actions** (⋮) on one of your own personal machines.
2. Click **Convert to template** and fill in the template dialog. See [Templates](/manual/templates).

![Convert a machine to a template (teachers and administrators) (numbers match the steps above)](/manual-shots/en/my-resources/s09.webp)

### Follow a request that is being created

A request you submitted appears as a greyed row until the machine exists. When the window is wide enough, its **Environment / OS** column reads **Resource Request** (with **Provisioning** once it is approved). Its status shows where it is:

1. **In Review**: an administrator has not reviewed it yet.
2. **Scheduling**: approved, waiting for its start time.
3. **Provisioning**: the machine is being created now.
4. **Overdue (`<n>` min / `<n>` hr)**: the start time has passed but creation has not begun. It usually starts on the next scheduler pass; tell an administrator if it stays overdue.
5. **Setup Failed**: creation failed.

The row shows the requested cores and memory and the expiry date (the end of the time window). To withdraw the request, click **Cancel Request** and confirm. You will need a new request if you change your mind.

![Follow a request that is being created (numbers match the steps above)](/manual-shots/en/my-resources/s10.webp)

### Retry or remove a machine that failed

A row with **Setup Failed** (the machine could not be created) or **Start failed** (it was created but could not start) has a **More actions** (⋮) menu with two choices:

1. **Rebuild** (provisioning failed) or **Restart** (start failed): tries again.
2. **Delete**: removes the failed machine and cancels its request. If the machine already exists on PVE, it moves to the [Recycle Bin](/manual/recycle-bin); if it doesn't, it is removed right away. Submit a new request if you still need one.

![Retry or remove a machine that failed (numbers match the steps above)](/manual-shots/en/my-resources/s11.webp)

### Work with course and quick practice environments

Machines of a course teaching environment or a quick practice environment are grouped under one row.

1. Click the group row or its arrow to expand or collapse it. Your browser remembers each group's state, so it stays the same when you leave and come back or reload the page; groups you have never touched start expanded. The row shows the number of machines and **Course Teaching Environment** or **Quick Practice Environment**.
2. The group's **IP Address** column shows how many machines are running, for example "2/3 running".
3. Open the group's ⋮ menu (**Group power**) to run **Start all**, **Shut down all**, or, for quick practice, **End Practice**.
4. **End Practice** reclaims every machine in the group immediately. Unsaved content is lost, and the creation count you used is not refunded.

Each machine inside a group has its own **Enter** button and power menu (no **Delete**). When the **Expiry Date** column is shown, it reads **Managed by environment**. Its IP column may also list a public URL and external ports; "External port `<n>` (ask your teacher for the entry host)" means you connect through that port on the entry host your teacher gives you.

![Work with course and quick practice environments (numbers match the steps above)](/manual-shots/en/my-resources/s12.webp)

### Download the connection app

Click **Download Connection App** at the top right to download the SkyLab Connect desktop client, which connects your computer to your machines through a secure tunnel.

![Download the connection app](/manual-shots/en/my-resources/s13.webp)

### Request a new resource

Click **Request Resource** at the top right (or in the middle of the page when the list is empty). It opens the request form on [My Requests](/manual/my-requests).

![Request a new resource](/manual-shots/en/my-resources/s14.webp)

### Connect with your own WireGuard

If you would rather not install the connection app, you can download a config file, import it into the WireGuard you installed yourself, and connect to your machines directly with an SSH or Remote Desktop program. Each account has one config file.

1. Click **WireGuard Config** to open **Connect with Your Own WireGuard**.
2. Leave **Generate a key for me** selected and click **Generate and Download Config**. Your browser downloads `skylab-manual.conf`; import it into WireGuard and activate the tunnel.
3. The window shows **Active** and the time until which you can connect. **Machines you can reach now** lists the SSH and Remote Desktop address of each machine; connect to those addresses with the program you normally use.
4. When the time runs out, come back to this window and click **Activate Connection** to connect again. You don't need to download the config file again.

While the connection is still active, **Extend Connection** restarts the time from now and **Disconnect** turns it off immediately.

If an administrator changes the connection settings after you download the config file, the window warns you after **Activate Connection** or **Extend Connection** that your file may no longer connect. When that happens, click **Generate a New Config** and import the new file into WireGuard.

The key is generated in your browser. The private key is written only into the downloaded file, and the platform does not keep it. That is why the config file can be downloaded only at the moment it is generated (until you close the window, you can click **Download Again**). If you lose the file, click **Generate a New Config**; once you generate a new one, the previous file stops working.

To use your own key, choose **Use my own key**: add an empty tunnel in WireGuard, paste its public key and click **Get Settings**, then fill in your tunnel with what the window lists, keeping your own `PrivateKey` line. Use this way too when the browser can't generate keys (an older browser, or a site that isn't opened over https).

When you no longer need it, click **Remove Config**; the config file you downloaded can then no longer connect. To use this again later, generate a new config, which gets a different tunnel address. If you use your own key, switch to a new one, because a removed public key can't be used again.

![Connect with your own WireGuard (numbers match the steps above)](/manual-shots/en/my-resources/s15.webp)

## Fields and options

| Field | Meaning | Notes |
| --- | --- | --- |
| Source: **Personal** | A machine you requested yourself | Counts toward your quota |
| Source: **Shared with me** | Another user shared it with you; the owner's name follows | You can power it on/off and use the console, not change settings |
| Source: **Class machine** | Assigned to you by a class | Firewall and other settings are managed by the teacher |
| Source: **Student machine** | A student's class machine, seen by the class's teacher | The teacher can manage it |
| Source: **Quick practice** | A quick practice machine | Reclaimed automatically when it expires |
| Source: **Course lab** | A machine from a course lab environment | Managed with its environment |
| Status: **Running** / **Stopped** / **Paused** | Current power state | |
| Status: **Starting** | Boot is in progress | You can't enter the machine until boot finishes |
| Status: **Scheduled** / **Provisioning** | Not created yet / being created | |
| Status: **Setup Failed** / **Start failed** | Creation or first boot failed | Use **Rebuild**, **Restart** or **Delete** |
| Status: **Deleting** / **Deleted** | Being removed / removed | |
| Status: **Preparing to Reclaim** / **Reclaiming** | A practice or course environment is ending | |
| Status: **Needs Attention** | Part of an environment failed | |
| Status: **Unknown Status** | The platform could not read the machine's state | |

## Limits and behaviour to know

- Your personal machines count toward the quota shown at the top. The instance count also includes requests still waiting for review and machines in the Recycle Bin.
- **Start** is disabled outside the approved time window of a personal request. The menu explains why: "The time window hasn't started yet" or "The time window has ended, so it can't be started". To keep using a machine whose window has ended, request an expiry extension under **Advanced Settings › Lifecycle** on the detail page, or submit a new request.
- When a time window ends, the machine is shut down but not deleted. When an expiry date passes, the machine is stopped first and then queued for deletion after a grace period set by the administrator (see [Resource Policies](/manual/governance)). The platform carries out this deletion itself, and it skips the Recycle Bin.
- Machines shared with you, and machines inside environments, cannot be deleted from this page.
- Power actions are refused when you are not allowed to control the machine; in that case the **Actions** column only repeats the status.
- **WireGuard Config** only reaches the machines listed on this page that are running and that you are allowed to control: SSH (port 22) on every machine, and Remote Desktop (port 3389) on virtual machines. A machine that has just started takes a minute or two to become reachable; a machine outside its time window or past its expiry date can't be reached.
- The same WireGuard config file can't be connected from two computers at once. To connect from several computers at the same time, install the connection app on each of them.

## Related

- [Resource Detail](/manual/resource-detail) — everything you can do with one machine
- [My Requests](/manual/my-requests) — request a new machine and follow its review
- [Quick Practice](/manual/quick-practice) — start a ready-made practice environment
- [Recycle Bin](/manual/recycle-bin) — restore or permanently delete machines you deleted
- [Background Jobs](/manual/jobs) — follow queued deletions and other background jobs
- [Concepts](/concepts) — VMs, containers, quotas and time windows explained
