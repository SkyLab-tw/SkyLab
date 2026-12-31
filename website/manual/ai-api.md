# AI API

Request your own API key and call the campus AI models from your own code with any OpenAI-compatible client, or chat with them right in the browser. Sidebar: AI Services → AI API. Path: `/ai-api`.

## Who can use it

Every signed-in user: students, teachers and administrators. Each person only sees their own keys, requests and usage. The only difference between roles is the key validity periods you can request (see [Fields and options](#fields-and-options)).

## Before you start

- A key is only issued after an administrator approves your request. Plan for the review time.
- To find out which models you can use before you request a key, open the **Models** tab. It does not need a key.
- Keys start with `ccai_`. Treat a key like a password: do not paste it into assignments, screenshots or public repositories.

## Step by step

### Request a key

1. Click **Request Key** (top right, or in the middle of an empty tab).
2. Enter a **Key Name**, for example the course or project name. It is only a label for you and can be renamed later.
3. Describe the **Purpose of Request** in at least 10 characters: which course or project, and what you will build. The reviewer reads this.
4. Choose the **Key Validity Period**.
5. Click **Submit Request**. The dialog closes and the **Request History** tab opens, where the request shows **Pending Review**.

![Request a key (numbers match the steps above)](/manual-shots/en/ai-api/s01.webp)

### Wait for approval

1. Keep the page open, or come back later. While a request is pending, the page refreshes itself and pops up a message when it is approved or rejected.
2. **Approved**: the key appears in the **API Keys** tab with the status **In Use**. The validity period counts from the moment of approval.
3. **Rejected**: read the **Review comment** in **Request History**, adjust the purpose and submit a new request.

![Wait for approval (numbers match the steps above)](/manual-shots/en/ai-api/s02.webp)

### View and copy your key

1. Open the **API Keys** tab. The list shows only the start of each key.
2. Click the underlined key name to open **API key details**.
3. Use the copy buttons next to **API key**, **Key name** and **Base URL**.
4. **Copy cURL command** copies a ready-to-run command that lists the available models with your key filled in. Run it in a terminal to check that the key works.

The details also show the **Status**, **Created**, **Expires** and **Account quota** (points per minute, shared by all keys of the account; shown as Unlimited when there is no limit) of the key. The full key is only shown for keys that are **In Use**.

![View and copy your key (numbers match the steps above)](/manual-shots/en/ai-api/s03.webp)

### Make your first call with API Quick Start

1. Click **API Quick Start**.
2. **Copy your connection details**: copy the **Base URL** and the **API key**. If you have more than one usable key, choose one first.
3. **Find the available models**: copy the command and run it. The `id` of each model in the reply is the model name to use in your code. The same list is on the **Models** tab.
4. **Run an example**: choose the API type (**Responses** or **Chat Completions**) and the language (**JavaScript**, **Python**, **Bash (macOS/Linux)** or **CMD (Windows)**), copy the code, then replace `YOUR_API_KEY`, `MODEL_NAME` and `INPUT`.
5. If a call fails, open **Got an error?** at the bottom for the meaning of 401, 429, 413 and 502.

The Base URL ends with `/api/v1/ai-proxy`. The examples use the official OpenAI SDKs, so any OpenAI-compatible tool works with the same Base URL and key. More curl examples are in the [AI API user manual](/guides/ai-api-user-manual).

![Make your first call with API Quick Start (numbers match the steps above)](/manual-shots/en/ai-api/s04.webp)

### Chat with a model in the browser

1. Open the **API Chat** tab. It uses your own usable keys.
2. Choose a model. If you have more than one usable key, you can also choose the key.
3. Type a question and press Enter (Shift + Enter for a new line), or click **Send**. The reply appears as it is generated; click **Stop responding** to stop it. The part already shown is kept and marked **Stopped**.
4. Click **New conversation** to start over. Previous conversations are listed under **Local conversations**; click one to reopen it. Hover over a conversation to show its delete icon. On narrow screens such as phones, **Local conversations** becomes a drop-down list, next to buttons for deleting the current conversation and starting a new one.

If you scroll up to read earlier messages while a reply is coming in, the view stays where you are; click **Jump to latest** to return to the newest reply. Each reply has a copy icon for copying the whole reply, and code blocks show a copy button in their top-right corner when you hover over them. If you switch to another tab and come back, your unsent message and any reply still being generated are kept.

If you have no usable key, the tab shows an **API key** field where you can paste a key and click **Use key**.

Conversations are stored only in this browser and are lost when you clear the browser data. Calls made here count toward your usage like any other call.

![Chat with a model in the browser (numbers match the steps above)](/manual-shots/en/ai-api/s05.webp)

### Rename a key

1. In **API Keys**, open the **⋮** menu of the key and choose **Rename**.
2. Type the new name and press Enter (or click the check mark). Press Esc to cancel.

![Rename a key (numbers match the steps above)](/manual-shots/en/ai-api/s06.webp)

### Regenerate a key

1. Open the **⋮** menu and choose **Regenerate key**.
2. Confirm with **Regenerate**. The old key stops working immediately.
3. The details dialog opens with the new key. Update your programs with it.

The new key keeps the same name and expiry date; the account quota is shared by the whole account and is not reset by regenerating. An expired key cannot be regenerated; submit a new request instead.

![Regenerate a key (numbers match the steps above)](/manual-shots/en/ai-api/s07.webp)

### Delete a key

1. Open the **⋮** menu and choose **Delete**.
2. Confirm with **Delete**.

The key disappears from your list and new calls with it fail at once. Calls already accepted finish and their usage is recorded.

![Delete a key (numbers match the steps above)](/manual-shots/en/ai-api/s08.webp)

### See inactive keys

Keys that no longer work are hidden below the table. Click **Show inactive keys (n)** to list them, and **Hide inactive keys** to collapse them again.

![See inactive keys](/manual-shots/en/ai-api/s09.webp)

### Check your usage

1. Open the **My Usage** tab.
2. Choose **7 days**, **30 days** or **90 days**. The dates covered are shown next to the switch.
3. **API Usage** shows **Total Calls**, **Input Tokens** and **Output Tokens**, a daily token chart, and a breakdown by model.
4. **Call Details** lists every call, newest first: **Date**, **Model**, **API Key source**, **Input Tokens**, **Output Tokens** and **Status**. Click a row to see the **Request ID**, **Request type**, **Total Tokens**, **Processing time** and any error message. Use **All**, **Succeeded** or **Failed** next to the **Call Details** heading to show only calls in that state; **Failed** includes calls that ended in an error or were cancelled.
5. Records show 10 per page; use the page numbers or the arrows (**Previous page**, **Next page**) below the list to page through them. Changing the time range or the status filter goes back to the first page.

Only calls made with your own keys are counted.

![Check your usage (numbers match the steps above)](/manual-shots/en/ai-api/s10.webp)

### See the available models

1. Open the **Models** tab. You can see it before you have a key or have requested one.
2. The list shows the models you can call right now. The **Model name** is the value to put in `model` in your code.
3. Click the copy button after a name to copy the model name.

If the list cannot be loaded for the moment, an error is shown. Click **Retry** to try again.

![See the available models (numbers match the steps above)](/manual-shots/en/ai-api/s11.webp)

## Fields and options

| Field | Meaning | Notes |
| --- | --- | --- |
| Key Name | A label to tell your keys apart | Required, up to 20 characters. Can be renamed later |
| Purpose of Request | What you will use the key for; shown to the reviewer | 10 to 2000 characters |
| Key Validity Period | How long the key works after approval | Students: 1 day, 7 days, 30 days (default) or 90 days. Teachers and administrators: 1 day, 7 days, 30 days or Never expires (default) |

Key statuses in **API Keys**:

| Status | Meaning |
| --- | --- |
| In Use | The key works |
| Expired | The validity period has passed; submit a new request |
| Replaced | The key was regenerated and the new key replaced it |
| Disabled | The key was revoked and cannot start new calls |

Request statuses in **Request History**: **Pending Review**, **Approved**, **Rejected**.

## Limits and behaviour to know

- You can have at most 3 requests waiting for review at the same time.
- The per-minute quota is counted in points per account and shared by all of its keys; it is shown in the key details (20 points for students and 50 for teachers by default; administrators can change it or set it to unlimited). Each call takes points according to the model: by default every model allows 20 calls per user per minute at 1 point each, and when an administrator sets a model's per-user calls per minute N, each call takes 20 ÷ N points instead; models without a call limit take no points, and offline models cannot be called. Running out of points, or going over the number of requests allowed at once, returns 429; wait for the `Retry-After` delay and try again. `GET /rate-limit/status` shows the remaining points and how many more calls each model allows.
- When many people are using the API, requests queue for up to 120 seconds; a full queue or a long wait returns 503. Wait for the `Retry-After` delay and try again.
- A request that is too large returns 413. A model that does not respond returns 502.
- When a key expires it stops working and cannot be regenerated. The request record is kept.
- The tab counter on **API Keys** shows the number of usable keys; the counter on **Request History** shows the number of pending requests.
- Administrators can see that your key exists and when it was last used, but they cannot read the full key.

## Related

- [AI API user manual](/guides/ai-api-user-manual) — curl examples, error codes and SDK usage
- [AI API review](/manual/ai-api-review) — how administrators review requests
- [Key Management](/manual/ai-api-keys) — how administrators manage issued keys
