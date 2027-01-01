# SkyLab database design and normalization

This document describes how the SkyLab PostgreSQL schema is normalized, which redundancy is kept on purpose, and how that redundancy is kept consistent. The models live in `backend/app/models/`; the normalization pass is migration `norm3nf01_normalize_schema`.

## Target: third normal form

The schema is kept in third normal form (3NF). Each step removes a class of problems:

| Normal form | Removes | Rule in SkyLab |
| --- | --- | --- |
| 1NF | Repeating groups and multi-valued columns | A list that is read, compared or edited element by element gets a child table. A column never holds a comma-separated list. |
| 2NF | Partial dependencies on part of a composite key | Tables use a single-column surrogate key (UUID or integer). Composite natural keys are `UNIQUE` constraints, and every other column depends on the whole key. |
| 3NF | Transitive dependencies (a non-key column determined by another non-key column) | A value that can be reached through a foreign key is read through that key and is not copied onto the row. |
| BCNF | Anomalies left over when a determinant is not a candidate key | Not pursued table by table; the 3NF rules above cover the cases that matter here. |

An unnormalized table causes three kinds of anomalies:

- **Insert anomaly**: a fact cannot be recorded without an unrelated fact. For example, a class machine mapping that also stored the machine's vmid could not exist until the vmid was known.
- **Delete anomaly**: deleting one fact loses another. For example, clearing a JSON list of completed items to remove one item.
- **Update anomaly**: a fact stored twice is updated in one place only. This is the most common problem in practice. Before `norm3nf01`, deleting a class machine cleared `batch_provision_tasks.vmid` through its foreign key, but the copy in `teaching_class_student_machines.vmid` kept pointing at the deleted VM.

## What `norm3nf01_normalize_schema` changed

### 1NF: multi-valued columns became child tables

| Before | After | Notes |
| --- | --- | --- |
| `subnet_config.dns_servers` (comma-separated string) | `subnet_dns_servers (subnet_config_id, position, address)` | Order is kept in `position`. The API still accepts and returns a comma-separated string, and every entry must be an IP address. |
| `subnet_config.extra_blocked_subnets` (comma/newline-separated text) | `subnet_blocked_subnets (subnet_config_id, position, cidr)` | Duplicates are removed and the first occurrence is kept. |
| `teacher_judge_student_submissions.completed_item_ids` (JSON array) | `teacher_judge_submission_items (submission_id, item_id)` | One row per completed rubric item. |
| `wireguard_peers.allowed_endpoints` (JSON array of objects) | `wireguard_peer_endpoints (peer_id, position, vmid, name, service, host, port)` | `WireGuardPeer.allowed_endpoints` remains a property that reads and replaces the rows. |

### 3NF: copies of values reachable through a foreign key were removed

| Removed column | Now read from | Anomaly it caused |
| --- | --- | --- |
| `teacher_judge_script_runs.teaching_class_id` | `artifact.teaching_class_id` (the run loads its artifact) | A run could name a different class than its script. |
| `teacher_judge_student_submissions.teaching_class_id` | `artifact.teaching_class_id` | Same as above. |
| `teacher_judge_student_submissions.is_ready` | `ready_at IS NOT NULL` | The flag and the timestamp could disagree. |
| `teacher_judge_session_attachments.message_id` | `teacher_judge_message_attachments (attachment_id, message_id)` | The message already determines the session, so an attachment row no longer stores both. A pending attachment has no link row. |
| `quick_practice_session_machines.name / role / resource_type / sort_order` | The node with the same `node_key` in the session's published (immutable) environment version | Copies of an immutable source. |
| `teaching_class_student_machines.vmid / status / error` | The batch task referenced by `batch_task_id` | Deleted machines kept a stale vmid. "Reclaimed" is now derived: a completed task whose vmid was cleared. |

### Constraints that make the remaining redundancy safe

| Constraint | Guarantees |
| --- | --- |
| `ck_<table>_resource_vmid_matches` on `audit_logs`, `deletion_requests`, `spec_change_requests`, `ip_allocation` | `resource_vmid` is either `NULL` or equal to `vmid` (see "vmid snapshot plus resource link" below). |
| `fk_teacher_judge_artifacts_session_same_class`, `fk_teacher_judge_artifacts_file_same_class` | An artifact's optional session and source file belong to the artifact's class. |
| `fk_teacher_judge_sessions_week_same_class`, `fk_teacher_judge_sessions_file_same_class` | A session's optional week and selected file belong to the session's class. |
| `fk_ai_api_usage_credential_owner` | A usage row recorded with an API key is attributed to the key's owner. |
| `fk_batch_provision_jobs_late_join_node_same_class` | A late-join job's optional machine node belongs to the job's class (see "Adding students after a class is ready" below). |

These composite foreign keys reference new `UNIQUE (id, <parent>)` constraints on the parent tables. The original single-column foreign keys stay in place, so deleting the referenced row still sets the optional column to `NULL`. The composite key does not check rows whose optional column is `NULL`.

## Redundancy kept on purpose

Denormalization is acceptable when it serves performance or records history, provided the duplicated value has a single writer or a database constraint. Each kept case is listed with how it is controlled.

| Where | Why it is kept | How it stays consistent |
| --- | --- | --- |
| `batch_provision_jobs.total / done / failed_count` | Counters read by every class status refresh (comparable to stock levels or point balances) | Recomputed from the job's tasks with `sum(...)` rather than incremented blindly (`class_provision_service`, `batch_provision_service`). |
| `ai_api_usage.source` | Derivable from `credential_id IS NOT NULL`, but it leads the hot index `ix_ai_usage_user_source_created` used by every usage dashboard | `ck_ai_api_usage_source_credential` makes the two agree. |
| `ai_api_usage.user_id` on API-key calls | Usage queries filter by user on a high-volume table | `fk_ai_api_usage_credential_owner`. |
| vmid snapshot plus resource link (`audit_logs`, `deletion_requests`, `spec_change_requests`, `ip_allocation`) | Proxmox reuses VMIDs. `vmid` records which number was used at the time; `resource_vmid` links to that specific resource and becomes `NULL` when the resource is deleted. `resource_vmid` cannot be derived from `vmid`. | `ck_<table>_resource_vmid_matches`; writers use `linked_resource_vmid()`. |
| Snapshot columns: `spec_change_requests.current_*`, `deletion_requests.name / node / resource_type`, `mining_incidents.node / resource_type`, `vm_requests.vmid` | Record what was true when the request or incident was created; the source may later change or disappear | Written once and never updated; they are history, not a cache. |
| GPU changes: the `current` rows of `spec_change_request_gpus` and `spec_change_requests.target_node` | The GPUs the machine had, and the node it has to move to, as last checked against PVE. The real state is on PVE, but the review queue, My Requests and Background Jobs show the change as "before → after" without asking PVE for every row, and the slot an approved change holds is counted on `target_node`. Unlike the snapshot columns above, these are rewritten while the request is still open, because the machine can change between submission and apply | Written only by `spec_change_service`: once when the request is created, then again through `_store_gpu_validation` at approval and every time an apply starts (Apply Again included), each time from what PVE reports at that moment. Once the change is applied they are no longer touched. The `requested` rows are written once, when the request is created. The repository functions that write them (`replace_spec_change_gpus`, `set_spec_change_target_node`) have no other callers. |
| `wireguard_peers.config_fingerprint` | A SHA-256 of what the user's downloaded WireGuard config file holds (tunnel address, Gateway public key, endpoint, routes, keepalive). Those settings live elsewhere (`.env`, the IP management subnet, the Gateway itself) and may change later, which is exactly what the column is compared against | Written only by `wireguard_manual_config_service.register`, in the same commit as the lease that issues the file; activations compare against it and never update it. `NULL` on rows from before `wgcfgfp01`. |
| `resources.trash_snapshot` | Two things recorded at the moment a machine is moved to the recycle bin: its name and type on PVE (so the recycle bin list does not have to ask PVE about every machine), and the values the linked request held before it was marked as consumed (restoring writes them back from here). The name on PVE does not change while the machine is in the recycle bin, and the request's original values cannot be worked out afterwards | Written once, by `machine_trash.move_to_trash` only; `machine_trash.restore_machine` uses it and sets it back to `NULL`. It is always `NULL` for a machine that is not in the recycle bin. |
| `trashed_backups.description / backup_created_at` | The note and creation time of a backup, copied from PVE at the moment the backup is moved to the recycle bin. The real values live on the backup file on PVE, but the recycle bin list cannot ask PVE once per backup | Written once, in `backup_service.delete_backup`, and never updated; a backup's note cannot be edited while it is in the recycle bin. |
| `user.trash_was_active` | The account's `is_active` before it went into the recycle bin. Deleting sets `is_active` to false, so a restore cannot tell from the current state whether the account had been suspended | Written only by `user_service._prepare_user_delete`; `restore_deleted_user` and `forget_deleted_user` set it back to `NULL`. |
| `nat_rule.vm_ip`, `reverse_proxy_rule.vm_ip` | The address that was validated against the IP allocation and written to the gateway. Re-deriving it would trust guest-agent IPs again and would make gateway sync depend on Proxmox being reachable. `vmid → vm_ip` does not hold by design. | Validated on creation by `publish_target_policy`. |
| `teaching_class_machine_nodes` (copied from course environment nodes) | A class adapts the version's nodes, for example raising `disk_gb` to the template's size or recording its batch job | Rebuilt as a whole when the class switches course versions. |
| `teaching_classes.first_active_at` | When the class first became ready for class. Once it is set, students on the roster see the class as a course, whatever happens to its status afterwards (more machines, partial failures, archiving), so it cannot be derived from the current `status`. The other condition that shows the course to students is that the teacher has published any week's content (looked up live from `teaching_class_weeks`, with no stored column); either condition is enough | Written once by `mark_class_active` (`class_status_service`) while it is still empty, and never changed afterwards. |
| `teaching_class_weeks.session_date` | Derivable from the course period, the week number and the weekday of the session's time slot, but student pages, reminders and the teacher's home page sort and filter sessions by date | Written only by `class_lifecycle_service` (`save_schedule` and, when a class is extended, `generate_weeks`), which rewrites the date of every session whenever the timetable or the period changes. |
| `class_capacity_reservations` totals | A reservation is a commitment made at a point in time | Replaced as a whole when re-reserved. |
| `proxmox_storages` per node | A synchronized copy of the Proxmox storage inventory, keyed by `(node_name, storage)` for placement queries | Rewritten on every connection sync by `upsert_storages` (`repositories/proxmox_storage.py`), which keeps the user settings and drops storages that disappeared. Settings for shared storage are applied to all nodes by `update_storage_settings`. |
| `ai_api_credentials.api_key_name` | Copied from the request when the key is issued and editable afterwards, so it is the key's own attribute | Not a dependency on the request. |
| `resources.expiry_date` and `vm_requests.end_at` | Two different deadlines (resource lifetime and approved usage window); the effective one is the earlier | Extensions update both (see the request flow). |
| `resource_networks.ip_address` and `ip_allocation.ip_address` | The observed address (guest agent cache) and the allocated address are different facts | `resource_networks` is a cache with `cached_at`. |
| `resources.allocation_scope` | It stays `teaching_class` after the class link is cleared, so it is not determined by `teaching_class_id` | Set together with `control_policy` by the resource repository. |
| JSON documents (`task_records.payload / result`, `teacher_judge_*_json`, `batch_provision_jobs.template_params`, `course_environment_versions.draft_data`, `resources.guest_os`) | Opaque documents stored and returned as a whole, not queried element by element | Treated as single values; anything that becomes queried per element moves to a child table. |

`ip_allocation` also holds addresses that no machine uses any more. When a machine's IP is released, its row stays with `purpose = "released"`, because firewall rules on other machines may still allow that address and a new machine must not inherit the access. In such a row `vmid`, `resource_vmid`, `reservation_key` and `teaching_class_id` are `NULL`, and `allocated_at` is the time the address was released, not the time it was allocated. `peer_rule_cleanup` deletes the row once those rules are gone, and only then can the address be allocated again. An IP that goes back to the reservation of a class or a quick practice is not kept this way.

Singleton configuration tables (`governance_config`, `proxmox_config`, `quota_config`, `ldap_config`, and others) have many columns but one row with `id = 1`, so they have no dependencies between rows.

## Checklist for schema changes

1. Before adding a column, check whether the value can be reached through an existing foreign key. If it can, read it through the key.
2. If you must copy a value (history or a hot path), list it in the table above and add a constraint or a single writer that keeps it consistent.
3. Do not store lists in a string or JSON column if anything filters, compares or edits single elements. Use a child table with a `position` column when order matters.
4. An optional reference to something that belongs to the same parent should use a composite foreign key on `(child_ref, parent_id)`.
5. Every model change needs an Alembic migration (revision id of 32 characters or fewer). Data-moving migrations must check existing data first and fail with a clear message, not silently rewrite it.

## Upgrading an existing database to `norm3nf01`

The migration runs in one transaction. Before changing anything it checks existing data and stops with a list of problems if:

- a quick-practice machine has no matching node in its environment version;
- a class machine mapping has no batch task but its vmid is an existing resource;
- a stored JSON list is not an array;
- an attachment is bound to a message of another session;
- any row would violate one of the new constraints.

Class machine mappings that have no batch task and whose vmid has no resource are already dangling. They are not treated as errors. The migration logs their count as a warning, and afterwards they read as not provisioned. `downgrade` restores the old columns from the new tables.

## Teacher Judge execution records (`tjrec01`)

| Level | Source | Persistence |
| --- | --- | --- |
| Whole class | `teacher_judge_run_batches` | Commit the accepted attempt before preparing child runs. Preparation failures retain a terminal batch record. |
| Node script | `teacher_judge_script_runs` | Artifact, target snapshot, progress and summary; class identity is still derived from the artifact. |
| Target | `teacher_judge_run_targets` | Create all selected targets, including preflight failures without a VMID. The coordinator commits progress and completed results about once per second and flushes remaining results at the end. |

Targets are unique by `(run_id, target_key)`, using student plus logical node when available, otherwise VMID. Student identity and VMID are execution snapshots. SSH keys, hosts and runtime context are not copied into target metadata. New executions and teacher reviews use target rows as their result source. `TeacherJudgeScriptRun.results_document` reconstructs the existing API's `target_results_json`; the old column is a historical fallback rather than a second active writer.

Target timestamps cover queue admission, start, observed script exit, download receipt and finish. Durations cover preparation, execution, download, cleanup and validation. `finished_at` records observed completion or the backend's terminal failure decision; executor loss does not establish when a remote script actually stopped. Failures include `reason_code` and `failure_stage`. Target `total_seconds` excludes queuing. `run_wait_seconds` measures target finish to run finalization; the batch API derives `completion_wait_seconds` from target finish to batch finalization. Existing `finalize_wait_seconds` and `batch_wait_seconds` retain their response semantics.

Batch `timing.total_seconds` measures elapsed time from accepting the attempt until all child runs are terminal, rather than summing target durations. Preparation, initial queue and execution-span durations are separate. Total duration remains `null` while active; `elapsed_seconds` provides the current elapsed time. Run queuing starts at `prepared_at`, falling back to `created_at` for historical records. Finalization timestamps are sampled before the last transaction commits and exclude that commit, HTTP delivery and browser polling.

Instructor endpoints retain the `/teaching-classes/{class_id}/judge/sessions/{session_id}` authorization boundary:

- `GET /run-batches`: paginated summaries using `skip`/`limit`; SQL aggregates counts without loading check-result bodies.
- `GET /run-batches/{run_batch_id}`: batch timing, counts, runs and student results.
- `GET /runs/{run_id}/targets`: paginated `data`/`total`, optionally filtered by `status`, `student_id` and `vmid`.

Cancellation, dispatch rejection and stale reaping terminate unfinished work without replacing persisted results. Hard process termination may still lose results waiting for the next short commit interval. Accepted batches without committed child runs are also reaped by the existing stale scheduler. Analysis messages store the same request ID as `ai_api_usage`; source-file/analysis-revision references connect them to artifacts, batches, runs and targets.

The migration backfills selected targets, preflight failures and results without inventing target finish or batch request timestamps. Historical terminal targets without results use `legacy_result_missing`. Original run JSON remains intact; downgrade reconstructs target results and subsequent teacher reviews before dropping the new tables. Records follow existing class/artifact/run deletion relationships and are not a permanent audit archive.

`tjrec02` repairs databases that already ran the earlier `tjrec01`: it drops and recreates `fk_teacher_judge_batches_session_same_class` (same name and definition) so the composite key is created after the single-column `ON DELETE SET NULL` key, and it restores `exit_code` 0 values that the earlier backfill wrote as `NULL` from the original run JSON. Its downgrade is a no-op: the constraint definition is unchanged, and restoring the old creation order would bring the session-deletion problem back.

## Class timetables with several weekly time slots (`clsslot01`)

A class can meet more than once a week, at a different time on each day. `clsslot01_schedule_slots` stores the timetable once, on the class, and removes the copies of it.

| Change | Why |
| --- | --- |
| New table `teaching_class_schedule_slots` (`class_id`, `weekday`, `start_time`, `end_time`) replaces `teaching_classes.weekday / start_time / end_time` | The weekly time slots are a list, so they are a child table: a class has one to seven of them. `ck_teaching_class_schedule_slots_weekday` and `ck_teaching_class_schedule_slots_time_order` check each row. |
| `teaching_class_weeks.slot_id`; the unique key is `uq_teaching_class_week_slot (class_id, week_number, slot_id)` | A row is one session: a week number plus the time slot it belongs to. The table name and `week_number` date from when a class had one session a week. The time of a session is read from its time slot and is not copied onto the row. |
| `fk_teaching_class_weeks_slot_same_class`: `teaching_class_weeks (slot_id, class_id)` references `teaching_class_schedule_slots (id, class_id)` | A session's time slot belongs to the session's class. |
| `batch_provision_jobs.recurrence_rule / recurrence_duration_minutes / schedule_timezone` removed | They copied the class timetable, and one weekly rule with one duration cannot describe time slots of different lengths. The scheduler works out the next power-on window from the class's time slots on every tick. `next_window_start / next_window_end` stay: they record the scheduler's progress and are not a copy of the timetable. |

Rules the database cannot express (at least one time slot, time slots on the same day do not overlap, at least one session falls inside the course period) are checked by the single writer of the timetable, `class_lifecycle_service.save_schedule`.

`week_number` counts calendar weeks (Monday to Sunday) from the week of the first session of any time slot, so sessions in the same calendar week share a week number. Because week 1 depends on every time slot, the numbers are recalculated whenever the timetable changes: when a term starts on a Wednesday and the class meets on Mondays, week 1 is the week of the following Monday, and adding Friday classes makes the week of the first Friday week 1, so every Monday becomes one week number higher. Existing sessions are therefore matched neither by date nor by week number, but time slot by time slot: the nth session of a time slot becomes the nth session of that time slot in the new timetable and keeps its topic, files, published status and AI Check, while its week number and date are rewritten. For a class with one time slot this means that lesson n stays lesson n when its day or the course period changes; with several time slots, adding, removing or moving one of them leaves the sessions of the others where they are. When a time slot now meets fewer times, its last sessions no longer fit, and a removed time slot loses all of its sessions; these are deleted when they are empty, and when any of them has content the whole change is refused before any row is written. A time slot that now meets more often, or a new one, gets new empty sessions.

The upgrade turns each class's weekday and time into one time slot and attaches the class's existing sessions to it; week numbers, topics and files are untouched. The downgrade works only while every class has exactly one time slot. Otherwise it stops with an error, because the old schema cannot hold the other time slots and their sessions. It rebuilds each batch job's recurrence rule from the time slot.

## Adding students after a class is ready (`latejoin01`)

Once a class is ready for class, its teacher can add students late: each added student gets a set of machines identical to their classmates' right away, without administrator review, and the class stays ready for class throughout. `latejoin01_class_late_join` adds three columns for this; which students were added late is not stored separately.

| Change | Why |
| --- | --- |
| `batch_provision_jobs.late_join_node_id` (optional, references `teaching_class_machine_nodes.id`, `ON DELETE SET NULL`, index `ix_batch_provision_jobs_late_join_node_id`) | A late-join job is a separate job of the class, approved when it is created, and this column points it at the machine node it builds. A regular job is pointed at the other way round, by the node's `batch_job_id`, and the two never hold at once: a late-join job is not attached to the node, so recomputing the class status does not see it, and adding a student late cannot move the class out of ready for class. It is set only by `class_provision_service.submit_node_job` (when the job is created), and cleared only by `student_machine_mapping.clear_late_join_markers`, which `class_provision_service.revert_class_to_planning` calls: once a class is back to being set up, its roster is built again by the regular jobs and nobody counts as added late any more. The database also sets it to `NULL` when the machine node is deleted, which only happens while a class is being set up. |
| `fk_batch_provision_jobs_late_join_node_same_class`: `batch_provision_jobs (late_join_node_id, teaching_class_id)` references `teaching_class_machine_nodes (id, class_id)` (the new `uq_teaching_class_machine_nodes_id_class`) | The node a late-join job points at belongs to the job's class. The single-column foreign key `fk_batch_provision_jobs_late_join_node` stays in place to set the column to `NULL` when the node is deleted. It is created before the composite key on purpose. PostgreSQL fires the triggers of one event in the order of their names, and the name of a referential trigger ends in the trigger's OID written out in decimal, so for two constraints created one right after the other the name order is normally the creation order: deleting a node sets the column to `NULL` first, and the same-class check does not block the deletion. This holds only while both OIDs have the same number of digits. In practice it does not matter: a node is deleted only while its class is being set up, and by then no late-join job points at it, because a class gets late-join jobs only while it is ready for class, and `clear_late_join_markers` clears them when the class is sent back to being set up. |
| `teaching_class_students.late_join_error` (optional, up to 500 characters) | The internal message recorded when the network setup (firewall and the rest of the topology) of a late-added student fails after their machines are built. It is used to decide what a retry does and for troubleshooting. The text never appears in an API response: the API only says whether the setup failed (`late_join_failed`), and the roster shows "Network settings failed". Written by `class_late_join_service`, which also clears it when the network setup succeeds; `clear_late_join_markers` clears it too. |
| `governance_config.class_late_join_limit` (default 5, range 0–50) | How many students a teacher can add late to each class. It counts every student added late to the class, whoever added them; administrators are not limited, but the students they add still count; 0 means only administrators can add students late. The existing settings row gets the default of 5. |

`late_join_node_id` and the node's `batch_job_id` make `batch_provision_jobs` and `teaching_class_machine_nodes` point at each other, a cycle, so in the models both foreign keys on `late_join_node_id` (the single-column one and the composite one) are named and use `use_alter`, which adds them with `ALTER TABLE` after both tables exist.

Which students were added late is not a column. `student_machine_mapping.late_join_user_ids` derives it: the users who have a provisioning task in one of the class's late-join jobs (`late_join_node_id` is not `NULL`). Nothing else decides it, and nothing compares join times. Clearing the marker on the jobs therefore makes those students regular students again, and gives the late-addition places back.

Known limitation: if a class is sent back to being set up while a late-join job is still running, that job loses its marker and is treated as an ordinary job from then on.

The downgrade drops the three columns together with their values, so the recorded network-setup errors and the configured limit are lost; the jobs and the machines they built are kept. Existing late-join jobs remain as ordinary jobs of the class that no node points at; the machines they built keep working, but their students can no longer be recognised as added late, so they cannot be retried on their own.

## WireGuard config file fingerprint (`wgcfgfp01`)

`wgcfgfp01_peer_config_fp` adds `wireguard_peers.config_fingerprint` (optional, 64 characters), the fingerprint of a downloaded WireGuard config file described in the table above. Only manual config rows get one; the desktop app receives the current settings on every connection and does not need it. Existing rows are not backfilled: what was written into the files already issued is unknown, and `NULL` means "unknown, don't warn". The downgrade drops the column; activations then stop reporting outdated files, and nothing else changes.

Removing a manual config needs no column of its own. The row stays, inactive and revoked, with its `device_id` changed to `manual/removed/` followed by a random string, until the reconciler releases it after `WIREGUARD_REVOKED_RETENTION_DAYS` like any revoked app device (see [WireGuard architecture](/guides/wireguard-desktop-architecture)).

## Recycle bin (`trash01`)

What a user deletes goes to the recycle bin first. It can be restored for 30 days, and the scheduler deletes it permanently after that (see [Recycle Bin](/manual/recycle-bin) for how it is used). The recycle bin has no table of items of its own: being in it is a state of each row. `trash01_recycle_bin` makes the following changes.

| Change | Why |
| --- | --- |
| `trashed_at` and `trashed_by_id` on eleven tables: `resources`, `vm_templates`, `template_attachments`, `course_environments`, `course_environment_files`, `teaching_class_task_files`, `user_groups`, `user`, `user_feedback`, `teacher_judge_sessions`, `teacher_judge_script_artifacts` | When the row was moved to the recycle bin, and who deleted it (references `user.id`, `ON DELETE SET NULL`). Both columns are `NULL` for a row that is not in the recycle bin, so existing rows need no backfill. The expiry time is not stored; it is `trashed_at` plus a fixed 30 days (`recycle_bin.core.RETENTION_DAYS`). |
| `resources.trash_snapshot` (optional, JSON), `user.trash_was_active` (optional) | Values a restore has to write back and cannot work out from the current state; see "Redundancy kept on purpose" above. |
| `ck_user_trashed_deleted`: `trashed_at IS NULL OR deleted_at IS NOT NULL` | Deleting an account still uses the existing `deleted_at`, and the account row is never removed; `trashed_at` only means "still within the 30 days in which it can be restored". An account in the recycle bin is always a deleted one. Expiry and permanent deletion clear `trashed_at` and nothing else. |
| New table `trashed_backups` (`resource_vmid` references `resources.vmid`, `ON DELETE CASCADE`; `uq_trashed_backups_resource_volid`) | A backup is a file on PVE with no row to mark, so which backups are in the recycle bin is recorded separately. The rows go away with the machine. |
| `uq_user_groups_name_lower` and `uq_teacher_judge_sessions_week` no longer cover rows in the recycle bin (`trashed_at IS NULL` added) | What is in the recycle bin does not hold a name or a week: after deleting a group you can create a new one with the same name straight away, and after deleting a week's AI check you can start it again. If the name or week has been taken by the time of a restore, the service layer refuses; nothing is renamed automatically. |

Rules for reading:

- For a table whose model inherits `Trashable` (`app/models/trash.py`), ORM queries, `session.get` and relationship loads do not see rows in the recycle bin by default, so existing features need no extra conditions. To read rows in the recycle bin, use `with_trashed(...)` or `get_with_trashed(...)`.
- The filter applies to ORM SELECTs only. `update()`, `delete()` and hand-written SQL are not filtered, and `session.get` returns an object the same session has already loaded without querying again.
- Nothing is filtered while Alembic runs migrations (`alembic/env.py` wraps them in `trash_filter_suspended()`): revisions older than `trash01_recycle_bin` run before the tables have `trashed_at`, and some of them query through the current models. That switch is for Alembic only; application code always uses `with_trashed`.
- The `user` table is not filtered this way: audit records, AI usage and similar queries must still find deleted accounts, so they keep their explicit `deleted_at` conditions.
- A row in the recycle bin still exists, so foreign keys and the other unique constraints count it as usual. A query that has to count rows in the recycle bin must say so with `with_trashed`: quota, VMID allocation, the VMIDs of platform templates, and the "does it still have machines" checks before deleting an account or a PVE connection all do. Leaving it out means treating something that is still on PVE as if it were gone.
- Machines, templates and backups stay on PVE while they are in the recycle bin. A code path that can reach them without reading the row gets no help from this filter and has to check for itself: permission checks that let an administrator through without looking at the owner, users a machine is shared with, scheduled jobs that enumerate the PVE listing directly, and features that keep the VMID on another table (mining incidents, a class's provisioning records, spec change requests). For machines use `access.ensure_not_in_recycle_bin`, `resource_repo.is_resource_trashed` or `trashed_vmids`; for templates use `operations.trashed_template_vmids`.
- `trashed_at` and `trashed_by_id` are written only by `recycle_bin.core.mark_trashed` and `clear_trashed`.

To let another kind of data go to the recycle bin: make its model inherit `Trashable` and add the two columns and the foreign key in a migration; change the feature's delete to `mark_trashed` and keep the old hard delete as the function permanent deletion calls; add a handler under `services/recycle_bin/handlers/` and register it in `TrashKind` and `HANDLERS`; add `RecycleBinPage.kind.<kind>` to the three frontend locales; and finally go through the queries that read the table and decide which of them should count rows in the recycle bin.

The downgrade drops these columns and `trashed_backups`, and puts the two indexes back as they were. Whatever was in the recycle bin at that point reappears as ordinary data (except accounts, whose `deleted_at` is still set), and backups in the recycle bin return to the backup list. If a group in the recycle bin has the same name as a live one, or one week has both a check in the recycle bin and a new one, the indexes cannot be rebuilt: the downgrade stops and lists them, and you restore or permanently delete them in the recycle bin before downgrading.

## GPU changes (`gpuchg01`)

A VM's GPUs are changed through a spec change request of their own: the owner asks for one GPU, or none, and an administrator can add or remove several directly, up to 16 per machine (see "Request or change GPUs" in [Resource Detail](/manual/resource-detail)). A direct change is stored as a request too, approved when it is created, so the owner can follow it and apply it again. `gpuchg01_spec_change_gpu` makes the following changes.

| Change | Why |
| --- | --- |
| `specchangetype` gets the value `gpu` | A GPU change is a separate kind of request; its CPU, memory, disk and expiry columns stay `NULL`. |
| `spec_change_requests.target_node` (optional, up to 255 characters) | The node the machine has to move to so that every requested GPU has a slot there. `NULL` means it stays where it is. See "Redundancy kept on purpose" above for when it is rewritten. |
| `spec_change_requests.direct` (boolean, `NOT NULL`, default `false`; existing rows get `false`) | Marks a change an administrator made directly. It is created already approved, the owner can apply it again, and only an administrator can cancel it. |
| New table `spec_change_request_gpus`: `id`; `request_id` (references `spec_change_requests.id`, `ON DELETE CASCADE`, index `ix_spec_change_request_gpus_request_id`); `side`; `position`; `mapping_id` (up to 128 characters); `mdev_profile` (optional, up to 64 characters, empty for passthrough) | The GPU lists of a request, one row per GPU, so a machine can have several. `side` is `current` (what the machine had) or `requested` (what it should have afterwards), stored as a string with `ck_spec_change_request_gpus_side` rather than a PostgreSQL enum; `position` (`ck_spec_change_request_gpus_position`: `>= 0`) keeps the order, and `uq_spec_change_request_gpus_slot` makes `(request_id, side, position)` unique. The limit of 16 is checked by the service, not the database. |

The GPUs a machine actually has are always read from PVE; these rows only describe a request. What a machine should have after a reset, a snapshot rollback or a backup restore is the `requested` list of its most recently applied GPU change.

The migration is idempotent in both directions. The downgrade deletes every GPU change first (comparing `change_type::text`, so it also works on a database that never had the value), which removes their GPU rows through the cascade, then drops the table and the two columns. The `gpu` enum value stays, because PostgreSQL cannot remove an enum value; nothing uses it once the code is downgraded. The GPUs attached on PVE are not touched.

## Operation leases and GPU move reservations (`oplease01_vm_ops`, `oplease02_pending_tasks`, `oplease03_legacy_backfill`, `gpustor01_gpu_move_storage`)

`resource_operation_leases` is the cross-process per-VM mutex for PVE configuration changes. Its original columns are `vmid` (primary key), `operation`, `owner` (the unique token for this operation attempt), and `expires_at` (timezone-aware), with `ix_resource_operation_leases_expires_at`. Acquire and release are short transactions; the PVE call happens after the acquire transaction commits. An expired row may be taken by another operation only when its `pending_tasks` (below) is empty. A row that still has entries is first reconciled with PVE, and as long as one of them stays open the VM counts as busy. The owner check prevents an old owner from releasing a replacement lease.

`oplease02_pending_tasks` adds `resource_operation_leases.pending_tasks`, a non-null JSON text column whose default for newly inserted rows is `[]`. Each entry is a fence: it keeps the VMID blocked until it is settled, normally because a PVE task may still be changing the machine. The keys from `submitted_at` down are only present when they apply:

| Key | Meaning |
| --- | --- |
| `fence_id` | Unique id of the entry. |
| `task_id`, `node` | The UPID (empty while it is not known) and the node the task runs on. |
| `unknown` | `true` while there is no UPID: the request is about to be sent, or its answer never arrived. |
| `active_wait` | A process is waiting for the task to finish. |
| `owner`, `operation` | The lease attempt that wrote the entry. |
| `context_active` | The operation that wrote the entry has not ended yet. |
| `submitted_at` | When the entry was written; for a task, just before the request was sent. |
| `creates` | Only when the task creates the machine with the leased VMID: its `resource_type` and `name`, and for a clone the `source_vmid`. |
| `abandoned` | The machine was created, but the operation failed afterwards and handed it over for removal. |
| `started` | PVE has confirmed that the machine was created, and the platform is about to power it on or has done so. |
| `reclaim_attempts` | How often reconciliation has tried to remove the machine. |
| `ip_only` | There is no task; the entry only records that the IP of the VMID still has to be released. The name in its `creates` is empty, so it never leads to a machine being removed. |
| `legacy` | Written by the migrations described below. |

A unique `fence_id` identifies each submission, including an unknown placeholder; fallback and CAS removal use that id instead of treating an empty task/node pair as a shared identity. Before a task-producing PVE call, the lease writes an unknown placeholder with that `fence_id`; the PVE call is allowed only after the durable fence exists through the ordinary or owner-scoped write. The returned UPID replaces the same placeholder, so an expired or replaced lease cannot expose an unfenced UPID. If PVE is known to have refused the request, the placeholder is removed again. Entries are only ever changed by a compare-and-swap that still matches the owner and operation, and malformed fence data fails closed. If task registration fails, the operation aborts and an owner-scoped durable fallback is attempted rather than continuing with only an in-memory fence; if both pre-submission writes fail, PVE is not called. Multiple unresolved unknown placeholders therefore remain independent and cannot erase one another.

**When a fence is removed.** A fence without `creates` is removed as soon as PVE reports its UPID stopped. A fence with `creates` stays until the lease context ends, even after PVE has finished the task: if the process is killed before it registers the machine, the fence is the only trace of that machine and its IP. When the operation ends normally, the fences of finished tasks are removed, and the row is released if nothing is left. When it ends with an exception, the row keeps a record of the new machine unless the machine is confirmed to be gone: its creation fence, or a separate entry written by the cleanup that could not remove it. The record is marked `abandoned` if PVE had completed the creation successfully, and the lease expires immediately so that reconciliation can pick it up. As long as the outcome of a creation is unknown, the same lease refuses to create that VMID a second time (409).

**Reconciliation** settles the fences of operations that are gone, without an administrator (`operation_lease_service`, `lease_reconcile_service`). It runs when another operation wants the VMID, before `create_lxc`, `create_vm` and `execute_provision` build a machine, and every five minutes as part of the scheduler's deletion task (`process_pending_deletions_task`), where a failure is only logged. The last two take up to five expired rows in random order and start no further row after 15 seconds. A row whose context never signed off is left alone until ten minutes after the lease expired; a context that is still alive keeps renewing its lease, so by then it can no longer act on it. While a process waits for a task it renews the lease at most 15 minutes ahead, so a killed process does not block a VM for hours. PVE is then asked whether the task of each fence is over:

- With a UPID: PVE reports the task as stopped, or no longer knows it and does not list it as running.
- Without a UPID: ten minutes have passed since `submitted_at`, and no running task on the node, apart from open consoles, concerns the VMID or clones its source machine. A fence without `creates` is also over when PVE has no machine with that VMID. An `ip_only` entry only waits the ten minutes.

If PVE cannot be asked, the fence stays and a WARNING is logged. When every fence is settled, the row is deleted.

**Machines left half-created.** For a fence with `creates`, the end of the task is not enough, because the machine may exist without anyone knowing about it:

| State | What happens |
| --- | --- |
| PVE has no machine with that VMID | The fence is settled. The IP is released as well, unless something on the platform is registered under the VMID. |
| The VMID is registered on the platform (a resource, also in the recycle bin; a template; an approved request) | The fence is settled and nothing is touched. |
| The node is offline | The fence stays. |
| The machine is of the expected type but has no name and is locked by `create`, `clone` or `destroyed` | It is never removed automatically. The fence stays, the VMID and the IP remain blocked, and a WARNING is logged each time, until PVE finishes the machine or an administrator removes it on PVE. |
| Name and type match `creates` exactly, it is not a PVE template, and it is stopped or the fence is `abandoned` or `started` | The machine is removed, provided every other fence of the row is settled or points to the same leftover. |
| Anything else, for example a running machine that the platform did not power on | A WARNING is logged, the fence is removed, and the machine and its IP are left for an administrator. |

Name, template flag, lock and power state are read from the machine's own node, because the names and states in the cluster resource list lag behind. A running machine is stopped first and deleted in a later round. The fence stays until PVE no longer has the machine; a removal that did not work is repeated after ten minutes, and the delay doubles up to six hours.

**The IP of a failed creation** is released at once only if it is certain that no machine was left on PVE. Otherwise it stays allocated until reconciliation has confirmed that, and is then released in the transaction that deletes the row, so that a VMID that has been handed out again cannot lose its new IP. A creation that is killed after it took its lease but before it wrote its first fence leaves an expired row without entries; if such a VMID still holds an unclaimed IP ten minutes after the expiry, reconciliation adds an `ip_only` entry to the row. An IP that was reserved for a class or a quick practice becomes a reservation again, so that a retry gets the same address, unless the owner has given up its reservations: the quick practice is reclaimed, or the class is archived or back in planning and not locked. `release_ip` locks the owner's row for this check, and `class_capacity_service` locks the class row before it reserves or gives up addresses. `provision_class` reads the class again once it holds that lock and refuses if the class has been submitted or archived in the meantime.

**Reusing a VMID.** A VMID whose row is unexpired or still has entries is not allocated to a new machine, and a request does not adopt the machine behind it as its own. If a process is killed after it started a new machine but before it registered it, the request may therefore build a second one. The first one is removed by reconciliation, running or not, and its IP is released once it is gone. A process that was only stalled checks its lease again before it registers the machine, so it cannot register one that has been removed meanwhile.

The `oplease02_pending_tasks` migration backfills every row that existed before it added the column with an unknown legacy fence (`task_id=""`, `node=""`, `unknown=true`, `legacy=true`). `oplease03_legacy_backfill` covers databases that already applied the earlier migration with the column present and rows still at `[]`: it conservatively backfills every still-empty row present at that upgrade, because the previous release kept in-flight UPIDs only in process memory and there is no creation timestamp with which to prove idleness. Non-empty known or unknown fences are never overwritten. Reconciliation settles these fences too; nobody has to clear them by hand. A legacy fence does not say when it was written or what the task was doing, so the ten minutes count from the expiry of the lease, any clone running on the node counts as related, and no machine is ever removed because of it. An internal `resource_operation_lease_migration_markers` row records the backfill state and, on downgrade, a snapshot of the lease rows at the fixed-release boundary. A repeated upgrade without a downgrade does not fence reconciled rows or new rows again. Downgrading to `oplease02` retains the marker and fences while recording that boundary; older code may then create new `[]` rows or clear existing fences. Re-upgrading backfills `[]` rows that are new or changed since the snapshot, while preserving rows already idle or reconciled at the boundary and every non-empty fence. A marker from the previous revision without a snapshot causes a conservative full empty-row backfill. The server default for new rows remains `[]`; the `oplease02` column downgrade still drops its column.

`spec_change_requests.target_storage` is nullable text (up to 255 characters). For a GPU move, `NULL` is the legacy/unbackfilled state (non-moving requests also leave it `NULL`); `""` is the explicit shared-disk sentinel for a move with no local disks and no target pool; a non-empty value is the selected target storage. Approval/backfill and apply revalidate move rows in the allocation transaction. GPU reservations are scoped by `(connection_id, node, mapping_id, mdev_profile)`. GPU move storage validation uses exact VM footprints and fails closed when they are unreadable; general placement previews retain their existing approximate semantics.

## Cancellation metadata (`cancel01_spec_change`)

`cancel01_spec_change` adds the nullable columns `cancelled_by_id` (FK to `user.id`, `ON DELETE SET NULL`, indexed), `cancelled_at` (timezone-aware), and `cancel_comment`. The explicit cancellation path records the canceller, cancellation timestamp, and cancellation note while preserving the original `reviewer_id` and `reviewed_at`. For compatibility with older clients, it overwrites the legacy `review_comment` with the cancellation marker, so the original review note is not retained. Some automatic cancellation paths leave `cancelled_by_id` NULL. The migration is idempotent and its parent is `gpustor01_gpu_move_storage`.

## Pending restart after apply (`specrestart01`)

`specrestart01_apply_restart_pending` adds `spec_change_requests.apply_restart_pending` (boolean, `NOT NULL`, server default `false`; existing rows get `false`). An apply that shuts a running machine down sets it to `true` and commits before the shutdown is sent, and clears it once the machine is started again or it is confirmed that it should not be started (for example it is in the recycle bin), or when the request is cancelled. A retry after the background task was interrupted or the restart failed reads the flag together with the current power state to decide whether to start the machine after applying, instead of relying on the previous attempt's local `was_running` variable. The migration is idempotent in both directions and its parent is `oplease03_legacy_backfill`.

## Course environment draft request IDs (`envdraft01`)

`envdraft01_draft_request_id` adds `course_environments.draft_request_id` (UUID, nullable). It is the id the editor generates for a new environment and resends when it retries creating a draft, so a retry after the first response was lost continues the same draft instead of creating a duplicate; the primary key is still generated by the server. Existing rows get `NULL` and are not backfilled. The unique index `uq_course_environments_owner_draft_request` covers `(owner_id, draft_request_id)` only for live rows with a request id (`draft_request_id IS NOT NULL AND trashed_at IS NULL`), so a draft in the recycle bin does not block creating a new one with the same id, and restoring it after a new row took the id is refused by the restore path. The migration is idempotent in both directions and its parent is `specrestart01`.
