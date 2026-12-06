# Live Store & Warehouse Ops

A Microsoft Fabric App (Fabric Apps preview, built and deployed with the Rayfin CLI).
It shows every shelf in a store on a 3D floor, ranks empty shelves by the sales
they cost per day, and gives managers and associates one list of fixes. Every
action is saved through the app's data API with who did it and when.

`prototype.html` is the original single-file design. The app matches its look,
wording and behaviour.

**All data is synthetic.** The sample store ("Northside Market #12") is
generated from a fixed random seed: 10 aisles × 2 sides × 10 bays × 5 levels =
1,000 shelves. No real company data is used.

## What's in here

```text
config/
  target.example.json   Copy to target.json: tenant, account domain, workspace, blocked tenants
  access.example.json   Copy to access.json: store name, users and roles
scripts/
  guard.mjs             Every Fabric command goes through this safety check
  seed-preview.mjs      Prints sample-store stats offline (no Fabric needed)
packages/
  shared/src/store.ts   Sample-store generator and business rules (risk, $/day, swaps, walking order)
  data/src/             Entities: Store, Product, Shelf, Task, SwapPlan, AppUser + access rules
  frontend/src/store/   UI (StoreApp.tsx), 3D floor (Store3D.ts), data actions (data.ts)
rayfin/rayfin.yml       Rayfin services (auth, data, static hosting)
docs/TEMPLATE-README.md The original template README (workspace layout, packs)
```

`config/target.json`, `config/access.json` and `rayfin/.env` are git-ignored.

## One-time setup

1. Install Node 20 or newer. This project was built on Node 24.
2. `npm install`
3. `copy config\target.example.json config\target.json`, then fill it in:
   - `tenantId`: your Fabric tenant GUID
   - `accountDomain`: the email domain you sign in with
   - `workspaceName`: the workspace to deploy into
   - `blocked`: tenants, email domains and workspace-name patterns that must never be used
4. `copy config\access.example.json config\access.json`, then list your users (see
   [Users and roles](#users-and-roles)). List at least one manager.
5. Put the same workspace name in `rayfin/.env` as `RAYFIN_WORKSPACE_NAME=<workspace>`.
6. Sign in with `npx rayfin login`, then run `npm run fabric:check`.

### The safety check

`scripts/guard.mjs` runs before every Fabric command. It:

- reads the signed-in account and tenant from `rayfin login status`;
- stops if the tenant, email domain or workspace is on the blocked list, or doesn't
  match `config/target.json`;
- prints the account, tenant and workspace;
- for `dev`, `deploy` and `db-apply`, waits for you to type `yes`;
- runs the project's local Rayfin CLI with an explicit `--tenant` and `--workspace`.

| Command | What it does |
|---|---|
| `npm run fabric:check` | Shows the account, tenant and workspace. Changes nothing. |
| `npm run fabric:dry-run` | `rayfin up --dry-run`: validates and resolves the workspace without deploying. |
| `npm run dev` / `npm run fabric:dev` | `rayfin dev`: local UI on http://localhost:5173 against the Fabric backend. Asks for `yes`. |
| `npm run fabric:db-apply` | `rayfin up db apply`: applies schema and access-rule changes. Asks for `yes`. |
| `npm run fabric:deploy` | `rayfin up`: builds and deploys the backend, schema and static site. Asks for `yes`. |
| `npm run fabric:status` | `rayfin up status`: shows the deployed item, SQL database and endpoint. |

To pass extra Rayfin flags, add them after the command. For example,
`node scripts/guard.mjs dev --yes` auto-accepts Rayfin's own prompts. Your `yes`
is still required.

## Run locally

```powershell
npm run fabric:check     # confirm account / tenant / workspace
npm run dev              # type yes; opens the dev server on http://localhost:5173
```

`rayfin dev` uses the real Fabric backend: an app item plus a Fabric SQL database
in your workspace. The first run creates them and applies the schema. Sign-in
goes through the Rayfin CLI session.

The first time you open the app, the database is empty. Sign in as a manager and
click **Load sample store**.

Offline checks (no Fabric):

```powershell
npm run typecheck
npm run lint
npm test                 # vitest: UI flows with a fake data client
npm run build
npm run seed:preview     # sample-store numbers: 57 empty, $2,107/day lost, 113 fixes
```

## Reseed the sample data

Data is loaded from the browser, through the app's own API, as a manager:

- **Empty database:** click **Load sample store**.
- **Reset after testing:** click **reload sample data** at the bottom of the floor
  panel (managers only). This removes all tasks and swap plans, resets every shelf
  to the generated values, and rewrites the user list from `config/access.json`.

A full load is about 2,100 saves and takes roughly 6 minutes on a dev
connection. Keep the tab open. If Fabric stops answering partway through, the app
says how far it got. Wait a minute and click the button again: it continues from
where it stopped and never creates duplicates.

## Redeploy

```powershell
npm run fabric:check
npm run fabric:deploy    # type yes
npm run fabric:status
```

`rayfin up` builds the data package and the frontend (`build:fabric`), applies
the schema, and uploads the static site. A schema change that could lose data
(dropping or narrowing a column) is refused unless you pass `--force`:
`node scripts/guard.mjs deploy --force`. Only do that if you are fine resetting
the data.

The current deployment:

- Workspace `chandu-sandbox`, item `live-store-ops`
- App: https://close-glen-3810788fc6-centralus.webapp.fabricapps.net (sign-in required)
- Portal: open the workspace in Fabric and select the `live-store-ops` app item.

## Users and roles

`config/access.json` is the one list of who can use the app:

```json
{ "email": "someone@yourdomain.com", "displayName": "Sam", "role": "manager" }
{ "email": "priya@yourdomain.com",   "displayName": "Priya", "role": "associate" }
```

It is used in two places:

1. **Server-side access rules.** Rayfin row policies can only compare the
   caller's token claims with fields on the same row or with fixed values, so
   manager emails are compiled into the policies when the schema is built.
2. **The AppUser table.** This is where the UI reads each person's role and display
   name. It is filled from the same file when you load or reload the sample store.

To add a user or change a role:

1. Edit `config/access.json`.
2. Run `npm run fabric:db-apply` and type yes. This updates the server rules.
3. In the app, as a manager, click **reload sample data**. This rewrites AppUser
   rows. It also resets the sample store.
4. Give the person access to the app in Fabric. See [Uncertainties](#uncertainties).

What each role can do:

| | Manager | Associate |
|---|---|---|
| See the floor, KPIs and shelf detail | yes | yes |
| See tasks | all | only tasks assigned to them |
| Restocked / Order from warehouse / Checked | any task | only their own tasks |
| Assign or reassign tasks | yes | no |
| Ask for a check | yes (unassigned) | yes (assigned to themselves) |
| Plan a swap (Better spots) | yes | no |
| Load / reload sample data | yes | no |

Someone who signs in but isn't in AppUser sees "You're not on the team list".

### How the server enforces this

| Entity | Read | Create | Update | Delete |
|---|---|---|---|---|
| Store, Product, AppUser, SwapPlan | signed in | manager | manager | manager |
| Shelf | signed in | manager | signed in | manager |
| Task | manager, or `email = assignee` | `email = createdBy` | manager, or `email = assignee` | manager |

## Tenant settings and prerequisites

- **Fabric capacity.** The workspace needs a Fabric capacity or a trial capacity.
  `rayfin up --capacity-id` can assign one if it has none.
- **Fabric Apps (preview) and Fabric SQL database** must be enabled for your
  tenant, or for a security group you belong to, in the Fabric admin portal
  (Tenant settings). Look for the Fabric Apps preview setting and the SQL database
  setting. Exact names change during the preview.
- **Rights.** The deploying account needs Contributor or higher on the workspace.
- **Anonymous access.** Not needed and not used. Static hosting is
  `assetAccess: protected` and every data call requires a signed-in user.
- **Fonts.** The UI loads the Archivo and Inter fonts from Google Fonts. If your
  tenant blocks outside requests, the app falls back to system fonts.

## How tasks are created

Every time the data loads (on open, every 30 seconds, and after each action), the
app checks every shelf:

- **Empty or low shelf** → **restock** task. If the backroom is empty, the task
  card offers **Order from warehouse**, which turns it into an **order** task
  (status `ordered`).
- **Stock that's only on paper** (the system says it's there but it stopped
  selling), or a shelf someone flagged with **Ask for a check** → **count** task.

It only creates a task when the shelf doesn't already have an open or ordered
one. The `Task` row records `createdBy` / `createdAt`. Closing a task records
`closedBy` / `closedAt`.

## Uncertainties

These are things I couldn't fully confirm in the docs or in testing. Check them
before relying on the app.

1. **Manager rules are fixed values.** Manager emails are baked into the server
   policies at schema-build time. A dynamic claims provider that reads a roles table
   exists, but the docs say it doesn't run under `rayfin dev`. If you change
   managers without `fabric:db-apply`, the UI (AppUser) and the server rules
   disagree.
2. **Email claim casing.** Policies compare `@claims.email` with lower-case
   literals. If Entra returns an email with capitals, a manager could be treated
   as an associate. Keep emails lower-case in `access.json`. I didn't test a
   mixed-case account.
3. **Any signed-in user can update a Shelf row.** Associates need this to restock
   and to flag checks, and policies can't limit which columns change. A determined
   associate could edit shelf numbers through the API.
4. **Associates can rewrite their own Task rows.** The update rule only checks that
   they are the assignee, so through the API they could change other fields,
   including reassigning the task.
5. **Duplicate tasks.** Two browsers can create a task for the same shelf at
   the same moment. There's no unique constraint across (shelf, open status).
   Duplicates are harmless and cleared by **reload sample data**.
6. **Fabric dev connection limits.** During local seeding, the Vite proxy to
   Fabric timed out (`connect ETIMEDOUT`) after about 1,000 quick requests, plus
   occasional 502s. The loader retries and resumes, but I don't know the real
   rate limit.
7. **Sharing with associates.** I didn't confirm how to grant non-workspace users
   access to a deployed Fabric App, or whether guest (B2B) accounts work. Test with
   one associate account before rolling out.
8. **Task create rule.** Creating a task requires `createdBy` to equal the
   caller's email. This is enforced by the policy as compiled, but I only tested it
   for the manager account.
9. **Preview software.** Fabric Apps and the Rayfin CLI (2.1.0 here) are in
   preview, so commands and settings may change.
