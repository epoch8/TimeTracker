# Client Portal Feature

## Overview

The Client Portal provides a simplified interface for client users to view their projects, invoices, and time entries, and to perform selected client-facing actions (approvals, comments, issue reporting, quote responses, and online payments). This feature allows you to grant clients access to their own data without exposing internal system functionality or other clients' information.

**Related:** For internal users (e.g. subcontractors) who should see only certain clients and projects in the **main app**, use the **Subcontractor** role and assigned clients instead. See [SUBCONTRACTOR_ROLE.md](SUBCONTRACTOR_ROLE.md).

## Features

- **Dashboard**: Overview of projects, invoices, and time entries (customizable widgets)
- **Projects View**: List of all active projects with statistics and links to time entries and comments
- **Invoices View**: List of invoices with filtering options (all, paid, unpaid, overdue)
- **Invoice Details**: Detailed view of individual invoices; online payment when configured
- **Time Entries**: View time entries for projects with filtering capabilities
- **Approvals**: Review and approve/reject time entry approval requests
- **Quotes**: View quotes and accept or reject them
- **Issues**: Report and track issues (when enabled per client)
- **Prepayment**: Money paid in advance, the invoices paid from it and what is left (with the Prepayments module)
- **Notifications**: In-app notification center with mark-as-read actions
- **Documents**: Download client and project attachments shared with the portal
- **Reports**: Project and invoice summaries with date-range selection and CSV export
- **Activity Feed**: Client-visible project activity and comments

## Enabling Client Portal Access

**Enable Client Portal** in the client record is the switch for the whole portal. While it is off, or while the client is inactive, nobody opens this portal, whatever the way to sign in. Everybody gets the same answer, "Access is closed.", without a reason. A survey link from an email opens without signing in, so it also works while the portal is closed; it shows only the survey.

There are **three ways** to grant client portal access. Choose based on who needs access:

### External clients (recommended)

For customers who should **only** view their invoices, projects, and time entries (no main app):

1. Navigate to **Clients** → edit the client record
2. Enable **Client Portal** and set a **portal username** (and password of at least 8 characters, or send the password-setup email). The portal also opens without a username and a password; then only users with portal access can enter it
3. Choose what the client sees, see [Choosing What a Client Sees](#choosing-what-a-client-sees)
4. Share the login URL: **`/client-portal/login`** (clients may also sign in at **`/login`** with the same portal username and password)

This uses dedicated portal credentials on the `clients` table (`portal_username`, `portal_password_hash`). The client never needs a user account under Admin → Users.

A user account and a client portal should not share a username, in any letter case. The client record refuses a name that a user account already has, and the user form refuses a name that a client portal has, open or closed. If there is such a pair, rename one of the two; closing the portal always works.

### External clients with single sign-on

If `OIDC_CLIENT_PORTAL_ENABLED` is set, people of your clients can sign in with your OIDC provider instead of a portal password:

1. Enable **Client Portal** in the client record
2. Share the login URL **`/client-portal/login`**; the button **Single Sign-On** leads to the provider. After the first sign-in the person reads that the access is not set up yet
3. Open **Clients** → **Waiting for access**, compare the email with the client, choose the client and press **Give access**. Everybody who may edit a client can do it, for the clients they may edit; the whole list of those who wait is visible to them
4. The person signs in again and sees the portal of this client

**Dismiss** takes somebody off the list; another sign-in puts the person back. The list keeps the 200 latest people: above that the one not seen for longest goes, and comes back with the next sign-in.

No user account is created. The client record shows the **People who can sign in**, each with the email, the name and the last sign-in. **Remove** closes the portal for this person at once; the others stay signed in. One person can open the portal of one client. A closed portal keeps its people: open it again, and they can sign in. With `AUTH_METHOD=oidc` this is the only way for clients: portal passwords and links to set them are not accepted. Setup, and who gets where: [OIDC Setup](admin/configuration/OIDC_SETUP.md#clients-in-the-client-portal).

### Internal users with portal access

For staff who use the main app **and** need to view a client's portal data:

1. Navigate to **Admin** → **Users**
2. Click **Edit** on the user
3. In **Client Portal Access**, check **Enable Client Portal** and select the client. This never opens the portal itself: if it is closed, the form saves the user and reminds you to open the portal in the client record
4. Optionally check **Portal only (no main app access)** to restrict the user to `/client-portal` only (they will be redirected away from the main UI after login)
5. Click **Save**

The user can access the portal at `/client-portal` after signing in (at `/login` unless portal-only is enabled).

### Login URLs

| Account type | Login URL |
|--------------|-----------|
| Client-record portal (external) | `/client-portal/login` or `/login` (unified login) |
| Client with single sign-on (external) | `/client-portal/login`, button **Single Sign-On** |
| User with portal access (internal) | `/login` (main app) or `/client-portal` if already signed in |

**Unified login:** The main `/login` page accepts native client portal credentials when no matching `User` account exists. Successful authentication creates a `client_portal_id` session and redirects to `/client-portal/dashboard`. If the username matches a portal client but the password is wrong, login fails without creating a new user (even when self-registration is enabled). Portal usernames are matched case-insensitively.

**Logout:** Signing out from the client portal (`/client-portal/logout`) or from the main app (`/logout` for portal users) returns to `/client-portal/login`. A client who used single sign-on is signed out at the provider too, if `OIDC_POST_LOGOUT_REDIRECT_URI` is set.

### Closing the portal and ending sessions

These end every open session of the portal and the links to set a password sent earlier:

- closing the portal, or making the client inactive in any way (archive, bulk status change, import);
- changing the portal password, or the password of a portal-only user of this client. A portal-only user who changes their own password stays signed in in that browser;
- the button **End all portal sessions** in the client record.

If the same person comes back later, they sign in again: opening the portal does not bring old sessions back. A closed portal keeps its username and forgets its password, so set a new password when you open it again. The first portal password ends nothing. Signing out in one browser does not sign out the others. A portal-only user who is moved to another client signs in again; the people of both clients stay signed in. Removing one person who uses single sign-on ends the sessions of this person only.

**How long a session lasts:** a session of a client or a portal-only user ends when the portal was not used for `PERMANENT_SESSION_LIFETIME` (a day by default). Portal-only users get no "remember me" cookie; staff users do.

Staff users who only view a portal lose the portal while it is closed, never the main app, and their sessions are not ended.

A password changed at an external sign-in service does not reach TimeTracker. Press the button after changing it there.

**When the contact person of a client changes:** set the new email address in the client record, set a new portal password, and check the message after saving. If the person has a user account, deactivate it or change its password too. The button **End all portal sessions** only ends open sessions: whoever knows the password can sign in again. It does not affect API tokens bound to the client: switch those off separately. The message counts unpaid invoices that still carry another address, because reminders go to the address on the invoice.

**Session limit:** set `CLIENT_PORTAL_SESSION_MAX_HOURS` to make clients sign in again after that many hours, however active they are. The default `0` is no limit. It does not apply to staff users.

## Choosing What a Client Sees

**What the client sees** in the client record has a tick for each section: projects, invoices, notifications, approvals, messages, quotes, documents, reports, activity, issues and, with the Prepayments module on, prepayment. The dashboard is always open and shows only the open sections. A closed section:

- is not in the menu, and its pages, forms and downloads answer 404 (the portal API answers 403);
- leaves the other pages too: its widgets, numbers, report blocks, CSV rows, feed events, and the project names in issues;
- creates no notifications and no notification emails, and the old ones are neither listed nor counted. If only **Notifications** is closed, the emails about the open sections still go out.

An email that you send yourself, for example an invoice, does not depend on the sections.

**Prepayment** is open by default like every other section. After the update, a client with an open portal sees its [prepayment](PAYMENT_TRACKING.md#prepayments) without anybody choosing it, as soon as the module is on and money is recorded, also a client whose sections were chosen before. Take the tick off to keep it from a client, or leave `prepayment` out of `CLIENT_PORTAL_DEFAULT_SECTIONS`. While the module is off the client record has no tick for it, and saving the record chooses nothing. An invoice still says that it was paid from the prepayment while the section is closed. Its PDF, the same document that the client gets by email, also says how much was left on the day of the invoice.

**Hours** is one list:

| Choice | What the client sees |
|--------|----------------------|
| All tracked time | Every finished entry of its active projects with names and times, plus hourly rates, estimates and budgets. The default |
| Only in invoices | No hours outside the invoices |
| Summary | Billed hours by month and project. A period is widened to whole months, so the hours of a day can't be found out |
| Every entry | Billed hours by entry with the person, the comment and the invoice |

Billed hours are the hours of the time entries on the lines of the issued invoices of this client. Hours in a draft, in a cancelled invoice or in no invoice are not shown, and neither are hours covered by the prepaid plan of the client: an entry it covers in part shows the rest, one it covers fully is not listed. A quantity that was changed by hand on the invoice, or typed in without entries, does not change these hours. They stay with the client of the invoice if the project moves to another client later. Hours name their projects also when the section **Projects** is closed. A request for approval always names the project, the task, the day and the hours it asks about; close **Approvals** if a client should not get such requests. What the lines of an invoice say does not depend on this choice: it depends on how the invoice was made.

The portal API (`/api/v1/portal`) follows the same choices. `GET /time-entries` returns the latest 200 rows. For billed hours it returns the day in `start_time`, no `end_time`, and `null` for what the client may not see. For all tracked time it also includes completed projects and running timers, unlike the pages.

### Defaults for clients nobody chose for

| Setting | Meaning |
|---------|---------|
| `CLIENT_PORTAL_DEFAULT_SECTIONS` | Open sections, comma-separated: `projects`, `invoices`, `time_entries`, `notifications`, `approvals`, `messages`, `issues`, `prepayment`, `quotes`, `documents`, `reports`, `activity`. Empty: all |
| `CLIENT_PORTAL_DEFAULT_TIME_DETAIL` | `summary` or `detailed`. Empty: all tracked time |

An unknown value, or a list without a single name, stops the start, and the start log names the defaults in use. Saving the client record with the portal open saves the choice of every section, so a default changed later does not touch its sections. The hours are saved too, except **All tracked time**: it means "as on the server". It is offered only while `CLIENT_PORTAL_DEFAULT_TIME_DETAIL` is empty, and setting that later also limits the clients saved with it.

A new portal page has to be added to `PORTAL_ROUTES` in `app/services/client_visibility.py` with its section, otherwise it answers 404. The same file decides what is visible; the pages take hours only from `ClientTimeService`.

### User Requirements (user-based portal)

For a user to access the client portal:
- `client_portal_enabled` must be `True`
- `client_id` must be set to a valid client ID
- The user must be active (`is_active = True`)
- The assigned client must be active (`status = 'active'`) and its portal enabled (`portal_enabled = True`)

## Access Control

- Client portal users can only see data for their assigned client
- They cannot access:
  - Other clients' data
  - Internal admin functions
  - User management
  - System settings
- All portal routes require authentication and portal access verification. The rule is `resolve_portal_access()` in `app/utils/client_portal_session.py`; it runs before each request, and an error in it never opens the portal
- Native client login clears any stale main-app session keys to avoid preference/session conflicts

## Portal Routes

### Authentication
- **Login**: `/client-portal/login` (native client credentials) or `/login` (unified login for the same credentials)
- **Logout**: `/client-portal/logout` (always redirects to `/client-portal/login`)
- **Set password**: `/client-portal/set-password?token=...` (password setup email link)

### Dashboard
- **URL**: `/client-portal` or `/client-portal/dashboard`
- **Description**: Overview page showing statistics and recent activity. Clients can **customize the dashboard**: choose which widgets to show (stats, pending actions, projects, recent invoices, recent time entries) and their order. Preferences are stored per client (or per user when logged in as a portal user). Use the "Customize dashboard" button to change layout.
- **Preferences API**: `GET /client-portal/dashboard/preferences` returns current widget layout; `POST /client-portal/dashboard/preferences` with body `{ "widget_ids": [...], "widget_order": [...] }` saves the layout.

### Projects
- **URL**: `/client-portal/projects`
- **Description**: List of all active projects for the client, with links to time entries and project comments

### Project Comments
- **URL**: `/client-portal/projects/<project_id>/comments`
- **Description**: View and post client-visible comments on a project

### Invoices
- **URL**: `/client-portal/invoices`
- **Query Parameters**:
  - `status`: Filter by status (`all`, `paid`, `unpaid`, `overdue`)
  - `page`: Page of the list, 50 invoices each
- **Description**: List of issued invoices with filtering options. The portal shows invoices with the status issued, sent, overdue or paid. Drafts and cancelled invoices are not listed, not counted in the totals, and answer 404 on their page, PDF and payment links; the portal API follows the same rule

### Invoice Detail
- **URL**: `/client-portal/invoices/<invoice_id>`
- **Description**: Detailed view of a specific invoice. When something of it is paid from the [prepayment](PAYMENT_TRACKING.md#prepayments), it shows under the total how much came from it, what the client paid itself, and the credit notes

### Payments
- **Checkout**: `/client-portal/invoices/<invoice_id>/checkout`
- **Success return**: `/client-portal/payment/success?invoice_id=<id>`
- **Description**: Start online checkout when a payment gateway is configured; success is confirmed from gateway capture (PayPal) or invoice payment status after return

### Prepayment
- **URL**: `/client-portal/prepayment`
- **Description**: A block for each [prepayment](PAYMENT_TRACKING.md#prepayments) of the client: what is left, and every amount received, returned and paid for an invoice, which add up to it. The page says after which invoice this is left while the PDF of that invoice says the same amount, otherwise that it is left as of today, for example after a credit note or when money is recorded later. Currencies are never added together. An amount received shows its day, the original amount and rate, the legal entity of the client that paid, and the reference. A prepayment for one project names the project also when the section **Projects** is closed, and the invoices have no links when **Invoices** is closed
- **Not shown**: internal notes, who recorded the money, drafts that are to be paid from the prepayment, the estimate after unbilled work, and money that was taken for an invoice and given back
- **404**: the section is closed, no money is recorded, or the Prepayments module is off. The menu has no link then

### Quotes
- **URL**: `/client-portal/quotes`
- **Detail**: `/client-portal/quotes/<quote_id>`
- **Accept/Reject**: `POST /client-portal/quotes/<quote_id>/accept` and `/reject`

### Time Entries
- **URL**: `/client-portal/time-entries`
- **Query Parameters**:
  - `project_id`: Filter by project
  - `date_from`: Filter entries from this date (YYYY-MM-DD)
  - `date_to`: Filter entries to this date (YYYY-MM-DD)
  - `page`: Page of the list, 50 rows each
- **Description**: List of time entries with filtering capabilities. The totals below the list count all pages

### Approvals
- **URL**: `/client-portal/approvals`
- **Detail**: `/client-portal/approvals/<approval_id>`
- **Actions**: `POST .../approve`, `POST .../reject`
- **Description**: Pending and historical time entry approvals for the client

### Issues
- **URL**: `/client-portal/issues`
- **New**: `/client-portal/issues/new`
- **Detail**: `/client-portal/issues/<issue_id>`
- **Description**: Issue reporting when the section is open and `portal_issues_enabled` is true for the client; the client record sets both (available to both native and user-based portal auth)

### Notifications
- **URL**: `/client-portal/notifications`
- **Mark read**: `POST /client-portal/notifications/<id>/read`
- **Mark all read**: `POST /client-portal/notifications/mark-all-read`
- **Invoices**: the client is told about an invoice once, when it is issued, not when its draft is created. A notification that the client already has about a draft is updated at the issue with the final number and amount and marked unread. A part payment recorded on a draft sends the client nothing. Notifications about an invoice the portal no longer shows, for example a cancelled one, are neither listed nor counted as unread
- **Quotes**: the client is told about a quote once, when it is saved as visible to the client. Later edits and files attached to a hidden quote send nothing

### Documents
- **URL**: `/client-portal/documents`
- **Download**: `/client-portal/documents/<attachment_id>/download?type=client|project`
- **Description**: Client and project attachments visible to the client; `type` disambiguates client vs project attachment IDs

### Reports
- **URL**: `/client-portal/reports`
- **Query Parameters**:
  - `days`: Date range in days (1–365, default 30)
  - `format=csv`: CSV export download
- **Description**: Client reports: project progress, invoice/payment summary, task/status summary, time by date, and recent time entries. All data is scoped to the authenticated client.

### Activity Feed
- **URL**: `/client-portal/activity`
- **Description**: Unified feed of client-visible events: project and time-entry activities for the client's projects, and non-internal comments. Internal-only comments are excluded. Comments need the section Projects, time-entry activities need all tracked time, project activities need both.

### Real-time updates
- The client portal uses **Flask-SocketIO** for real-time notifications. When a client has the portal open, they join a room `client_portal_{client_id}` after connecting. The server emits:
  - **client_notification**: when a new in-app notification is created (e.g. new invoice, quote, approval request). The client can show a toast.
  - **client_approval_update**: when a time entry approval is requested or when an approval is approved/rejected. The client can show a toast.
- **Auth**: Only connections with a valid client portal session (either `client_portal_id` or `_user_id` with portal access) can join their client room. No cross-client access.
- **Fallback**: If WebSockets are unavailable, the portal works without real-time updates; notification and approval counts still update on the next page load.

## Database Schema

### User Model Changes

Fields on the `users` table:

```sql
client_portal_enabled BOOLEAN NOT NULL DEFAULT 0
client_id INTEGER REFERENCES clients(id) ON DELETE SET NULL
portal_only BOOLEAN NOT NULL DEFAULT 0
```

### Client Portal Credentials (native login)

On the `clients` table:

```sql
portal_enabled BOOLEAN
portal_username VARCHAR
portal_password_hash VARCHAR
portal_session_key VARCHAR  -- compared with the session; a new value ends all sessions
portal_issues_enabled BOOLEAN
```

The `client_portal_people` table has one row for each person who signed in through OIDC and is not a user. `issuer` and `subject` tell who it is and are unique together; `client_id` is empty while the person waits for access. `email` and `name` are what the provider sent last, for display only.

On the `client_portal_customizations` table, `NULL` is "nobody chose, use the default":

```sql
show_<section> BOOLEAN    -- one column for each section
time_detail VARCHAR(20)   -- summary or detailed
```

### Migrations

Relevant migrations (run `alembic upgrade head`):

| Migration | Purpose |
|-----------|---------|
| `047_add_client_portal_fields.py` | User portal fields (`client_portal_enabled`, `client_id`) |
| `048_add_client_portal_credentials.py` | Native client portal credentials |
| `072_add_client_portal_customization_and_team_chat.py` | `client_portal_customizations` admin table |
| `096_add_missing_portal_issues_enabled.py` | `portal_issues_enabled` on clients |
| `140_add_client_portal_dashboard_preferences.py` | Dashboard widget preferences |
| `163_deleted_usernames_and_portal_only.py` | `portal_only` on users, deleted username blocklist |

The portal switch, the sections, the people of the clients and the prepayment section have migrations of their own. What they change besides the columns:

- **Update:** the closed portals of active clients that have an active user with portal access are enabled; the client's own login stays off there until you set a portal password. Everybody signs in to the portal once more. API tokens bound to a client without a working portal login are switched off. The migration log lists the ids of these clients and tokens. A section switched off in the portal customization stays off, the others follow the default.
- **Going back to the previous version:** the choice of sections and hours is lost, so a client with an open portal sees every section and all tracked time; close the portal of a client who should not. Deactivate the users with portal access who should stay out. The log lists the ids of the clients that were limited in the client record, not of those limited only by the settings of the server, and of the clients with a closed portal and active portal users.
- **Going back also deletes the people who signed in through OIDC:** after another update they wait for access again.
- **Restoring a backup** brings back everybody who had access when it was made: check **People who can sign in** on the client pages afterwards.
- **Updating again:** projects, invoices, time entries and quotes that were switched off stay off. Every other section and the hours follow the default again: choose them again for the clients where you had chosen.

## User Model Methods

### `is_client_portal_user` (property)

Returns `True` if the user has client portal access enabled and a client assigned.

```python
if user.is_client_portal_user:
    # User has portal access
```

### `get_client_portal_data()`

Returns a dictionary containing all portal data for the user's assigned client:

```python
data = user.get_client_portal_data()
# Returns:
# {
#     'client': Client object,
#     'projects': [list of active projects],
#     'invoices': [list of invoices],
#     'time_entries': [list of time entries]
# }
```

Returns `None` if portal access is not enabled or no client is assigned.

The portal pages do not use this method: it returns at most 50 invoices and 100 time entries and does not know which sections are open. Use `app/services/client_visibility.py` and `ClientTimeService` for anything shown to a client.

## Admin Interface

### User List

The user list now displays a "Portal" badge for users with client portal access enabled, showing which client they're assigned to.

### User Edit Form

The user edit form includes a new **Client Portal Access** section with:
- Checkbox to enable/disable portal access
- Dropdown to select the assigned client
- **Portal only** checkbox to block main app access (redirects to `/client-portal` after login)
- Validation to ensure a client is selected when enabling portal access
- Guidance to use **Clients → Edit → Portal** for external clients

## Security Considerations

1. **Access Control**: All portal routes verify authentication via either:
   - Native client session (`client_portal_id`), or
   - User session (`_user_id`) with `client_portal_enabled`, valid `client_id` and active user

   In both cases the client must be active with its portal enabled, and the session must not have been ended.

2. **Data Isolation**: Portal users can only see:
   - Projects belonging to their assigned client
   - Invoices for their assigned client
   - Time entries for projects belonging to their assigned client

3. **Write Actions**: The portal supports client-facing write actions (comments, approvals, issues, quote responses, payments, dashboard preferences) scoped to the authenticated client.

4. **Invoice Access**: Users can only view issued invoices that belong to their assigned client

5. **Document Downloads**: Attachment downloads require an explicit `type=client|project` query parameter to avoid ID collisions between attachment tables

## Testing

Comprehensive tests are available in `tests/test_client_portal.py`:

- Model tests for user portal properties
- Route tests for access control
- Admin interface tests for enabling/disabling portal access
- Native login, unified login via `/login`, notification redirects, issues access, attachment type checks, inactive client blocking
- Smoke tests for basic functionality

Run tests with:

```bash
pytest tests/test_client_portal.py tests/isolation -v
```

`tests/isolation` creates two clients with the same kinds of records. It opens the portal pages with both logins, reads projects, invoices, time entries and messages from the portal API with a token of one client, and lists and downloads files, and checks that no record of the other client comes back. A new route of the portal or of its API has to be added to `tests/isolation/portal_routes.py`.

## Troubleshooting

### User Cannot Access Portal

1. Verify `client_portal_enabled` is `True` in the database
2. Verify `client_id` is set to a valid client ID
3. Verify the user is active (`is_active = True`)
4. Check that the client exists and is active (`status = 'active'`)
5. Check that **Enable Client Portal** is on in the client record

### Portal Shows No Data

1. Verify the client has active projects
2. Check that the client has issued invoices (drafts and cancelled invoices are not shown)
3. Verify time entries exist for the client's projects

### Admin Cannot Enable Portal

1. Ensure a client is selected when enabling portal access
2. Verify the client exists and is active
3. Check for database errors in server logs

## Database Schema (additional)

### Client Portal Dashboard Preferences

Table `client_portal_dashboard_preferences` stores per-client (and optionally per-user) widget layout:

- `client_id`, `user_id` (nullable; null = client login)
- `widget_ids` (JSON array of widget keys)
- `widget_order` (JSON array for display order)

Migration: `140_add_client_portal_dashboard_preferences.py`.

## Future Enhancements

Potential future improvements:
- Per-contact preferences when contact-based login is added
- Report export (PDF)
- Activity feed: quote/invoice events; optional `visible_to_client` on Activity
- Real-time activity feed live updates
- New widget types (e.g. upcoming deadlines, documents)
- Apply Client Portal Customization branding in portal templates (admin customization exists today)
