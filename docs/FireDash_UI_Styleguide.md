<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# FireDash UI style guide

Use [Django templates, Bootstrap, HTMX and Alpine](#frontend-architecture).
Keep authorization and lifecycle decisions on the server. Design for desktop
administration, tablet and narrow displays with progressive enhancement.

- [Shell](#application-shell) · [Navigation](#navigation-and-context) · [Accessibility](#accessibility)
- [Cards](#cards-and-administrative-task-ownership) · [Data Hub](#data-hub-style) · [Lists](#management-lists) · [Search](#filtering-and-search)
- [Forms](#forms) · [Modals](#modals) · [Settings](#settings-pages) · [HTMX](#htmx-usage)
- [Member forms](#member-declarations-and-administrative-preview) · [Explorer](#file-management-and-file-explorer)

## Design principles

Every page should help an administrator answer:

1. Where am I?
2. What is the current state?
3. What requires attention?
4. What can I do here?
5. What data already exists?
6. What will happen if I change something?

**Operational clarity is more important than maximum information density.**

Do not introduce visual complexity simply because Bootstrap offers a component for it.

## Application shell

Authenticated administration uses one shared shell:

```text
┌────────────────────────────────────────────────────────────┐
│ Sticky top bar                                             │
├────────────────┬───────────────────────────────────────────┤
│ Sidebar        │ Main content                              │
│                │                                           │
│                │                                           │
└────────────────┴───────────────────────────────────────────┘
```

### Desktop

Desktop is the primary target.

- Persistent sidebar.
- Sticky top bar.
- Main page owns vertical scrolling.
- Avoid nested scrolling regions.
- Use the available width without making pages visually dense.
- Prefer vertical stacking over many side-by-side cards.

### Tablet/mobile

Tablet/mobile support remains functional but secondary.

- Sidebar may become Bootstrap Offcanvas.
- Use the same navigation definition as desktop.
- Do not create separate mobile templates.
- Do not damage desktop usability merely to avoid every possible horizontal wrap.

### Report Portal

The Report Portal uses the dedicated `portal_base.html` layout and local
`portal.css` with native HTML and no scripts. Keep the compact report cards and
the single **Abmelden** action in the authenticated header. Explicit logout
revokes the current grant and needs no confirmation page.

Use one green-outline **Bericht geschrieben** link per report in the overview
and detail. It opens a standalone confirmation page with the report title,
**Abbrechen** as safe GET navigation and a red **Bestätigen** button in the
CSRF-protected POST form. The separate confirmation for revoking a consumed
Magic Link also offers safe GET cancellation.

Use the shared access-status card for link, session, confirmed revocation and
individual report states. Offer a link to the report overview only when the
session was reauthorized and the snapshot has an available report. The neutral
empty snapshot and operational failures have their own messages.

## Global page anatomy

Management pages should normally follow this vertical structure:

```text
Breadcrumb / context
Page title
Short description

Feedback

Status & Context       ← only if meaningful

Actions

Existing Data

Contextual resource actions
```

Do not add empty Status cards merely for consistency.

### Page header

Every management page starts with:

- breadcrumb or scope/context;
- one clear page title;
- one short explanatory sentence.

Avoid large hero banners.

### Feedback

Mutation feedback appears immediately below the page header.

Use Bootstrap alerts:

- `alert-success`
- `alert-warning`
- `alert-danger`
- `alert-info`

Feedback should state:

- what happened;
- why, when relevant;
- what the administrator should do next.

Do not rely on toast notifications for important operational feedback.

## Typography and information hierarchy

Use Bootstrap’s normal type scale and semantic HTML.

Recommended hierarchy:

```text
h1  Page title
h2  Major page section
h3  Subsection / detail group
body Operational content
small / text-body-secondary Secondary identifiers or metadata
```

Rules:

- One `h1` per page.
- Avoid oversized marketing-style headings.
- Prefer concise labels over prose-heavy cards.
- Secondary IDs, versions and timestamps should visually support—not compete with—the primary record name.
- Use bold text sparingly for state or labels, not whole paragraphs.

## Spacing and layout

Prefer a clear vertical rhythm.

Recommended Bootstrap patterns:

```html
<div class="mb-4">...</div>
<div class="mb-3">...</div>
<div class="d-flex gap-2 flex-wrap">...</div>
```

General rules:

- Major page sections should have visible vertical separation.
- Buttons in the same action group should have consistent gaps.
- Avoid tightly packed controls.
- Avoid large empty decorative space.
- Avoid multiple unrelated cards in the same row unless comparison is genuinely useful.
- Settings cards should normally span the full content width and appear one per row.

## Cards and administrative task ownership

Every administrative page and section serves one clear task. Show only the
facts and controls needed to complete it. Use task names, semantic headings,
consistent spacing and the existing Bootstrap visual language. Leave out
routine success messages, repeated context, empty supplementary groups,
decorative badges and technical identifiers outside diagnostic workflows.
Keep restrictions, required decisions, errors and consequences visible.
Explain exceptions where the user can act on them.

### Information cards

Answer one question per card, for example who the person is, which decisions
apply or which records belong to them. Stack compact full-width cards vertically.
Use definition lists, responsive rows or tables with clear label relationships.
Contextual text links are welcome. Descriptions and actions are optional.
Keep control collections out of these cards. Avoid nested cards and decorative
wrappers. Leave standard management lists unboxed and give empty primary
results a useful empty state.

### Action cards and navigation

Group related, available operations by task and give peers equal prominence.
Separate destructive or exceptional work. Omit empty action cards. Avoid long
button rows and catch-all menus that mix responsibilities.

Use ordinary text links for administrative page navigation and buttons for
operations and form submission. Omit redundant back links. Keep a contextual
link beside an action when it shortens a real workflow. Preserve visible focus,
keyboard operation and intentional whole-card navigation such as Data Hub.
Never nest interactive elements inside a link.

### Ownership in practice

Personnel owns master data, functions, assignments, official addresses and
departure. Phonebook owns contact details, addresses and contact lifecycle.
Neither offers invitations. Personen & Einwilligungen owns inventory, decisions,
assignments, attention, evidence and contextual invitation preparation.
Einladungen owns selection, draft review, explicit resends and delivery.
Datenabgleich owns linking, corrections, duplicates, consolidation and exceptional
identity maintenance. Settings own activation and configuration. Members make
and withdraw decisions and inspect their own evidence and privacy information.

Apply these rules to new and revised administrative pages. The
[privacy person detail](administrator-guide.md#review-identities-in-datenabgleich) is the reference. Reuse its structure
where useful without exposing every related feature on every page.

## Data Hub style

The Data Hub is the visual gateway to distributed/reference data and, for
system administrators, global system-managed configuration.

It is **not a CRUD dashboard**.

Typical modules:

- Hydrants
- Personnel
- Fire Plans
- KLGV Plans
- Dangerous Goods (SYSTEM-published encrypted JSON)

### Card anatomy

Each Data Hub card should follow the same structure:

```text
[Icon] Module name

Short one- or two-line description.

Active records     428
Publication        v17 · Current
Last changed       Today · 14:42

The whole card is the module link.
```

Suggested HTML structure:

```html
<div class="card h-100">
  <div class="card-body d-flex flex-column">
    <div class="d-flex align-items-center gap-3 mb-3">
      <div class="firedash-module-icon" aria-hidden="true">
        <!-- vendored/local icon -->
      </div>
      <h2 class="h5 mb-0">Hydrants</h2>
    </div>

    <p class="text-body-secondary">
      Water supply reference points distributed to operational tablets.
    </p>

    <dl class="row small mb-4">
      <dt class="col-6">Active records</dt>
      <dd class="col-6 text-end">428</dd>

      <dt class="col-6">Publication</dt>
      <dd class="col-6 text-end">v17 · Current</dd>
    </dl>

    <!-- use the enclosing card as one semantic accessible link -->
  </div>
</div>
```

### Data Hub card content

Cards may show:

- module name;
- icon;
- short description;
- active record count;
- authoritative active publication version plus secondary update state;
- last changed time;
- a whole-card, keyboard-accessible navigation link; do not add a separate
  `Open module →` link or nested controls.

Cards should **not** contain:

- Import buttons;
- Edit buttons;
- Delete buttons;
- lifecycle actions;
- row-level actions;
- complex filter controls.

Those belong inside the module.

The displayed publication version is always the active/distributed version.
Queued, building, or failed candidate versions are secondary state only and
must never be presented as current. Use readable states such as:

- `v17 · Current`;
- `v17 · Update scheduled`;
- `v17 · Building update`;
- `v17 · Update failed`;
- `Not published` when there is no active publication.

#### Template-owned module metadata

Keep static titles, descriptions, icon choices, count labels and accessible
navigation text in Django templates. `portal/_data_hub_module.html` selects
metadata by an explicit stable `module.id`; `_data_hub_card.html` owns the
shared card markup and uses the local `_data_hub_icon.html` SVG partial.
Do not select cards or key tests by mutable display titles.

Department module IDs, in card order, are `file_management`,
`department_phonebook`, `department_hydrants`, `station_personnel`,
`department_fire_plans` and `department_klgv_plans`. File Management uses the shared `_data_hub_module.html` and `_data_hub_card.html`
renderer, with Total size and Publication metrics. The System Data Hub
module IDs are `dangerous_goods` and `system_vehicle_rescue_guides`; Outbound Email belongs in System
Settings, not either Data Hub. Inherited rescue
configuration uses the same `system_vehicle_rescue_guides` ID in a read-only
article, with its department-specific description owned by the template.

Views retain authorization, module visibility/order, tenant-scoped counts,
URLs, capability/configuration values, dynamic provider/delivery/status values
and configuration-derived styling. Publication summaries remain authoritative
Python state; the template renders the unpublished fallback. Template branches
never grant access. Test IDs in server context. Review labels, distinct icons, accessible
text and navigation structure manually in rendered HTML, outside pytest.
Backend tests cover authorization, state, filtering and safe output; they do not
assert visual appearance or the presence of UI controls. Preserve external-link safety
attributes and never nest links or buttons inside navigation cards.

### System-managed configuration cards

SYSTEM-managed configuration is not a SYSTEM publication. It has no source
revision, publication version, staging/build state, rollback, dirty state, or
publication attention. It is administered once globally and inherited by
departments without department-specific configuration rows.

The System Data Hub uses the same card layout as the Department Data Hub. A
system card may link to a dedicated configuration page; that page owns the
single focused form. Do not place multi-field CRUD controls inside the gateway
card.

Department Data Hub currently uses a **System-provided configuration** section
for both inherited configuration and read-only SYSTEM publication status. These
articles contain no activation, editing, build or rollback controls. Configuration
cards show effective values with labels such as **Enabled**, **Web**, and
**System managed**. Dangerous Goods is a publication-status article in that same
section: show **Published**/**Not published**, authoritative version and secondary
update state. Its placement does not make it configuration or remove its global
publication lifecycle.

Vehicle Rescue Guides is the current example: System Data Hub may edit only
the Euro RESCUE web application URL. Provider and delivery mode are displayed,
not editable. Department Data Hub displays the same effective URL read-only.

SYSTEM publications remain different: system administrators publish a dataset
once globally, and eligible departments consume the authoritative publication
read-only. Ownership scope remains distinct from delivery mode and distribution authorization.

### Data Hub icons

Icons should improve recognition, not decorate the page.

Guidelines:

- Use one coherent icon family.
- Use vendored/local assets only.
- Keep icon weight and size consistent.
- Pair every icon with text.
- Never make an icon the only accessible label.

Suggested conceptual mapping:

- Hydrants — hydrant / water-supply symbol.
- Personnel — people / crew symbol.
- Fire Plans — building / document-plan symbol.
- KLGV Plans — garden / allotment / map-plan symbol.
- Future datasets — choose an icon directly tied to the operational concept.

For KLGV, the visual should communicate **Kleingartenverein / allotment-garden plans**, not a generic unknown-file icon.

### Data Hub grid

Desktop recommendation:

- two or three cards per row depending on available width;
- cards in one row should have equal visual height where practical;
- avoid squeezing four or more operational cards into one row.

At narrow widths the grid may collapse naturally.

The Data Hub itself may be visually card-based even though ordinary management lists should not be boxed.

## Status language

Use Bootstrap semantic colors consistently:

```text
primary      ordinary primary action
success      healthy / completed / active
warning      pending / attention required
danger       failed / stale / lost / destructive
info         informational operational state
secondary    inactive / retired / neutral
```

Status must always include text.

Good:

```text
Active
Pending
Stale
Retired
Failed
Publication current
```

Bad:

```text
●
red dot
green badge with no label
```

Color communicates state, not decoration.

## Overview and attention UI

Overview is attention-first.

Order:

```text
What requires attention?
↓
General operational state
↓
Where should I go to resolve it?
```

Do not turn Overview into a generic analytics dashboard.

Attention items should:

- represent real backend-supported conditions;
- explain why attention is required;
- include a clear destination;
- avoid duplicate counting of the same underlying scope/problem;
- not behave like a notification inbox.

Use concise operational wording:

```text
3 publication scopes require attention
2 Tablets are unassigned
1 administrator account requires action
```

Prefer a meaningful link to the affected resource over a generic “More”.

## Management lists

All potentially large management lists must be:

- server-side bounded;
- deterministically ordered;
- server-filtered;
- paginated.

Standard structure:

```text
Existing resources

Search / filters

Showing 1–100 of 428

Results table

Previous                         Next
```

### Table presentation

Baseline:

```html
<table class="table table-hover align-middle">
```

Management tables should normally be part of the page document flow.

Unless the data requires horizontal scrolling, avoid these wrappers for desktop management lists.

- `.table-responsive`;
- `overflow-auto`;
- `overflow-x-auto`;
- fixed-height containers;
- max-height containers.

The page owns vertical scrolling.

### Columns

Avoid excessive columns.

Prefer:

```text
Primary record
Status
Operational context
Last changed
Actions
```

Secondary identifiers may appear below the primary name:

```text
HLF 1
Vehicle ID · 17
```

### Record navigation

The primary record name or identifier links to detail.

```text
Primary name → detail
Actions ▼    → mutations
```

Do not make the whole row clickable.

Do not include a redundant `View details` item in Actions when the primary record already links to detail.

## Filtering and search

Filter server-backed lists on the server.

The system and department settings overviews use local Alpine filtering.
Put static English and German terms in `data-settings-keywords` on each
authorized section inside its permission check. Never index rendered text
or form values. Hide sections in place, keep validation errors visible and
cloak only the search controls so all sections remain usable without Alpine.
Match trimmed, case-insensitive substrings. **Clear search** returns focus
to the field. Reuse `static/components/settings_search.js`.

For non-sensitive filters use the following pattern. For privacy searches,
keep criteria in POST bodies, omit URL updates and disable HTMX history.

Use HTMX to refresh server-rendered results. Preserve ordinary GET form submission as a fallback.

Canonical Personnel pattern:

```html
<input
  type="search"
  hx-get="..."
  hx-trigger="input changed delay:1s"
  hx-target="#person-results"
  hx-swap="outerHTML"
  hx-include="#person-filter-form"
  hx-push-url="true">
```

Use approximately 1–2 seconds of debounce for free-text search.

The actual Personnel implementation applies this behavior to every `input` and
`select` in the normal GET filter form: search fields use `input changed
delay:1s`; selects use `change`; each request includes the whole form and
replaces only the results region. This makes typing, pasting, and clearing text
live without requiring Enter, while preserving ordinary GET form submission
when HTMX is unavailable. Criteria changes omit `page`, returning to page 1;
pagination links preserve active query/filter parameters and target that same
results region.

The debounce is driven by the text input event while the field remains focused.
Search must execute after the idle delay without requiring blur, clicking
elsewhere, Enter, or form submission.

Rules:

- filters should reflect meaningful visible columns/domain fields;
- preserve selected filters during pagination;
- typing, paste, and clearing must all refresh the server-side result set;
- preserve filters after relevant mutations where practical;
- show one **Zurücksetzen** action and the result count;
- apply live filters automatically. Keep a safe first submitter for Enter and
  expose manual application only in `noscript`. If scripting works but HTMX
  fails, Enter and the remaining native controls provide the limited fallback;
- in privacy pickers use HTMX only for automatic filtering. Explicit actions
  use native POST. Disable submitters together with pending selections;
- do not load the entire dataset into JavaScript and filter client-side.

Historical/inactive records should normally remain hidden until explicitly selected.

## Actions

### Module-level actions

The Actions section contains workflows that create or initiate module-level work.

Examples:

- Create Station
- Register Tablet
- Import Hydrants
- Import Personnel
- Create Administrator

Use a small number of clearly prioritized buttons.

### Resource actions

Actions affecting one existing resource belong:

- in the row `Actions ▼` dropdown; or
- on the detail page.

Examples:

- Edit Data
- Assign
- Mark inactive
- Retire
- Suspend
- Revoke
- Replace installation

Lifecycle transitions must come from backend rules.

Never use a generic free-form status dropdown to bypass domain lifecycle semantics.

### Destructive actions

Use `btn-danger` only for genuinely destructive actions.

Permanent Delete should normally be:

- on the detail page;
- explicitly confirmed;
- clearly separated from normal lifecycle actions.

## Forms

All forms use Bootstrap’s form language.

Use:

```text
.form-label
.form-control
.form-select
.form-check
.form-text
.invalid-feedback
```

Example:

```html
<div class="mb-3">
  <label for="id_name" class="form-label">Name</label>
  <input
    id="id_name"
    name="name"
    class="form-control"
    type="text">
  <div class="form-text">Short permanent help text where useful.</div>
</div>
```

Rules:

- visible labels;
- one logical input per line unless closely related;
- avoid raw `{{ form.as_p }}` as final UI;
- use selects for bounded choices;
- use textarea only when genuinely multiline content is expected;
- validation errors appear adjacent to their field;
- helper text is permanent where the concept is non-obvious.

## Modals

Use Bootstrap/HTMX modals for short focused interactions:

- create;
- edit;
- simple assignment;
- confirmation;
- short lifecycle actions.

Use dedicated pages for:

- batch imports;
- multi-step review;
- adoption;
- installation replacement;
- complex recovery;
- settings;
- large workflows.

### Simple form dialogs

Extend `components/_simple_form_modal.html` for a single POST to the current
path. Keep the header, scrolling body and footer directly inside
`form.modal-content`. Supply the title, HTMX target and any custom fields
through the existing context or blocks. Reuse the shared HTMX modal controller.
Keep independent actions such as dangerous-goods preview Apply in a dedicated
dialog without an enclosing upload form.

Use `components/_coordinate_lookup.html` for the static WGS84 link. Never add
record data to the URL. Keep staged values and Apply instructions in ingestion.

### Modal behavior

Use `components/_htmx_action_modal.html` once for the target container.
It records the opener before an external request, opens the Bootstrap
instance after swap, disposes stale instances and clears the container on
dismissal. It restores focus if the opener is still mounted. Keep close
and cancel keyboard accessible. Check Tab, Shift+Tab and Escape after a
validation response. Simple forms scroll and become full screen below the
Bootstrap small breakpoint. Preserve one-time content cleanup and history
controls in [security](security.md#ingress-setup-credentials-and-mfa).

Required flow:

```text
Click
→ HTMX GET
→ content inserted
→ Bootstrap modal opens
→ POST
→ invalid response remains in modal
→ valid response redirects or refreshes appropriate region
```

Do not trigger Bootstrap to open a modal before HTMX has inserted valid modal structure.

Use explicit button types:

```html
<button type="submit">Save</button>
<button type="button" data-bs-dismiss="modal">Cancel</button>
```

Validation errors must preserve entered values.

## Detail pages

Detail pages are the authoritative place for:

- full identity;
- status;
- lifecycle/security context;
- audit/context;
- complex resource actions;
- permanent deletion where allowed.

Suggested layout:

```text
Breadcrumb
Resource name
Short identifier/context

Status & Context

Actions

Details

History / related resources

Danger zone
```

Do not crowd detail pages with every possible related record. Keep histories bounded.

### Personnel station assignments

In the Department Administrator Personnel list, show the current home station
and short code in one column, with the effective temporary assignment count
as secondary text. Keep search, filters and pagination in the shared HTMX
results region. Station Administrators keep their scoped Person and Status
columns.

For Department Administrators, stack four full-width personnel detail cards
in order: **Data**, **Station Assignments**, **Commander**, and **Lifecycle**.
Use consistent card padding, semantic headings and vertical spacing. Show the home
start date and active temporary assignment expiries using the department
presentation policy. Historical assignments are retained in the database.
Assignment actions open the shared person action modal and have ordinary GET
and POST fallbacks. Use a scoped native station select
with an empty first choice, visible field errors, and a local date and time
control labelled with the department timezone for temporary expiry.
Use publication feedback such as **Personnel update scheduled**. Tablet
delivery follows the asynchronous publication workflow.

Use a persisted text badge in **Commander**, with a confirmation link for the
applicable eligibility action. Use responsive action rows with the status or
description on the left and the action aligned to the right when space permits.
**Report delivery** is visible to Department Administrators and uses the
recipient policy to show neutral, success or warning text. The optional contact
field is in **Edit Data**. Use two wrapping rows separated by a divider for
**Offboard** and **Anonymize**, retaining their explanations.

### Station Administrator tablet management

Show the fixed station name and short code under **Devices / Tablets**. Use
the shared tablet summary, filters and results table with counts and vehicle
choices scoped to the station. Show a direct **Transfer** action for eligible
rows and in the detail action card. Tablet detail shows the asset, current
assignment and current installation status using department-local timestamps.
Registration, lifecycle actions, installation history and API activity
require Department Administrator authority.

Use the shared tablet action modal and ordinary GET and POST fallback. Show
the current vehicle and station above a native **New vehicle** select. Start
with an empty choice and show only alternative operational vehicles in the
station. Keep Cancel available when there are no eligible targets. Transfer
feedback confirms the assignment change.

## Import pages

Imports are domain-specific and each scope owns an explicit user-facing
template/page while sharing the ingestion wizard services and partials.

A Hydrant import page imports Hydrants.
A Personnel import page imports Personnel.
A Station and Vehicle import page imports the paired Station/Vehicle CSV.

Personnel CSV uses the explicit `home_station` reference, never a generic
`station` column. It accepts an active Department Station Short Code or exact
full Station name; ambiguous references require review and missing references
never create Stations.

Do not use a cross-domain selector.

Import pages should contain:

```text
Back to [module]

Page title
Accepted formats
Download template
Import mode + help
Upload
Preview/review
Recent batches for this domain
```

Import mode belongs in the form, not in CSV rows. Do not render a select when
there is only one supported format or mode. The staging action is labelled
`Import and review`, and recent imports are domain-scoped, bounded, timestamped,
and newest first. Use explicit human-readable page titles; do not expose enum
identifiers. Hydrant import offers CSV and GeoJSON only.

Explain modes in plain language.

Example:

```text
Upsert
Create new records and update matching existing records.

Merge
Update provided values while retaining approved existing values where the
incoming field is intentionally blank.
```

Complex import review remains a dedicated page, not a modal. Its initial render
and HTMX replacements use the same shared review region. Keep Accept and Skip
at the top; both record staged decisions and advance to the next unresolved
item. The final item renders the review summary. Invalid corrective input stays
on the current item with its bound submitted values and field errors visible.
Canonical records change only through explicit final Apply.

For long-running synchronous administrator actions, give immediate, truthful
processing feedback. The submit control must disable while the request is in
flight to prevent duplicate submits, show a spinner and operation-specific
wording, and expose an accessible live status. Final import Apply uses
`Applying changes…` with `Processing this import. Large datasets may take a
minute.` Do not call synchronous processing a background job or invent progress
percentages; normal page flow remains preferred.

## Settings pages

Settings and status pages use separate full-width cards, one card per row.

Never place unrelated settings cards side by side.

Pattern:

```text
Tablet authorization
[settings...]
[Apply]

File storage quotas
[settings...]
[Apply]

Tablet asset numbering
[settings...]
[Apply]

Locale and time display
[settings...]
[Apply]
```

Use the standard page header and a short scope description. Each card covers
one coherent settings group. Keep simple groups inline with an independent form,
persistent field help where needed, validation feedback, and one save action.

For a complex workflow, show the persisted summary and relevant configuration
or verification state in its card. Link to a dedicated page with one
**Back to System Settings** link near the header that returns to the same scope.

Do not expose backend implementation details as user-facing settings unless they represent an authoritative supported policy.

## Navigation and context

Navigation is role-specific.

Do not make one giant sidebar with disabled entries.

### Department Administrator

```text
Overview

Distributed Data
    Data Hub
    Publications

Infrastructure
    Stations
    Tablets

Administration
    Administrator Accounts
    System Settings
    Datenschutzverwaltung
        Personen & Einwilligungen
        Einladungen
        Datenabgleich
    Feedback / Tickets (where authorized)
    Audit Logs
    Legal
```

Use horizontal navigation as an exception for
**Datenschutzverwaltung**. While active, show the same three links in both
sidebars and in a wrapping navigation row under the shared department header.
Mark only the current subsection in each list. The parent opens **Personen &
Einwilligungen**. Builder and configuration belong to System Settings.

Use two inventory cards. Group search, station code, status, consent and
reset under **Suche und Filter**. Place one line of link-style quick counts
above Person, Wache, Status and Einwilligungen in the second card. Show all
distinct station codes, plain administrative status and at most one consent
badge (green Vollständig, yellow Teilweise, red Abgelehnt or Widerrufen).
Use a plain dash without a decision. Show contextual criteria explicitly.
Keep horizontal scrolling inside the table container. Keep the name as the detail link and omit email addresses from the
table. Use CSRF-protected POST even without JavaScript, 300 ms text debounce,
immediate select changes and POST pagination. Keep the search field stable,
disable HTMX history and keep personal criteria out of links.

Always show Personal, Telefonbuch and Berichtsempfänger on person detail,
then current individual purposes in publication order. Use compact badges
with text, including gray **Nicht erforderlich** and yellow **Offen**.
Keep operational links separate. Only Einladungen owns bulk selection.
**Einladungen** groups **Personen auswählen**, manual entry, CSV import
and the template download in **Empfänger hinzufügen** above **Geplante
Einladungen**. Use one picker for linked people, independent personnel
and personal contacts, with origin filters including **Weitere Personen**.
Hide list controls only for an empty draft. Keep **Liste leeren**
as a separate native POST outside the live filter form. Use a responsive
table with person, station, address, source, status and actions. Show readiness,
declaration and individual resend state in text. Keep search inputs mounted
during POST fragment updates. Preserve selection across pages and distinguish
page selection from adding every filtered match. Show the complete message
and exact group with one address checkbox only on the final review page.

### Station Administrator

```text
Overview

Station
    Personnel
    Tablets
```

### System Administrator

```text
Overview
Departments

System Administration
    System Data Hub
        Vehicle Rescue Guides
    System Settings
    Audit / System Events
```

Data Hub modules do not each need permanent sidebar entries.

Pages not directly reachable from sidebar/Data Hub should provide a visible link back to their base scope.

## Dates and time

Prefer readable operational display:

```text
4 minutes ago
Today · 14:42
14 Aug 2026 · 14:42
```

For expiry/security workflows prefer explicit time:

```text
Expires at 14:47
```

Locale/timezone may affect UI presentation.

Do not change signed/protocol/security timestamp semantics merely for display.

Department locale/time policy is presentation-only: use bounded IANA timezone
choices and render Department-scoped administrator pages at the presentation
boundary. Station Administrators inherit their Department policy. Global System
Administrator views use the shared system presentation policy. Resolve the
policy from the page's administrative scope, including when a system page
displays a department record. Both policies use the same formatting rules.
Keep authoritative legal and explicitly required UTC representations intact.

## Member declarations and administrative preview

Use the three wrapping member tabs, Department branding and POST logout.
Keep decisions, dated text statuses and withdrawal controls visible outside
purpose disclosures. Group older grants under a counted disclosure. Use a
single continuous declaration with personal details, privacy information,
purpose fieldsets and a linked answer summary with explicit confirmation.
Reserve scroll space for compact sticky progress. Count choices equally.
Never move focus after an answer. Keep native details and required inputs
usable without Alpine. Only enhance submission gating and live counts when
the runtime loads. Use the same layout in the separate synthetic preview.

Use bold labels and regular values in **Persönliche Angaben**. Place
**Name korrigieren** next to known names and separate from the email.
Give each purpose a shaded card and link **Ja**, **Nein** or **Antwort fehlt**
from the confirmation summary. Validation errors need both field feedback
and keyboard-accessible summary links. Keep the CSP-specific member runtime
separate from the administrative preview.

## Loading, errors and themes

Keep filters mounted during result swaps. Indicate pending work, guard
against duplicate submissions and restore controls after failure. Preserve
native navigation and valid input on redisplay. Make empty results distinct
from request failure. Use Bootstrap semantic colors, borders and surfaces.
Check light and dark themes for legible muted text, focus rings, badges,
dialog backdrops and validation messages.

## Accessibility

Every interactive element must work with:

- keyboard;
- mouse;
- touch.

Required:

- visible labels;
- semantic headings;
- semantic table headers;
- accessible modal/page titles;
- meaningful button text;
- visible focus states;
- understandable validation;
- status text in addition to color;
- no critical icon-only controls.

Label the menu **Actions ▼**. Avoid unlabeled three-dot menus.

## HTMX usage

HTMX is appropriate for:

- search/filter result refresh;
- pagination regions;
- modal loading/submission;
- read-only status refresh;
- Tablet API activity;
- workflow-state fragments;
- selective content refresh.

Do not replace the whole application shell unnecessarily.

Use HTMX for transport and progressive enhancement. Keep authoritative domain state on the server.

## Frontend Architecture

Prefer native HTML wherever it meets the interaction requirements. Use Django
templates and Bootstrap for rendering and presentation, HTMX for server
communication and dynamic content, and Alpine directives and components for
local UI state and interactions.

Do not introduce custom JavaScript when native HTML, Bootstrap, HTMX or
Alpine.js can provide the required behavior. A custom JavaScript exception
must be technically necessary, narrowly scoped, explicitly justified and
approved during architecture review. This applies to application code,
including inline scripts and HTML event handlers. Approved third-party
libraries and browser test instrumentation are excluded.

Keep business logic, authorization and lifecycle decisions on the server.
Preserve existing security-sensitive browser behavior.

## New Data Hub module checklist

Review these questions when adding a Data Hub dataset or module.

### Identity

- What is the module’s short human-readable name?
- What icon represents it clearly?
- What is the primary record name/identifier?

### Card

- One-line description?
- Active/current count?
- Publication state?
- Last changed?
- `Open module →` destination?

### Module page

- Page title and short description?
- Meaningful status/context?
- Create/import actions?
- Search/filter fields?
- Default active/current lifecycle?
- Detail link?
- Actions dropdown?
- Server-side pagination?

### Data lifecycle

- What is active?
- What is historical/inactive?
- What is published?
- What mutation dirties/rebuilds publication?
- Can records be permanently deleted?
- Is deletion different from retirement/deactivation?

### Import

- Accepted formats?
- Template?
- Upsert/Merge semantics?
- Preview/review?
- Ambiguous references fail safely?

### Security

- Department or station scope?
- Department Admin permissions?
- Station Admin permissions?
- System Admin visibility?
- Audit events?
- Reauthentication needed?

A new Data Hub module should not be considered complete until these questions have explicit answers.

## UI anti-patterns

Avoid:

- a card around every table;
- nested scrolling management lists;
- hidden inline edit forms;
- giant dashboard grids;
- row-click navigation;
- redundant `View details` actions;
- free-form lifecycle status selects;
- critical icon-only buttons;
- unbounded tables;
- client-side filtering of entire datasets;
- cross-domain import selectors;
- destructive actions mixed with ordinary actions;
- decorative status colors without text;
- raw JSON/configuration dumps as the final admin UI;
- side-by-side full-width settings cards;
- fake UI for backend features that do not exist.

## Definition of a FireDash-consistent addition

A new page or module is FireDash-consistent when:

- it fits the shared shell;
- the page title/context is immediately clear;
- actions are placed at the correct module/resource level;
- forms use Bootstrap consistently;
- short workflows use the shared modal pattern;
- complex workflows use dedicated pages;
- lists are bounded, filtered and paginated server-side;
- record names link to detail;
- lifecycle actions come from backend rules;
- status uses shared semantic language;
- Data Hub remains a gateway;
- authorization is enforced server-side;
- destructive/security-sensitive operations remain audited;
- the page remains understandable without product-specific UI training.

## Publication ownership scopes

Publication ownership is explicit and must be shown independently from delivery and licensing.
`SYSTEM` publications are authored and published once by system administration and appear to eligible departments as read-only **System managed** content. `DEPARTMENT` publications are **Department managed**. `STATION` publications are department-managed and labelled **Station scoped**. Show delivery mode separately. Determine eligibility from the applicable authorization rules.

System-managed configuration is global configuration inherited by departments, but is not publication data. Vehicle Rescue Guides is implemented as one system-managed Euro RESCUE **Web** URL: system administrators edit it from System Data Hub and departments see it read-only as **System managed**. It has no publication lifecycle or department-specific copy. Dangerous Goods (`dangerous_goods`) is an implemented SYSTEM publication with
its own lifecycle and explicit distribution authorization, not inherited
configuration. No premium licensing model is implemented.

### File Management and File Explorer

One shared File Management parent and one shared File Explorer child serve
Department and Station Administrators. The parent owns scope, usage and the
Open File Explorer entry point; the child owns breadcrumbs, library-wide search,
folder-first sorting, bounded pagination, PDF links and contextual action dialogs.
Both normal roles use the same toolbar, rows, local SVG icons and focused forms.
Action links have ordinary GET/POST fallbacks; no per-row form collections or
unbounded destination selectors. Tables remain in normal document flow so row
menus are not clipped by overflow containers. Narrow layouts hide secondary
columns while retaining names and accessible action menus.

Department Administrators manage the department library and active station
libraries within their department. The Department Files parent includes
**Station File Management** and **Choose station…**. On the station parent, show
the station name and short code, a direct **Back to Department Files** link and
**Choose another station…** in a compact navigation row. The station Explorer
links back to its own parent and to the department parent. Keep the existing
station-only presentation and historical **Back to Station** navigation.

The shared chooser uses a Bootstrap modal and a bounded combobox (20 active
same-department search results), Arrow/Enter/Escape/Tab and pointer behavior,
selection announcements and valid ARIA relationships. HTMX debounces search,
replaces in-flight requests and renders result fragments. The shared Alpine
component manages selection, focus and highlighting, and rejects responses
for superseded searches. Keep standalone search and a native select available
without JavaScript.

In File Management, show the current station's label when switching from a
station library. Editing the label clears the pending choice. **Open station
library** confirms the choice and opens its canonical File Management URL.
Each browser tab retains its own station context. In Publications, choosing a
result applies the station filter immediately through HTMX and updates browser
history. Typing a new search leaves the applied filter in place until the user
chooses another station or clears the filter.

Both roles use the same station publication panel on the File Management
parent, with the existing **Publish Now** status and lifecycle rules. Department
and station publication administration and history remain in Publications.
The File Explorer contains the shared file management controls.

Explorer action anchors open one focused HTMX dialog or a standalone GET form.
Use ordinary CSRF POSTs, associated errors, retained input and per-file upload
outcomes. Recursive delete explains the affected items and requires explicit
confirmation. Move uses bounded destination browsing; preserve UUIDs on rename,
move and replacement. Search is library-wide; show containing paths and preserve
folder/search/sort in pagination. Names are escaped; folder/file links and action
menus remain separate semantic controls. No nested forms or whole-row click
handlers. Keep keyboard focus return, visible labels, live status, current
breadcrumbs, real URLs and accessible narrow-screen action menus. Verify opened
menus against clipping, not just their closed markup. See
[File Libraries](file-libraries.md#shared-explorer-routes-and-permissions) for
routes and the authorization/operation contract.

#### Publication detail conventions

Use shared status and Publication actions cards, responsive paginated history,
conditional danger zone and existing polling during active work. Identify System,
Department or Station ownership independently of state/delivery. Always display
the active publication version; a candidate is secondary. Show blocked restore
reasons and delivery compatibility rather than treating READY as proof of usable
delivery. Keep Rebuild visible with an explanation when disabled; confirmation
uses the scoped POST and `confirm_rebuild=yes`. Stale requests can still fail
service validation. Destructive active deletion must explain safe-predecessor
requirements. Follow existing scoped permissions rather than a new UI policy.

#### Source quotas and retired capacity UI

Source-library usage and quota feedback remain current. Over-quota guidance must
explain that growth is blocked while deletion, metadata edits and non-growing
replacement remain possible. Do not add tablet capacity warning panels, 20%
thresholds, approval screens/queues, review actions or publication capacity gates.
Those workflows/routes are retired; retained historical database models do not
represent supported user actions. Local device storage is managed by the iPad.
