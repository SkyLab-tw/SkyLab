# WebSocket endpoints

Consoles and live updates use WebSocket connections registered directly on the application (they are not part of the `/api/v1` router and therefore not in the OpenAPI schema). nginx forwards everything under `/ws` to the backend.

| Path | Purpose | Authentication |
| --- | --- | --- |
| `/ws/vnc/{vmid}` | VNC console. The backend opens a VNC ticket on Proxmox and proxies the RFB stream; the browser side is noVNC. See [VNC console](#vnc-console). | Access token in the `token` query parameter |
| `/ws/terminal/{vmid}` | Terminal for LXC containers. The backend keeps one shared session per container, with a single terminal ticket (termproxy) connection to the Proxmox node that hosts it, and attaches every browser to that session; the browser side is xterm.js. See [LXC terminal sessions](#lxc-terminal-sessions). | Access token in the `token` query parameter |
| `/ws/jobs` | Live status of the caller's task records (clone, batch provisioning, reset, deletion) for the Jobs page. | Access token in the `token` query parameter |
| `/ws/classroom` | Signalling channel for classroom sessions: teacher broadcast, student screen fan-out and control. | Access token in the `token` query parameter |
| `/ws/classroom/{session_id}/watch` | VNC fan-out of one student's screen to the teacher's classroom view. | Access token in the `token` query parameter |

Notes:

- The token is the same JWT used for REST calls. Query-string transport is used because browsers cannot set headers on WebSocket handshakes.
- The backend refuses a console connection when the caller has no use permission on the machine, and for personal machines also when the machine has expired or is outside its approved usage window. The UI keeps the console button disabled while a machine is still starting (GPU machines report `starting` until the QEMU monitor is ready).
- Proxies between the browser and the backend must allow long-lived connections; the bundled nginx configuration already does.
- Inside the backend the VNC proxy runs two pump tasks that share an `asyncio.Event` to signal disconnects. Contributors adding a WebSocket endpoint that forwards one browser to one upstream connection should follow the same pattern; see [Backend](/guides/backend#api-overview).

## Classroom connections

`/ws/classroom` and `/ws/classroom/{session_id}/watch` keep checking access while they are open. When an account is disabled, its role or sign-in state changes, or a class or its roster changes, the backend checks the open connections again within about a second and closes the ones that are no longer allowed with code 1008 and the reason `Permission denied`. Changes made by another backend process or by the worker are picked up by a periodic check every 10 seconds.

## VNC console

`GET /api/v1/vm/{vmid}/console` returns a VNC ticket, and the client passes it to `/ws/vnc/{vmid}` in the `vnc_ticket` query parameter:

- **The ticket is personal and short-lived.** It must have been issued to the same user for the same machine. It is valid for 10 seconds, counted from when the backend requests it from Proxmox, and can be used once. Otherwise the connection is closed with code 1008 and the reason `Console ticket expired`; request a new ticket and connect again.
- **Without `vnc_ticket`,** the backend requests a ticket itself.
- **`vnc_port` is ignored.** The backend connects to the port it recorded when it requested the ticket.
- **While a teacher has taken over the machine's input in a classroom session,** the backend filters what the client sends, which only works if it can tell the individual RFB messages apart. If it cannot, it closes the connection with code 1008 and the reason `Input stream out of sync`.

Issued tickets are recorded in the memory of one backend process. A deployment that runs more than one backend process has to route a user's `GET /api/v1/vm/{vmid}/console` and the `/ws/vnc/{vmid}` connection that follows it to the same process, otherwise the connection is closed with `Console ticket expired`. The default deployment runs a single backend process and is not affected.

## LXC terminal sessions

The terminal is not a one-to-one proxy. The backend keeps one session per container (`services/resource/terminal_session_manager.py`) and browsers attach to it:

- **Shared.** Everyone who is allowed to open the container's console sees the same screen and can type. A teacher who opens a student's container joins the student's session instead of getting a separate login prompt.
- **Kept after the window closes.** When the last browser leaves, the backend keeps the Proxmox connection open for `TERMINAL_SESSION_IDLE_SECONDS` (default 900; `0` turns this off) and keeps reading the output. A browser that connects again within that time gets the screen back. At most `TERMINAL_MAX_DETACHED_SESSIONS` (default 100) sessions are kept without a browser; beyond that, the one left alone the longest is closed.
- **Replayed on connect.** The backend stores the last `TERMINAL_REPLAY_BUFFER_BYTES` (default 262144) of output per container. Terminal modes that were switched by output already dropped from that buffer (alternate screen, cursor visibility, mouse reporting, bracketed paste) are restored before the stored output.
- **One size.** A terminal has a single size, so the last browser to resize it sets the size for everyone.

The frames follow Proxmox's termproxy, so a client written for the plain proxy keeps working:

| Direction | Frame | Meaning |
| --- | --- | --- |
| Server to client | Binary, starting with `OK` | The first terminal frame. The bytes after `OK` are the stored output to replay. |
| Server to client | Binary | Terminal output. |
| Server to client | Text, JSON | A control event, sent only to clients that connected with `events=1`. `{"type":"size","cols":120,"rows":40}` means another browser resized the terminal. It is also sent before the `OK` frame, so the replay can be drawn at the size it was printed in. Ignore types you do not know. |
| Client to server | `0:<byte length>:<data>` | Keyboard input. |
| Client to server | `1:<cols>:<rows>:` | Resize. |
| Client to server | `2` | Keep-alive. The backend sends its own keep-alive to Proxmox, also while no browser is attached. |

A session ends when the container side closes the connection (the container stops), when the keep time runs out, or when the backend shuts down. Browsers still attached are closed with code 1000.

Sessions live in the memory of one backend process. Restarting the backend drops them; the shell inside the container is not affected, only the stored screen is gone. A deployment that runs more than one backend process has to route all terminal connections of a container to the same process, otherwise each process opens its own connection and Proxmox attaches them to different ttys of the container.
