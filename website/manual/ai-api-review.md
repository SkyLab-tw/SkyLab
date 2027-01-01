# AI API review

Review the AI API key requests that users submit on their AI API page. Approving a request immediately issues the applicant a key that starts with `ccai_`. Sidebar: Review → AI API review. Path: `/ai-api-review`.

## Who can use it

Administrators only. The page is not in the sidebar for other roles, and the backend refuses review actions from anyone else.

## Before you start

- The platform's public AI API URL (`AI_API_PUBLIC_BASE_URL` in the deployment host's `.env`) must be set. If it is empty, approval fails and no key is issued.
- Users submit requests from [AI API](/manual/ai-api). Each request carries a key name, a purpose and the validity period the applicant chose.

## Step by step

### Find requests that need a decision

1. Open the page. The **Pending** tab is selected.
2. Switch to **Approved**, **Rejected** or **All** to look back at history. The number on each tab is the count of requests in that status.
3. The list refreshes automatically, so new requests appear without reloading the page.

![Find requests that need a decision (numbers match the steps above)](/manual-shots/en/ai-api-review/s01.webp)

### Read a request

Each row shows the **Requester** (name and email), **Key Name** (with the key's **validity period** underneath), **Purpose**, **Status**, **Requested At** and **Reviewed At**. A purpose longer than 60 characters is cut off; hover over it to read the whole text, or open the review dialog, which shows it in full.

![Read a request](/manual-shots/en/ai-api-review/s02.webp)

### Approve a request

1. Click **Approve** in the **Actions** column of a pending request.
2. Check the requester, key name, key validity period, request time and purpose in the dialog.
3. Optional: type review notes. The applicant sees them as the review comment.
4. Click **Confirm Approval**.

The key is issued at once and appears in the applicant's **API Keys** tab. Its validity period (the one chosen in the request) starts counting from the moment of approval. The per-minute quota is counted per applicant account (shared by all of its keys) and set in the quotas section of **Resource Policies** and in **User Management**.

![Approve a request (numbers match the steps above)](/manual-shots/en/ai-api-review/s03.webp)

### Reject a request

1. Click **Reject** in the **Actions** column of a pending request.
2. Type review notes that explain why, so the applicant knows what to change.
3. Click **Confirm Rejection**.

The applicant sees the request as rejected, with your notes, in their **Request History** tab.

![Reject a request (numbers match the steps above)](/manual-shots/en/ai-api-review/s04.webp)

## Fields and options

| Field | Meaning | Notes |
| --- | --- | --- |
| Status tabs | **Pending**, **Approved**, **Rejected**, **All** | Each page lists 100 requests; use the pager below the table when there are more |
| Review notes | Comment stored with the decision and shown to the applicant | Optional, up to 2000 characters |

## Limits and behaviour to know

- A review cannot be changed. Once a request is approved or rejected, the **Actions** column shows its review notes (or "—") instead of buttons.
- To decide several pending requests at once, tick them in the left column and click **Approve** or **Reject** in the selection bar. The dialog lists the ticked requests, and the review notes you type there are saved on every one of them. Requests that fail stay ticked, with the reason shown on their row (except those already reviewed by another administrator).
- You cannot change the validity period during review. The key gets the period the applicant chose.
- Approval is refused when the requested period is no longer allowed for the applicant's current role, for example a request for a key that never expires from someone who is now a student. Reject it and ask them to request a period they are allowed.
- Approval fails if the public AI API URL is not set. Configure it first, then approve again.
- If two administrators review the same request at the same time, only the first decision counts; the second gets an error.
- Each decision is recorded in the audit log.

## Related

- [AI API](/manual/ai-api) — where users request keys and see the result
- [Key Management](/manual/ai-api-keys) — manage keys after they are issued
- [AI Usage Monitoring](/manual/ai-monitoring) — see how issued keys are used
- [Audit Log](/manual/audit) — history of review decisions
- [AI API user manual](/guides/ai-api-user-manual) — what applicants do with their key
