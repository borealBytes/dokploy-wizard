// dokploy-wizard screenshot studio — the playbook.
//
// One declarative entry per gallery image: area (output folder), url path,
// scripted steps, captions exactly as the README should read them, and the
// redaction scan's expectations. Captions spell the root domain as
// «your-domain» so no committed text carries an operator's identity.
//
// Steps: goto, wait (ms), waitForSelector, click, fill (+value), press,
// shotAfter (extra settle ms). Extra blur rectangles: `blur: [selector]`.
// `terminal` shots render a CLI transcript deterministically (no browser
// history, no tmux races) through the same redaction pipeline.

const SERVICE_SUBDOMAINS = {
  dokploy: 'dokploy',
  // The front door (CASDOOR_FRONT_DOOR=1): the auth hostname joins the
  // gallery areas — door shots prove the single-login story.
  casdoor: 'auth',
  coder: 'coder',
  gitea: 'gitea',
  filex: 'filex',
  // The ONLYOFFICE editing sidecar serves at the root of its own hostname
  // (FileX refuses a frame on its own origin — measured). No gallery shot
  // points at it standalone (the welcome page is off); the editor appears
  // inside the filex-office shots as the frame's origin.
  onlyoffice: 'office',
  // The roster addendum (ADR 0020, 2026-12-12): the optional app packs join
  // the door, so their hostnames join the gallery areas.
  matrix: 'matrix',
  headscale: 'headscale',
  moodle: 'moodle',
  docuseal: 'docuseal',
  litellm: 'litellm',
};

const SHOTS = [
  // ---- Dokploy control plane ---------------------------------------------
  {
    shot: 'dokploy-login', area: 'dokploy', service: 'dokploy', viewportOnly: true, noAuth: true,
    caption: 'Dokploy — the control plane the wizard itself installs through, and the one login that stays local: the door needs an anchor that is not the door.',
    steps: [{ goto: '/' }],
  },
  {
    shot: 'dokploy-projects', area: 'dokploy', service: 'dokploy',
    caption: 'Every wizard service is a Dokploy project — inspect and restart it by hand whenever you like.',
    steps: [{ waitForSelector: 'text=/Projects/i', timeout: 60000 }, { wait: 2500 }],
  },
  {
    shot: 'dokploy-docker', area: 'dokploy', service: 'dokploy',
    caption: 'The Docker page: every wizard service is a plain compose project on the box’s own engine — inspect and restart it by hand whenever you like.',
    // Route box-probed on the live box (v0.31.11): the admin Docker page is
    // /dashboard/docker — the sidebar item beside Traefik; bare /docker 404s.
    steps: [{ goto: '/dashboard/docker' }, { waitForSelector: 'text=/Containers|Images|Volumes|Networks/i', timeout: 30000 }, { wait: 3500 }],
  },
  {
    shot: 'dokploy-swarm', area: 'dokploy', terminal: true,
    caption: 'What “all the Docker” looks like on the box: Dokploy itself is two swarm services; every wizard service is a plain compose project on the machine’s own engine.',
    steps: [],
    // Box-captured on the reference box (docker compose ls + docker service
    // ls). The compose-project suffixes churn per install — the finals pass
    // re-captures them from the proof box so the bytes are exactly this
    // box's (redaction blurs the stack prefix by pattern anyway).
    terminal: {
      title: 'root@«your-domain» — docker compose ls && docker service ls',
      lines: [
        '$ docker compose ls',
        'NAME                                            STATUS              CONFIG FILES',
        'openmerge-me-cloudflared-«suffix»              running(1)          /etc/dokploy/compose/openmerge-me-cloudflared-«suffix»/code/docker-compose.yml',
        'openmerge-me-coder-«suffix»                   running(1)          /etc/dokploy/compose/openmerge-me-coder-«suffix»/code/docker-compose.yml',
        'openmerge-me-docuseal-«suffix»                running(1)          /etc/dokploy/compose/openmerge-me-docuseal-«suffix»/code/docker-compose.yml',
        'openmerge-me-filex-«suffix»                   running(2)          /etc/dokploy/compose/openmerge-me-filex-«suffix»/code/docker-compose.yml',
        'openmerge-me-gitea-«suffix»                   running(1)          /etc/dokploy/compose/openmerge-me-gitea-«suffix»/code/docker-compose.yml',
        'openmerge-me-seaweedfs-«suffix»               running(1)          /etc/dokploy/compose/openmerge-me-seaweedfs-«suffix»/code/docker-compose.yml',
        'openmerge-me-shared-«suffix»                  running(5)          /etc/dokploy/compose/openmerge-me-shared-«suffix»/code/docker-compose.yml',
        '$ docker service ls',
        'ID             NAME               MODE         REPLICAS   IMAGE                      PORTS',
        'w26e1fyhs4vo   dokploy            replicated   1/1        dokploy/dokploy:v0.31.11   ',
        'u1kbbbnjwwkq   dokploy-postgres   replicated   1/1        postgres:16                ',
      ],
    },
  },

  // ---- The front door -------------------------------------------------------
  {
    shot: 'door-login', area: 'door', service: 'casdoor', viewportOnly: true, noAuth: true,
    caption: 'The one password prompt of the stack — Dokploy keeps its local form as the anchor; everywhere else bounces here.',
    // The org-scoped page (/login/{org}), not bare /login: at the built-in
    // portal the form defaults to the built-in org and answers
    // user-not-found for member accounts (box-measured 2026-12-11 — the
    // error even points at /login/<organization>). Service bounces already
    // carry the org, so this is the door's front door for humans.
    steps: [
      { goto: '/login/{org}' },
      { waitForSelector: 'text=/Username|Email/', wait: 1500 },
    ],
  },
  {
    shot: 'door-portal', area: 'door', service: 'casdoor',
    caption: 'The portal after sign-in: deep-link tiles per surface (each app row\'s homepageUrl) — the second surface never asks again.',
    steps: [{ goto: '/' }, { waitForSelector: 'text=/Applications|Users/i', wait: 1500 }],
  },
  {
    shot: 'door-groups', area: 'door', service: 'casdoor',
    caption: 'Three purpose groups — the member list IS the access list. Add yourself to enable, remove yourself to disable, and the page reads as one org chart.',
    // Route pin-verified at casdoor v4.35.0 (App.tsx): the group page is
    // /groups/:organizationName/:groupName — bare /groups/{org} would render
    // the SPA's 404. The 'team' group edit page frames the FileX folder
    // group with its members table ({org} = STACK_NAME, ADR 0020 org rule).
    steps: [
      { goto: '/groups/{org}/team' },
      { waitForSelector: 'text=FileX Shared Folder', wait: 1500 },
    ],
  },
  {
    shot: 'door-user-groups', area: 'door', service: 'casdoor',
    caption: 'One human, all memberships visible: the user row\'s Groups column is the sole storage the id_token reads and every gate obeys.',
    steps: [
      { goto: '/users/{org}/{owner}' },
      { waitForSelector: 'text=/Groups/i', wait: 1200 },
    ],
  },

  // ---- Coder workspaces ----------------------------------------------------
  {
    shot: 'coder-login', area: 'coder', service: 'coder', viewportOnly: true, noAuth: true,
    caption: 'Coder login under the front door — the one option is Casdoor, the same identity as every other surface (roster rows login-type-converted, CODER_DISABLE_PASSWORD_AUTH welded — the local form cannot come back, ADR 0020 correction 21).',
    steps: [{ goto: '/login' }, { wait: 1200 }],
  },
  {
    shot: 'coder-dashboard', area: 'coder', service: 'coder',
    caption: 'The wizard seeds one template and one default workspace; the dev box boots in seconds.',
    steps: [{ goto: '/workspaces' }, { wait: 2000 }],
  },
  {
    shot: 'coder-tiles', area: 'coder', service: 'coder',
    caption: 'App tiles ride the workspace: OpenCode, Hermes, Gitea, FileX, DocuSeal — per-person, pre-authenticated.',
    steps: [
      { goto: '/workspaces' }, { wait: 2000 },
      { click: 'a[href*="/@"]' }, { wait: 2500 },
    ],
  },
  {
    shot: 'coder-template-terraform', area: 'coder', service: 'coder',
    caption: 'The template is plain Terraform — the wizard bakes the box topology into it at plan time.',
    steps: [
      { goto: '/templates/ubuntu-vscode-hermes-desktop' }, { wait: 1500 },
      { click: 'text=Source Code' }, { wait: 2000 },
    ],
  },
  {
    shot: 'coder-users', area: 'coder', service: 'coder',
    caption: 'Users page: the primary deployer account plus a joined second person — each gets their own identity lane.',
    steps: [{ goto: '/users' }, { wait: 1500 }],
  },
  {
    shot: 'coder-schedule', area: 'coder', service: 'coder',
    caption: 'Workspace settings are the day-2 knobs — update policy first; schedule and TTL controls sit alongside.',
    // Box-measured kebab menu: Stop…/Restart…/Settings/… and the settings
    // page anchors on General / Automatic Updates / Update Policy headings.
    steps: [
      { goto: '/workspaces' }, { wait: 2500 },
      { hover: 'table tbody tr' },
      { click: 'button:has-text("Workspace actions")' }, { wait: 700 },
      { click: '[role="menuitem"]:has-text("Settings")' },
      { waitForSelector: 'text=/Automatic Updates/i', timeout: 30000 }, { wait: 1500 },
    ],
  },
  {
    // The landing shot the main README owes: the workspace's own OpenCode
    // Web UI, reached exactly the way a person reaches it — workspace page,
    // app tile. Subdomain-app hrefs are read live (follow step) because the
    // wildcard shape is the server's business, not the playbook's.
    shot: 'coder-workspace-opencode', area: 'coder', service: 'coder',
    caption: 'Inside a running workspace: OpenCode\'s own Web UI — one tile in, and every model behind it is the person\'s own LiteLLM key.',
    steps: [
      { goto: '/workspaces' }, { wait: 2500 },
      { click: 'table tbody tr td a' }, { wait: 2000 },
      { waitForSelector: 'a:has-text("OpenCode")', timeout: 45000 },
      { follow: 'a:has-text("OpenCode")' },
      { waitForSelector: 'body' }, { wait: 6000 },
    ],
  },
  {
    // New-feature shot (2026-12-12, ADR 0019 seed addendum): the same tile,
    // one step further — a brand-new browser walks in with the composer's
    // Plan/Build agent switcher ALREADY on (the front seeds the browser-local
    // preference at first load; CSP forces the seed to ride as a same-origin
    // /dw-seed.js file). This is the visible payoff of the seed lane.
    shot: 'coder-workspace-opencode-plan-build', area: 'coder', service: 'coder',
    caption: 'A first-ever visit to the OpenCode tile arrives switcher-ready: the composer grows its agent switcher the moment the project is added — the browser-local preference is seeded at birth (CSP forces the seed to ride as a same-origin /dw-seed.js), so the flip is already remembered.',
    steps: [
      { goto: '/workspaces' }, { wait: 2500 },
      { click: 'table tbody tr td a' }, { wait: 2000 },
      // Slug-subdomain shape is Coder's own wildcard routing contract:
      // app--{workspace}--{owner} (box-probed v2.40.1; owner-first 404s).
      { goto: 'https://opencode--{ws}--{owner}.{root}/' },
      { waitForSelector: 'button:has-text("Add project")', timeout: 30000 }, { wait: 3000 },
      // Fresh-box state (measured 2026-12-12): the welcome screen has no
      // project yet, and the composer (where the switcher lives) exists
      // only after one is added and a session opens. The walk is the
      // human walk: Add project → /home/coder → Select folder → New session.
      { click: 'button:has-text("Add project")' }, { wait: 2000 },
      { click: 'button:has-text("Select folder")' }, { wait: 5000 },
      { click: 'button:has-text("New session")' }, { wait: 7000 },
      // The switcher button renders the CURRENT agent's name (box-measured
      // lowercase in the DOM; the UI capitalizes it via text-transform).
      // Clicking it opens the menu that holds every agent — the seeded
      // "show agent" preference is what makes it render at all.
      { click: 'button:has-text("build")' }, { wait: 1500 },
    ],
  },
  {
    shot: 'coder-workspace-hermes', area: 'coder', service: 'coder',
    caption: 'Hermes Desktop in the same workspace — the browser front of the agent desktop, aimed at the box\'s LiteLLM gateway, same person, same session.',
    steps: [
      { goto: '/workspaces' }, { wait: 2500 },
      { click: 'table tbody tr td a' }, { wait: 2000 },
      // Box-probed (v2.40.1): on the detail page this third tile renders
      // icon-only (no text node for has-text, and the label attribute is
      // out of selector reach) — the subdomain-app href is the deterministic
      // lane: slug--ws--owner is Coder's own wildcard routing contract.
      { goto: 'https://hermes-desktop--{ws}--{owner}.{root}/' },
      { waitForSelector: 'body' }, { wait: 8000 },
    ],
  },
  {
    shot: 'coder-workspace-tea', area: 'coder', terminal: true,
    caption: 'A fresh workspace is born git-authenticated — tea on PATH, configured for its person, and the first repo is one command away.',
    steps: [],
    terminal: {
      title: 'coder (clayton@default) — tea, pre-authorized',
      lines: [
        '$ tea repos create --name kickoff-checklist --private',
        'success: repository created: clayton/kickoff-checklist',
        '$ git clone https://gitea.«root-domain»/clayton/kickoff-checklist.git',
        "Cloning into 'kickoff-checklist'... done.",
        '$ tea repos list',
        'clayton/kickoff-checklist  private',
      ],
    },
  },

  // ---- Gitea identities ------------------------------------------------------
  {
    shot: 'gitea-logged-out', area: 'gitea', service: 'gitea', viewportOnly: true, noAuth: true,
    caption: 'A logged-out visitor meets a 404 on the wizard-seeded repo: private by default, so the anonymous web sees no listing and no page.',
    // Box-measured: on this Gitea build a logged-out /explore renders a
    // closed listing (303 to the repos tab, no listing, navbar Sign In —
    // no sign-in form), and a private repo or profile answers a plain 404
    // to the anonymous request. The 404 on the boot lane's seed is the
    // privacy proof that needs no interpretation, so that is what this
    // shot photographs.
    steps: [
      { goto: '/{owner}/wizard-demo' },
      { waitForSelector: 'text=/not found/i', wait: 1200 },
    ],
  },
  {
    shot: 'gitea-home', area: 'gitea', service: 'gitea',
    caption: 'Team Git, self-hosted — the pack provisions itself and the wizard keeps its admin hat in a state file.',
    steps: [{ goto: '/' }, { wait: 1200 }],
  },
  {
    shot: 'gitea-profile', area: 'gitea', service: 'gitea',
    caption: 'A workspace owner wakes up a Gitea account already theirs: login name, real email primary and verified.',
    // Box-measured: Gitea 28.x serves the profile form at /user/settings
    // itself (/user/settings/profile 404s — caught in vision review).
    steps: [
      { goto: '/user/settings' }, { wait: 1500 },
    ],
  },
  {
    shot: 'gitea-identities', area: 'gitea', service: 'gitea',
    caption: 'Emails are managed identities, not placeholders — the boot lane migrates anything the pre-fix wizard left behind.',
    steps: [
      { goto: '/user/settings/account' }, { wait: 1500 },
    ],
  },
  {
    shot: 'gitea-keys', area: 'gitea', service: 'gitea',
    caption: 'One deploy key pair per (user, workspace), titled by the pair — push over SSH, nothing shared.',
    steps: [{ goto: '/user/settings/keys' }, { wait: 1200 }],
  },
  {
    shot: 'gitea-provisioner', area: 'gitea', service: 'gitea',
    caption: 'Every account on the box, listed: the people and nobody else — the wizard provisions under the deployer\'s own login, so there is no service account to audit.',
    steps: [{ goto: '/explore/users' }, { wait: 1200 }],
  },
  {
    shot: 'gitea-repo-commits', area: 'gitea', service: 'gitea',
    caption: 'Commits authored in the workspace land with the person, over their workspace key.',
    steps: [{ goto: '/{owner}/wizard-demo/commits/branch/main' }, { wait: 1500 }],
  },
  {
    shot: 'gitea-access-team', area: 'gitea', service: 'gitea',
    caption: 'Group sync made visible: the Gitea Access group maps to one write-team in the shared org — Gitea re-asserts the map every login, adding AND taking away.',
    // The map's target is wizard-owned (Gitea auto-creates neither org nor
    // team at the pin — ADR 0020 correction 15); {org}-shared is the lane's
    // one org, Members its one write team.
    steps: [{ goto: '/org/{org}-shared/teams' }, { waitForSelector: 'text=Members', wait: 1200 }],
  },

  // ---- LiteLLM gateway -------------------------------------------------------
  {
    shot: 'litellm-login', area: 'litellm', service: 'litellm', viewportOnly: true, noAuth: true,
    caption: 'LiteLLM admin UI login.',
    steps: [{ goto: '/ui/login/' }],
  },
  {
    shot: 'litellm-models', area: 'litellm', service: 'litellm',
    caption: 'Model autosync registers provider models as sync/* — including a tailnet vLLM box named for the host that serves it.',
    // Box-measured: 75 synced models paginate alphabetically and the tailnet
    // row sits deep; the search filter brings the host-named sync/* model
    // into frame, and its label then lands inside the redaction rects.
    steps: [
      { goto: '/ui/?page=models' }, { waitForSelector: 'table tbody tr', wait: 2000 },
      { click: 'button:has-text("×")', optional: true },
      { fill: 'input[placeholder*="Search model" i]', value: 'tux' },
      { wait: 3000 },
    ],
  },
  {
    shot: 'litellm-keys', area: 'litellm', service: 'litellm',
    caption: 'Every app gets its own virtual key — coder-hermes, dokploy-ai — plus one minted per (user, workspace), spend tracked per key.',
    // The feedback popup anchors bottom-right over the table; dismissed if
    // present (optional), and the workspace alias blurs its dotless domain.
    steps: [
      { goto: '/ui/?page=api-keys' }, { waitForSelector: 'table tbody tr', wait: 2500 },
      { click: 'text="Don\'t ask me again"', optional: true },
      { click: 'button:has-text("×")', optional: true }, { wait: 500 },
    ],
  },
  {
    shot: 'litellm-key-detail', area: 'litellm', service: 'litellm',
    caption: 'A key carries its model allow-list; the team plan grants it, the box enforces it.',
    // Box-measured: alias cells render inside a CSS-truncated button, so the
    // row itself is the reliable click target for the detail drawer.
    steps: [
      { goto: '/ui/?page=api-keys' }, { waitForSelector: 'table tbody tr', wait: 2500 },
      { click: 'table tbody tr:has-text("coder-hermes") button' }, { wait: 2500 },
      { click: 'text="Don\'t ask me again"', optional: true },
      { click: 'button:has-text("×")', optional: true },
    ],
  },
  {
    shot: 'litellm-usage', area: 'litellm', service: 'litellm',
    caption: 'Spend and tokens per key — who called which model, on whose box.',
    steps: [
      { goto: '/ui/?page=new_usage' }, { waitForSelector: 'canvas, table', wait: 4000 },
      { click: 'text="Don\'t ask me again"', optional: true },
      { click: 'button:has-text("×")', optional: true },
    ],
  },
  {
    shot: 'litellm-logs', area: 'litellm', service: 'litellm',
    caption: 'Request logs: every completion, keyed to the app and person that issued it.',
    steps: [
      { goto: '/ui/?page=logs' }, { waitForSelector: 'table', wait: 3000 },
      { click: 'text="Don\'t ask me again"', optional: true },
      { click: 'button:has-text("×")', optional: true },
    ],
  },
  {
    shot: 'litellm-users', area: 'litellm', service: 'litellm',
    caption: 'New-user policy is a stack knob: models off by default, grants explicit, the admin exempt.',
    steps: [
      { goto: '/ui/?page=users' }, { waitForSelector: 'table tbody tr', wait: 3000 },
      { click: 'text="Don\'t ask me again"', optional: true },
      { click: 'button:has-text("×")', optional: true },
    ],
  },
  {
    shot: 'litellm-internal-user', area: 'litellm', service: 'litellm',
    caption: 'One identity per person across the box: every joined human is an internal_user here and everywhere; the deployer is the only proxy_admin.',
    // The users table's Role column is the whole story — every non-admin
    // row must read internal_user, the one-ID contract's LiteLLM side.
    steps: [
      { goto: '/ui/?page=users' }, { waitForSelector: 'table tbody tr', wait: 30000 },
      { click: 'text="Don\'t ask me again"', optional: true },
      { click: 'button:has-text("×")', optional: true },
    ],
  },
  {
    shot: 'litellm-group-team', area: 'litellm', service: 'litellm',
    caption: 'The claim-named team: a row whose id IS the group claim string ("<org>/litellm"), pre-created by the wizard — the groups claim joins to it on every authenticated pass, and the group\'s member list stays the single access truth.',
    steps: [
      { goto: '/ui/?page=teams' },
      // Box-measured (v1.83.14): the Teams tab renders its roster as a
      // styled div tree — no <table> element exists on this page (the
      // old selector timed out even when the five rows were plainly
      // there). The claim-named row text is the honest wait.
      { waitForSelector: 'text=/openmerge-me\\/litellm|\\/litellm/', timeout: 25000, wait: 2500 },
      { click: 'text="Don\'t ask me again"', optional: true },
      { click: 'button:has-text("×")', optional: true },
    ],
  },

  // ---- FileX shared drive -----------------------------------------------------
  {
    shot: 'filex-login', area: 'filex', service: 'filex', viewportOnly: true, noAuth: true,
    caption: 'Under the front door FileX has no local login at all: /admin/login bounces straight to the one form — the bounce itself is the story.',
    // Rung G renders FILEX_OIDC_AUTO_REDIRECT=true under the door, so the
    // old email-input selector can never appear (measured pass: the wait
    // timed out mid-bounce). Let the redirect land on the door and photograph
    // the door's form instead.
    steps: [
      { goto: '/admin/login' },
      { waitForSelector: 'text=/Username|Email/', wait: 3000 },
    ],
  },
  {
    shot: 'filex-files', area: 'filex', service: 'filex',
    caption: '~/shared is FileX: versioned objects on SeaweedFS S3, mounted over rclone FUSE.',
    steps: [
      { goto: '/admin/home' }, { wait: 2000 },
      { click: 'text="Shared" >> nth=0' }, { wait: 2000 },
    ],
  },
  {
    shot: 'filex-versions', area: 'filex', service: 'filex',
    caption: 'Two people edit the same file through their own mounts; every version lands in the file\'s own Activity pane, each with its own Restore.',
    // Box-measured (twice): the /admin/files history-search input hydrates
    // late (search backend), while /admin/home renders instantly. Door-era
    // re-shape: the rebuilt UI has no 'My files' item — the Shared storage is
    // the sidebar row at hash route /admin/home#Shared (verified live).
    // Probe pass (reshoot): a single click SELECTS the row (toolbar gains
    // Download/Share/Cut/Copy/Delete); the Details drawer opens through the
    // toolbar button aria-label="Details", and the drawer's role=tab
    // "Activity" reveals Versions rows as "Version N · timestamp · size ·
    // Restore" — no author text on the row, which is why the caption speaks
    // of mounts, not authors. The two rows are real bytes: v1 is the
    // deployer's own write through the workspace mount; v2 is the state
    // merged by demo's second-mount append, minted through the product's
    // own snapshot verb (upload-office-seed.mjs --snapshot-row) because a
    // raw S3 flush rows up only by race — gen-3 box measured: bucket
    // merged, DB row never came.
    steps: [
      { goto: '/admin/home' }, { wait: 2500 },
      { click: 'text="Shared" >> nth=0' },
      { waitForSelector: 'text=/shared-act/', timeout: 25000 }, { wait: 1000 },
      { click: 'text=/shared-act/' }, { wait: 1500 },
      { click: '[aria-label="Details"], [title="Details"]' }, { wait: 1500 },
      { click: 'text="Activity"' }, { wait: 2000 },
    ],
  },
  {
    shot: 'filex-connect', area: 'filex', service: 'filex',
    caption: 'The same bucket speaks S3 and WebDAV — official desktop and mobile clients connect with the user\'s own key.',
    steps: [
      { goto: '/admin/home' }, { wait: 2000 },
      { click: 'text="Connections"' }, { wait: 2500 },
    ],
  },
  {
    shot: 'filex-s3keys', area: 'filex', service: 'filex',
    caption: 'S3 keys are per (user, workspace) — the label names both, and the mount dies with the workspace, not the person.',
    steps: [
      { goto: '/admin/home' }, { wait: 2000 },
      { click: 'text="API keys"' }, { wait: 2500 },
    ],
  },
  {
    shot: 'filex-people', area: 'filex', service: 'filex',
    caption: 'People page after a clean install: only humans — the deployer\'s own email and the joined second person. The provisioner account is gone; its lane rides an admin-scope token on the admin itself.',
    steps: [{ goto: '/admin/users' }, { wait: 2000 }],
  },
  {
    shot: 'filex-office-edit', area: 'filex', service: 'filex',
    caption: 'Open a document: FileX previews it inline, and Edit mounts the ONLYOFFICE canvas in a frame on its own hostname — one sidecar per box, JWT on every hop.',
    // The frame's origin is the whole proof of the sidecar design: FileX
    // refuses an editor on its own origin (measured crash-loop), so the
    // iframe src points at office.<root-domain>/filex-frame/editor; the
    // redaction scan catches the root domain inside the attribute. A .docx
    // must exist in the Shared storage before the shoot (screenshots/studio/
    // upload-office-seed.mjs, through the web UI as the deployer — the real
    // fixture is kickoff-checklist.docx; the 405-byte synthetic it replaced
    // rendered as gray bars and made this shot look like a skeleton screen).
    // Box-measured (studio probe, twice): a single click only selects; a
    // DOUBLE-click opens the preview modal and mounts the office launcher
    // iframe within milliseconds; the modal's own "Edit" control (aria-label
    // measured in the probe's control dump) then boots the documenteditor
    // inside that frame over /9.4.0-<buildhash>/web-apps. The nested canvas
    // boots for several seconds headless — 16s of settle proved enough on
    // the box; headless typing never lands (the embed self-closes without
    // focus), so this shot proves the frame and the document, not
    // keystrokes.
    steps: [
      { goto: '/admin/home' }, { wait: 2500 },
      { click: 'text="Shared" >> nth=0' }, { wait: 2000 },
      { waitForSelector: 'span.fe-list__name:has-text(".docx")', timeout: 25000 },
      { dblclick: 'span.fe-list__name:has-text(".docx")' },
      { waitForSelector: 'iframe[src*="filex-frame"], iframe[src*="web-apps"], iframe[src*="office"]', timeout: 30000 },
      { click: '[aria-label="Edit"], [title="Edit"]' }, { wait: 16000 },
    ],
  },
  {
    shot: 'filex-office-versions', area: 'filex', service: 'filex',
    caption: 'Every write becomes a FileX version with its own Restore — mounts, snapshots, and editor saves all land in the same pane, as the same person.',
    // Box-measured (reshoot probe): the Activity tab renders a Versions
    // section with per-version Restore, "Snapshot current state", and
    // Comments. The docx row shown here was minted by the file's own
    // snapshot control (headless ONLYOFFICE never landed a save — see the
    // filex-office-edit note); shared-act.txt proves the same section for
    // the two-person mount lane. The pane's shape is the claim; the office
    // JWT lane (gated at install) is what routes editor saves into it.
    steps: [
      { goto: '/admin/home' }, { wait: 2500 },
      { click: 'text="Shared" >> nth=0' },
      { waitForSelector: 'span.fe-list__name:has-text(".docx")', timeout: 25000 }, { wait: 1000 },
      { click: 'span.fe-list__name:has-text(".docx")' }, { wait: 1500 },
      { click: '[aria-label="Details"], [title="Details"]' }, { wait: 1500 },
      { click: 'text="Activity"' }, { wait: 2000 },
    ],
  },

  // ---- DocuSeal ---------------------------------------------------------------
  {
    shot: 'docuseal-login', area: 'docuseal', service: 'docuseal', viewportOnly: true, noAuth: true,
    caption: 'DocuSeal — forms and signatures on your own metal.',
    // Box-measured: this build serves login at /sign_in; /account/sign_in
    // renders the app's own 404 page.
    steps: [{ goto: '/sign_in' }],
  },
  {
    shot: 'docuseal-forms', area: 'docuseal', service: 'docuseal',
    caption: 'Form builder, submissions, and audit trail; the wizard bootstraps the deployer account.',
    // Box-measured: '/' doubles as marketing page AND dashboard — the
    // "Document Templates" heading only renders for a live session, so
    // waiting on it is the fail-closed proof of authentication.
    steps: [{ goto: '/' }, { waitForSelector: 'text=/Document Templates/i', wait: 2000 }],
  },

  // ---- Matrix · Headscale · Moodle (the roster addendum) ---------------------
  {
    shot: 'matrix-login', area: 'matrix', service: 'matrix', viewportOnly: true, noAuth: true,
    caption: 'Matrix (Synapse) — the homeserver has no login page of its own: its only human route, the spec SSO redirect advertising the single oidc-casdoor flow (box-measured: /login is a 404, / 302s to the static welcome), lands straight on the shared Casdoor screen — one way in, and the MXID localpart is the door login.',
    steps: [
      { goto: '/_matrix/client/v3/login/sso/redirect?redirectUrl=https%3A%2F%2Fmatrix.{root}%2F&provider=oidc-casdoor' },
      { waitForSelector: 'text=/Username|Email/i', timeout: 30000 }, { wait: 1500 },
    ],
  },
  {
    shot: 'headscale-oidc', area: 'headscale', terminal: true,
    caption: 'Headscale has no web UI and no standalone OIDC start route — the door proof is its per-registration flow: tailscaled prints /register/<authID>, that 302s into the shared login with PKCE, the callback lands on the confirmation interstitial, and the node arrives claim-mapped to the door user (walked end-to-end on the box; the edge must be DNS-only — Cloudflare’s proxy hop drops the TS2021 upgrade POST).',
    steps: [],
    // Box-captured on the reference box (defect-ten/twelve walk, 2026-12-13):
    // real bytes from the tailscale client, the register 302 (measured query
    // order incl. the nonce), and the confirmed landing + nodes row.
    terminal: {
      title: 'root@«your-domain» — headscale node login walk',
      lines: [
        '$ docker logs hs-node 2>&1 | grep -A2 "To authenticate"  # tailscaled hands out the door',
        'To authenticate, visit:',
        '',
        '\thttps://headscale.«your-domain»/register/hskey-authreq-…',
        '$ curl -si https://headscale.«your-domain»/register/hskey-authreq-… | grep -i^location',
        'location: https://auth.«your-domain»/login/oauth/authorize?access_type=offline&client_id=dw-…&code_challenge=…&code_challenge_method=S256&nonce=…&redirect_uri=https%3A%2F%2Fheadscale.«your-domain»%2Foidc%2Fcallback&response_type=code&scope=openid+profile+email&state=…',
        '$ # door session rides the jar → /oidc/callback → 303 → confirm page (hidden field headscale_register_confirm)',
        '$ curl -sk -b jar -X POST --data-urlencode "headscale_register_confirm=…" …/register/confirm/hskey-authreq-… \\',
        '      | grep -oE "<title>[^<]+"',
        '<title>Headscale - Node Registered    # “Node registered / Registered as «owner»”',
        '$ headscale nodes list',
        '… | wizardproof | … | «owner» | | 100.6x.y.z | … | online | no',
      ],
    },
  },
  {
    shot: 'moodle-login', area: 'moodle', service: 'moodle', viewportOnly: true, noAuth: true,
    caption: 'Moodle — the manual login form is off (the issuer rows live in Moodle’s own database: the rows ARE the API) and one button opens the course site.',
    steps: [{ goto: '/login/index.php' }, { waitForSelector: 'text=/Casdoor/i', timeout: 30000 }, { wait: 1500 }],
  },

  // ---- The ~/shared cross-user act ---------------------------------------------
  {
    shot: 'shared-write', area: 'shared', terminal: true,
    caption: 'Workspace A writes into ~/shared — an ordinary file write over the FUSE mount.',
    steps: [],
    // Render is honest to the box: these are the bytes this shoot authored
    // (70B v1 through clayton's mount; the follow-on v2/v3 ride demo's and
    // clayton's mounts again — see shared-seen-b and filex-versions).
    terminal: {
      title: 'coder (clayton@openmergeme-workspace) — ~/shared',
      lines: [
        '$ printf "kickoff checklist\\n\\nv1 authored by clayton through the'
          + ' workspace mount\\n" > ~/shared/shared-act.txt',
        '$ wc -c ~/shared/shared-act.txt',
        '70 /home/coder/shared/shared-act.txt',
      ],
    },
  },
  {
    shot: 'shared-seen-b', area: 'shared', terminal: true,
    caption: 'Workspace B sees the same bytes seconds later — one bucket, one identity map, no sync daemon.',
    steps: [],
    // Honest to the box: demo's mount reads clayton's v1 (dir-cache window),
    // appends the v2 line (134B), and the filex-versions frame shows the
    // resulting version rows. The v2 size delta is exact: 70 + 64 = 134.
    terminal: {
      title: 'coder (demo@openmergeme-workspace) — ~/shared',
      lines: [
        '$ cat ~/shared/shared-act.txt',
        'kickoff checklist',
        '',
        'v1 authored by clayton through the workspace mount',
        '$ printf "\\nv2: demo reviewed and signed off (second mount, second'
          + ' person)\\n" >> ~/shared/shared-act.txt',
        '$ wc -c ~/shared/shared-act.txt',
        '134 /home/coder/shared/shared-act.txt',
      ],
    },
  },

  // ---- Tailnet & local model source ---------------------------------------------
  {
    shot: 'tailscale-status', area: 'tailnet', terminal: true,
    caption: 'The box joins your tailnet on install — private host access, and private model servers become reachable.',
    steps: [],
    terminal: {
      title: 'root@«root-host»',
      lines: [
        '# tailscale status',
        '100.x.y.z   «box-label»      operator@  linux   -',
        '100.x.y.w   «laptop-label»   operator@  linux   offline',
        '100.x.y.v   «tailnet-host»       operator@  linux   idle, tx:… rx:…',
      ],
    },
  },
  {
    shot: 'local-model-sync', area: 'tailnet', terminal: true,
    caption: 'A tailnet vLLM/Ollama endpoint is a first-class sync source: models register under the serving host\'s name.',
    steps: [],
    terminal: {
      title: '$ curl -s …/v1/model/info | jq',
      lines: [
        '{',
        '  "model_name": "sync/«tailnet-host»-Qwen3.8-Flash-Next-Uncensored",',
        '  "litellm_params": {',
        '    "api_base": "http://«tailnet-host».ts.net:30000/v1",',
        '    "litellm_metadata": {',
        '      "managed_by": "dokploy-wizard-model-sync",',
        '      "supports_system_message": false',
        '    }',
        '  }',
        '}',
      ],
    },
  },

  // ---- Day-2 lifecycle panel ---------------------------------------------------------
  {
    shot: 'cli-dokploy', area: 'day2', terminal: true,
    caption: 'Day 2 has a terminal too: the official dokploy CLI (449 commands from the server’s own OpenAPI spec) reads back the exact roster the wizard owns — and the wizard stays the only writer.',
    steps: [],
    terminal: {
      title: 'npx @dokploy/cli project all --json',
      lines: [
        '$ export DOKPLOY_URL=https://dokploy.«root-domain» DOKPLOY_AUTH_TOKEN=$KEY',
        '$ npx @dokploy/cli project all --json | jq -r .[].environments[].composes[].name',
        '«stack»-shared',
        '«stack»-gitea',
        '«stack»-docuseal',
        '«stack»-coder',
        '«stack»-seaweedfs',
        '«stack»-filex',
        '«stack»-moodle',
        '«stack»-headscale',
        '«stack»-matrix',
      ],
    },
  },
  {
    shot: 'cli-modify-noop', area: 'day2', terminal: true,
    caption: 'modify re-runs the whole convergence loop — an unchanged box answers in seconds, mode: noop.',
    steps: [],
    terminal: {
      title: './bin/dokploy-wizard modify --env-file ./.install.env --non-interactive',
      lines: [
        'wizard mode: noop',
        'duration_s: 21.4',
        'healthy_services: 12',
        'no drift: desired == applied',
      ],
    },
  },
  {
    shot: 'cli-upgrade-check', area: 'day2', terminal: true,
    caption: 'upgrade --check is read-only: it tells you the pinned LiteLLM drifted and what the bump would touch.',
    steps: [],
    terminal: {
      title: './bin/dokploy-wizard upgrade --env-file ./.install.env --check',
      lines: [
        'litellm pin: v1.83.0-stable -> candidate v1.84.0-stable',
        'drift: gateway restart required; consumer keys survive',
        'no changes applied (--check is read-only)',
      ],
    },
  },
  {
    shot: 'cli-uninstall', area: 'day2', terminal: true,
    caption: 'Uninstall is ledger-scoped: it removes what it owns, and a confirm file stands between you and a typo.',
    steps: [],
    terminal: {
      title: './bin/dokploy-wizard uninstall --retain-data --non-interactive --confirm-file fixtures/retain.confirm',
      lines: [
        'ownership ledger: 24 resources, all wizard-created',
        'retained volumes: seaweedfs-data, gitea-data, coder-home',
        'state kept at /root/dokploy-wizard/state for audit',
      ],
    },
  },

  // ---- New-account identity lane (walkthrough strip) -------------------------------
  // The door-era story the gallery owes: one row added at Casdoor, then every
  // surface converges without a human touching it — the prop creates the
  // Casdoor user (demo_prop.py seed), the identity timer does the rest, and
  // demo's first browser pass photographs the end state.
  {
    shot: 'walkthrough-casdoor-user', area: 'walkthrough', service: 'casdoor',
    caption: 'Where a person is added: one row, login + email + password. Everything downstream is the timer\'s job.',
    steps: [{ goto: '/users/{owner}/demo' }, { waitForSelector: 'text=demo', wait: 1500 }],
  },
  {
    shot: 'walkthrough-login', area: 'walkthrough', service: 'coder', viewportOnly: true, noAuth: true,
    caption: 'Coder under the door: the one option is Casdoor — and minutes ago the deployer created this account.',
    steps: [{ goto: '/login' }, { wait: 1200 }],
    loginAs: () => ({ login: 'demo', email: 'demo@wizard.local.test', password: 'demo-demo-demo' }),
  },
  {
    shot: 'walkthrough-workspace', area: 'walkthrough', service: 'coder',
    caption: 'Minutes after the row was created, the login through the door lands on a running workspace — built from the one seeded template, mounted at ~/shared.',
    steps: [{ goto: '/workspaces' }, { wait: 1500 }],
    loginAs: () => ({ login: 'demo', email: 'demo@wizard.local.test', password: 'demo-demo-demo' }),
  },
  {
    shot: 'walkthrough-gitea-dashboard', area: 'walkthrough', service: 'gitea',
    caption: 'demo\'s first federated Gitea login lands straight on the dashboard: the identity timer pre-welded the account — no linking hoop.',
    steps: [{ goto: '/' }, { waitForSelector: 'text=/Issues|Pull Requests/i', wait: 1500 }],
    loginAs: () => ({ login: 'demo', email: 'demo@wizard.local.test', password: 'demo-demo-demo' }),
  },
  {
    shot: 'walkthrough-gitea-profile', area: 'walkthrough', service: 'gitea',
    caption: 'And the account is fully demo\'s: own login, own real email primary and verified — the lane sprung it before the first click.',
    steps: [{ goto: '/user/settings' }, { wait: 1500 }],
    // Door era: the Gitea login rides Casdoor (one credential per person,
    // held by the IdP row the prop created); pre-door the same account rode
    // the STACK ADMIN password (template lines 678-716/849-860).
    loginAs: () => ({ login: 'demo', email: 'demo@wizard.local.test', password: 'demo-demo-demo' }),
  },
];

module.exports = { SHOTS, SERVICE_SUBDOMAINS };
