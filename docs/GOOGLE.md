# Google OAuth setup

1. Create a Google Cloud project and enable the Gmail API and Google Calendar API as needed.
2. Configure Branding and Audience in Google Auth Platform. For an external app in Testing, add the owner's account as a test user. Refresh tokens for an external testing project typically expire after seven days with these scopes. For long-term use, choose a suitable publishing status and check the verification requirements for sensitive and restricted scopes.
3. Create a **Desktop app** OAuth Client ID. Set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and the exact `GOOGLE_ACCOUNT_EMAIL` in `.env`. The default callback is `http://127.0.0.1:8765/`. You can select a different loopback port with `GOOGLE_REDIRECT_URI`.
4. Run `uv run secretary auth google` on a machine with a browser. On a remote host, use an SSH tunnel to the same loopback port and open the CLI link in your local browser. The official client validates state, uses PKCE, and requests offline access. Before saving credentials, the CLI checks the verified account and tests the enabled services.
5. Start the service and run `uv run secretary doctor`.

Gmail requests `gmail.modify` by default. Permanent deletion requires the full Gmail scope. Calendar requests event writes, calendar-list reads, and FreeBusy. Identity verification requests email and OpenID. Access tokens refresh automatically. The control database holds OAuth credentials encrypted with Fernet. Keep the encryption key in a protected location separate from backups. Authorize the account again if the key is lost or the configured scopes change.

- [Google OAuth for desktop apps](https://developers.google.com/identity/protocols/oauth2/native-app)
- [Refresh token expiration and revocation](https://developers.google.com/identity/protocols/oauth2#expiration)

## Google Calendar

Event colors, free/busy status, visibility, recurring instances, reminders, guest lists, RSVP, calendar-to-calendar moves, and Google Meet use the regular Calendar grant. Google limits moves to ordinary events and may create a Meet conference asynchronously. [Google Calendar Events](https://developers.google.com/workspace/calendar/api/v3/reference/events)

For secondary calendar creation, calendar properties, and personal subscription management, set `CALENDAR_MANAGEMENT_ENABLED=true`. Run `uv run secretary auth google` again, accept the calendar and calendar-list management scopes, and restart the service. Changes to calendar access permissions are outside the configured scopes. [Calendar authorization scopes](https://developers.google.com/workspace/calendar/api/auth)

## Google Tasks

1. Enable the **Google Tasks API** in the same Google Cloud project.
2. Set `TASKS_ENABLED=true` in `.env`. For read-only access, set `TASKS_READ_ONLY=true`. Leave `GOOGLE_TASKS_LIST_ID=@default` for the default list.
3. Run `uv run secretary auth google` again and accept the additional permission. The CLI verifies that it can read a task list. Restart the service.

Google Tasks uses `tasks` for writes and `tasks.readonly` for reads. The existing grant can still serve Gmail and Calendar while the Tasks grant is missing. [Google Tasks authorization](https://developers.google.com/workspace/tasks/auth)
