---
description: "The registration switches (self-registration, account creation on first Google login, approval), preparing to open registration, and setting up Google login."
---

# Registration Settings and Google Login

## The three registration switches

After logging in, an administrator can change three independent switches on the "User Management" page:

- **Allow self-registration** controls the sign-up entry on the login page and new email registrations. While it is on, any email domain is accepted; turning it off keeps existing accounts working, and administrators can still add users by hand.
- **Allow account creation on first Google login** controls whether a Google address that has no SkyLab account yet gets a student account the first time it logs in with Google. It is separate from email registration and needs neither SMTP nor Turnstile, because Google has already verified the address. While it is off, Google login keeps working for existing accounts, and a first-time Google login is told that the account is not registered. It only matters when Google login is configured (see below).
- **Require administrator approval** keeps its value even while both switches above are off. With approval on, every new account that finishes email verification, or is created by a first Google login, goes to "Pending registrations" and can log in only after an administrator approves it; the administrator can also reject it. Reopening registration reuses the approval setting in force at that time.

Even with manual approval off, a self-service email registration still has to follow the link in the verification email and set a password. A first Google login with account creation on also counts as a new registration. Changing the approval switch only affects accounts verified or created afterwards; accounts already in the pending list still need an administrator's decision.

## Students a teacher added to a class roster in advance

When students have no account yet, a teacher can click **Add to roster now** on the class roster (see [Class setup](/manual/class-setup#students-not-registered)). The platform keeps a student account for each email, with the status "Email not verified": the account cannot log in, but the class machines are built for it as usual.

A student who finishes registering with the same email takes over that account and its machines. Any of these paths works, and each is still governed by the switches above:

- **Email registration**: the student registers the usual way; the verification email goes to this address, and following the link sets the password. "Allow self-registration" must be on.
- **Google login**: the first Google login completes the registration. "Allow account creation on first Google login" must be on; while it is off, the student is told that the account is not registered. The same applies to an account whose owner started an email registration but has not followed the verification link: a Google login finishes it.
- **LDAP login**: the first login with the school account completes the registration. **Auto-create Accounts** must be ticked in the [LDAP](/manual/ldap) settings.

With "Require administrator approval" on, an account completed by email or Google still goes to "Pending registrations" first; LDAP skips approval, the same as accounts created on first LDAP login. When none of the three paths is open, **Add to roster now** does not appear on the teacher's roster, and an administrator has to create the accounts first.

Every time a teacher adds students this way, the [audit log](/manual/audit) records who did it, for which class, and how many emails were added (the first 20 are listed). An account left behind by a misspelled email can be deleted under "User Management" (reclaim its machines first if any were built).

## Before opening registration

- "Allow self-registration" can only be turned on when the backend can send mail (`SMTP_HOST` and `EMAILS_FROM_EMAIL`). Outside the `local` environment it also needs both Cloudflare Turnstile keys and a real SMTP server rather than `mailcatcher`; with `ENABLE_SIGNUP=true` the backend refuses to start without them (see [Deployment](/guides/deployment#_2-environment-variables)). The Google switch has none of these requirements.
- Until the settings have been saved in the admin UI once, "Allow self-registration" starts from `ENABLE_SIGNUP` in `.env` (and stays off while the requirements above are missing), and the Google switch starts from the same value; after saving, the admin UI settings are authoritative.
- When upgrading from a version without the Google switch, its migration copies the current value of "Allow self-registration" into it, so the upgrade does not change who can log in.

## Setting up Google login

1. In the Google Cloud Console, under **Google Auth Platform → Clients**, create or pick a Web application OAuth client and set the site's Authorized JavaScript origins.
2. Put the OAuth **Client ID** into `GOOGLE_CLIENT_ID` in `.env`, then rebuild the frontend and recreate the backend (`docker compose up -d --build frontend backend`). It is not an API key, and the client secret is not needed.

The backend verifies the Google ID token's audience and verified email, but does not filter accounts by school or education domain. Which Google accounts may authorise is decided under **Google Auth Platform → Audience**:

- **Internal:** only accounts in the school's Google Workspace / Cloud Identity organisation can log in. The Google Cloud project must belong to that organisation; personal projects cannot use internal mode.
- **External:** any Google account, including personal Gmail, can authorise. To restrict who gets in, combine it with "Require administrator approval" above, or turn off "Allow account creation on first Google login" and create the accounts by hand.
