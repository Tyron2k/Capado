# Known limitations and deliberate omissions

Things that are missing, imperfect, or deliberately absent, with what each one costs and
what it would take to change. Written so the next person does not rediscover them, and so
a deliberate omission is not mistaken for an oversight.

## Scope: this is not a costing tool

Rates, budgets and cost roll-ups are **out of scope**, by decision. The tool plans
capacity; it does not calculate money.

The design existed and was rejected for now, not abandoned as unworkable: a dated
cost-centre rate on `ResourceGroup`, money as integer cents, cost as
`min(demand, available) × rate` so you pay for what was consumed rather than what was
demanded, and a budget on a folder. ADR-008 and ADR-009 still refer to that reasoning,
because it is why the folder model and the no-per-person-rate boundary are shaped as they
are.

One consequence is load-bearing beyond the feature itself: with no costing there is **no
per-person monetary rate anywhere in the system**, which is part of why Capado is not
salary-adjacent (ADR-009, and the works-council document).

## Two booking models in one table

`assignments` carries `start_date`/`end_date` **and** `start_at`/`end_at`, and which pair
is populated depends on `resource_type`. Personal assignments use dates plus
`allocation_percent`; infrastructure assignments use timestamps and leave both date columns
and the percentage NULL.

Confirmed against a real deployment: all 85 assignments there are infrastructure, with
`start_date` and `allocation_percent` NULL throughout.

The code branches correctly — verified — but the shape invites exactly the class of bug it
already produced: two of the live 500s fixed in this release came from reading a column
that is NULL for one resource type. Anything touching `assignments` has to branch on
`resource_type` first, and forgetting to is silent rather than loud.

Fixing it means splitting the table or introducing a proper sum type, which is a migration
across every consumer. Not worth it today; worth knowing before adding a third booking
shape.

## Typed persistence and API contracts

All persistence entities now use native SQLAlchemy `Mapped[...]` columns and one `ORMModel`
registry/metadata. `MappedAsDataclass` keeps UUIDs and UTC timestamps available before the audit
listener runs; `eq=False` preserves ORM identity. API and CSV validation use independent Pydantic
schemas. CSV fields remain explicitly allowlisted by each domain; relationships and credentials
are never discovered as exportable data. Snapshots read persisted scalar columns only.

### Resolved since

The five global mypy exceptions and the legacy SQLModel operator filter have been removed, together
with the SQLModel dependency. Plain mypy checks all application modules in the existing CI job.
A complete Alembic comparison against migrated PostgreSQL is empty. The mappings also describe
previously omitted existing indexes, uniqueness and cascade/SET NULL rules; no database migration
is required. Tests retain authenticated scope checks, connected relationship loading, eager defaults,
UTC normalization, audit commit/rollback, and complete standalone/ZIP CSV round trips.

The generated OpenAPI contract covers every frontend JSON client, including planning overview
and OIDC status, which previously had no explicit response model. Finite suggestion, digest and
maintenance values are part of that contract. Input nulls and omitted keys retain their distinct
meaning. Complete collection clients read all pages before local filtering.

### Targeted query helper evaluation (#74)

The overview claimed to load dependencies in one pass but called `edges_for_project` in a loop.
The concrete correction is `WorkPackageDependencyService.edges_for_projects`: one scoped query,
grouped by successor project, retaining cross-project predecessors.

| Option | Maintenance and tests | Cost and transaction ownership |
|---|---|---|
| Focused service using `AsyncSession` | Keeps analysis boundaries and ORM tracking; test domain edges directly. | Reuses the caller's session; no new commits or per-project queries. |
| Targeted batch query helper | Removes the demonstrated query loop; assert scope and one roundtrip. | One method in the existing dependency service; no new abstraction file. |
| General repository boundary | Adds interfaces and translations without an interchangeable persistence need. | Still needs SQLAlchemy session/audit ownership; extra implementation and test contracts. |

Decision: retain request-scoped `AsyncSession` and focused services, using the targeted batch helper.
HTTP authentication/scopes stay in routers/dependencies, read analysis does not commit, write services
retain existing transaction ownership, and the session listener records writes in the same transaction.
Existing exceptions and HTTP handling are retained. There is no independent persistence provider to
replace and no repeated complex query requiring a repository today; re-evaluate when either appears.

### What this actually costs, measured on one feature

Building the digest (August 2026) hit the blind spot twice in one afternoon, in code that
passed `ruff`, `mypy` and `tsc`:

- `violation.shortfall_working_days` — the field is `working_days_short`. A plain typo on a
  frozen dataclass, exactly what `attr-defined` exists to catch. Reached runtime and was
  caught only by a unit test that happened to exercise that branch.
- `work_package.committed_date` — the field is `committed_delivery_date`, and it is on
  `Project`, not `WorkPackage`. So the mistake was not just a name: an entire loop had the
  wrong shape, iterating work packages for a value that only exists per project. mypy
  reported the file clean.

Both were found by writing tests and by grepping the models by hand. Neither would have
existed with `attr-defined` on. The lesson recorded here for the next person: **on this
codebase a clean mypy run is not evidence that an attribute exists** — check the model.

## The SMTP password is stored in plaintext

`organization_settings.smtp_password` holds the relay password as written. This is a decision,
not an oversight, and the alternatives were weighed:

- **Encrypt with a key from the environment.** The key then lives beside the database in the
  same compose file, so anybody who can read the database can read the key. It buys obfuscation
  rather than secrecy while adding key rotation as a new operational problem.
- **Environment variable only.** Genuinely better for secrecy, and rejected because the
  requirement was UI configuration: a field that can only be set by editing a compose file and
  restarting is not that.

The reasoning: an SMTP relay password is a low-value credential next to the planning data already
in this database. Anybody who can read `organization_settings` can already read every person,
project, and assignment. Protecting the password against database exfiltration while leaving the
planning data unprotected would be theatre.

What IS defended against is the realistic leak: the API never returns the password. The read
schema exposes `smtp_password_set` as a boolean, and the settings page leaves the field blank
rather than prefilling a dummy — an operator editing around a `••••••` placeholder sends the
placeholder. Omitting the field on save keeps the stored value; an explicit empty string clears
it, which is a separate button.

If this becomes unacceptable, the path is a secrets backend (the environment variable override,
or a mounted file), not encryption-at-rest with a co-located key.

## The applied baseline migration is excluded from lint

The consolidated migration `001_consolidated_baseline_schema.py` is excluded from ruff and
pre-commit lint. It has already been applied or stamped on existing databases, so changing it
for formatting alone is not worth the migration-history risk. The exclusion names only that
file; new migrations are linted normally.

## Full container builds do not run on every pull request

Pull requests lint both Dockerfiles and scan the production container configuration, but they do not
perform the full emulated `linux/amd64` + `linux/arm64` build. That build costs about 9.3 minutes per
run (backend 216s, frontend 339s — measured), with the emulated ARM layer accounting for most of the
time and historical hangs.

Instead, `build-images.yml` runs a cheap decision job every night. It publishes a new `:edge` pair
when `main` changed since the last successful publication, or when the images are seven days old and
need moving base-image security fixes. It can also be forced manually. Candidates are scanned by
digest before tags move, so a failed build or HIGH/CRITICAL vulnerability leaves the previous good
`:edge` in place.

The remaining limitation is timing: a Docker build regression can merge and is discovered by the
next nightly build rather than by the pull request. `edge-<sha>` and the OCI revision label make the
last published commit explicit. A published release uses the same build-and-scan workflow and will
not promote release tags when either image fails.

## Renovate transitive security fixes

As verified on 6 October 2026, Renovate 44.138.0 does not yet provide targeted transitive
security fixes for `uv.lock` and `package-lock.json`.
[Upstream support is still being implemented](https://github.com/renovatebot/renovate/issues/46377).
The first Capado update group left the vulnerable Mako and smol-toml versions in those
lockfiles unchanged, despite existing GitHub alerts and read access for the bot.

Dependabot **security updates** therefore remain enabled, alongside Dependabot alerts and
the dependency graph. Renovate refreshes both locks in the routine update group, with daily
native lock-only maintenance as a fallback when no routine group is pending. This may
refresh an affected indirect dependency, but is not a targeted security fix. GitHub alerts and `pip-audit` use different
advisory sources; an audit finding need not have a corresponding Dependabot alert. The
audit stays blocking even when no GitHub security update PR is available.
Remove this fallback only after upgrading to a Renovate release supporting both lockfiles
and verifying an actual transitive alert's fix. See [CI](ci.md) for the bot configuration.

## Legacy minimatch advisory in API tooling

As verified on 4 November 2026, the scoped `minimatch@^10` override upgrades ESLint,
its configuration matcher and the TypeScript parser to patched minimatch 11.0.4.
These are development dependencies. Runtime dependencies have no corresponding finding.

The former `openapi-typescript` package entered maintenance mode without security fixes
([maintainer announcement](https://github.com/openapi-ts/openapi-typescript/issues/2874)).
Capado now uses the maintained, pinned [openapi-typesafe 1.0.0](https://github.com/openapi-typesafe/openapi-typesafe/releases/tag/openapi-typesafe%401.0.0),
which generated byte-identical contract types apart from the generator comment.
The successor still depends on Redocly 1.34.25 and its callable minimatch 5.1.9 API.
The earlier npm audit mapped GHSA-g3hv-75wg-m249 to every version `<11.0.1`.
On 2 January 2027, `npm audit --package-lock-only --audit-level=high` reported
zero vulnerabilities with the same minimatch 5.1.9 chain still installed. The
[maintainer's advisory](https://github.com/isaacs/minimatch/security/advisories/GHSA-g3hv-75wg-m249)
describes amplification in `firstPhasePreProcess()` with `optimizationLevel >= 2`.
The inspected [5.1.9 source](https://github.com/isaacs/minimatch/blob/v5.1.9/minimatch.js)
contains neither that method nor the optimization-level mechanism. This is a
source-based applicability assessment of this specific advisory. No audit finding
has been suppressed or dismissed.

Forcing minimatch 11 into Redocly's legacy dependency breaks its callable API.
Forcing current Redocly 2 into the former generator also failed: it imported
`@redocly/openapi-core/lib/ref-utils.js`, which the newer package does not export.
Do not force a Redocly major update outside the successor's declared dependency range.
Retire this legacy chain when the generator supports the updated Redocly API,
then validate the generated contract before removing the compatibility note.

## Free-text fields defeat the enum work

`Absence.note` (500 chars) and `AuditLog.reason` accept anything. Historical migration 013
(consolidated into baseline 001) removed the
`sick` absence reason precisely because it was health data, and a note reading
"Krankmeldung liegt vor" puts it straight back — observed in testing against real-shaped
data.

No technical fix exists for free text. The mitigation is purpose limitation stated to
users, which is what the works-council document commits to. Removing the fields entirely
was rejected: traceability of planning decisions is their purpose, and "Vertretung durch
Kollegin" is exactly what a planner needs to record.

## Baseline entries have no volume cap

A freeze writes one row per project, work package and assignment — thousands per baseline
on a real plan. Retention exists but defaults to **disabled**, because a baseline is a
deliberate record rather than a by-product (ADR-007).

So a deployment that freezes weekly and never sets a period will accumulate indefinitely.
That is the intended trade, not an oversight, but it is a trade.

## Work packages may lie outside their project's date range

Reported as a **warning**, not rejected. A project's dates are a container, and a work
package that runs past them is usually a signal to move the project boundary rather than an
invalid entry. Existing rows in this state are surfaced only when someone edits them, so a
deployment can carry them silently for a long time.

## The plan is only as good as its lead times

`WorkPackageTemplate.lead_time_working_days` is optional and empty by default. Until it is
filled, the lateness warning stays silent — it does not guess a duration.

This is correct behaviour and a practical trap: a deployment can look healthy purely
because nothing has told it how long anything takes.

## Availability windows are inert until defined

An infrastructure resource with no windows counts as available around the clock, which
keeps every pre-ADR-005 plan valid. The consequence is that the whole window-violation
mechanism does nothing on a fresh deployment: a booking at 03:00 on a Sunday is accepted
until somebody defines operating hours.

## Individual Excel imports have no dedicated parsing timeout

All five importers reject files over 20 MiB and files over 10,000 rows (including the header) before
writing anything. Excel imports also check the ZIP directory before opening the workbook and
reject a declared total uncompressed size over 100 MiB. The upload is read only up to the size
limit plus one byte, and parsing runs in a thread pool. Imports remain admin-only.

Workbook parsing has no dedicated time limit. Parsing time and memory usage depend on the
workbook structure as well as its size.

Complete area CSVs have 100 MiB/200,000-record bounds; the ZIP bundles those same files with
50 MiB archive, 100 MiB expanded and 200,000-total-record bounds. Its credentials/session exclusions and empty-target requirement are deliberate; see
[import and export](import-export.md) for both workflows.

## Local passwords cannot be reset by their owner

A user who forgets their **local** password cannot recover it themselves. Two of the three doors are
closed:

- **No forgot-password flow.** There is no reset endpoint and no reset mail. SMTP serves the digest
  only.
- **Setup is a one-time door.** `POST /api/auth/setup` answers 403 as soon as any user exists, so it
  cannot mint a replacement admin.

**An administrator can reset it.** `PUT /api/users/{id}` accepts a `password` field and sets
`must_change_password`, so the value the admin chose is a handover credential the user replaces at
next login. That closes the ordinary case — somebody forgot their password and asks — without a mail
server. The audit log records that the field changed; the hash itself is redacted.

What remains is the case where **nobody with admin rights can log in**.

### OIDC is the recovery path for a locked-out administrator

An OIDC login **links to an existing account by email address and keeps that account's role**
(`routers/oidc.py`, `_find_or_create_user`). An administrator who has forgotten their local password
gets back in through SSO, as an administrator, provided all of:

1. OIDC is configured and the provider is reachable.
2. The email the provider asserts equals the email on the Capado account.
3. The provider asserts `email_verified: true`, unless `OIDC_REQUIRE_VERIFIED_EMAIL=false`.
4. That account is still active.

`/api/auth/login` is never disabled, so the local password stays a parallel door either way — which
means the setup admin's password is typically used once at install and never again. That is precisely
the password that is forgotten a year later.

### Local operator recovery

If no administrator can sign in, the trusted operator can recover the **sole active
administrator** through the [interactive local command](../how-to/recovering-administrator-access.md).
It preserves the account and OIDC link, requires a password change, revokes refresh
tokens and records the intervention with redacted audit values. It is not a public
password-reset API and does not create, promote or reactivate accounts.

OIDC cannot provide recovery when:

- **No OIDC configured.** A single-admin deployment that loses that password has no way in but
  using the local operator procedure above.
- **Email mismatch.** No link happens. If auto-creation is enabled the SSO login instead produces a
  **viewer** (`role=UserRole.viewer`), which cannot repair anything.
- **Provider unreachable.** Only the local password remains, and it is the forgotten one.

On any deployment you would be locked out of: create a second admin account, or make sure the admin's
email matches what your IdP asserts.

There is no CLI script for this. An earlier `app/scripts/create_admin.py` softened it and was removed,
because the setup
endpoint covers first-time creation both interactively and scripted, which is the case that actually
occurs. That removed a workaround, not a feature — the script skipped an address that already existed,
so it never reset a forgotten password either.

## OIDC account linking trusts the provider's email claim

The linking described above matches on `userinfo.email`. Whoever can make the identity provider assert
`admin@your-company.example` reaches the matching Capado account on first login, **with that account's
role** — which is what makes SSO recovery work, and what makes an unverified address dangerous.

**The provider has to vouch for the address.** `email_verified` is read from the
userinfo response and a login is refused when it is absent or false, with the reason logged. The gate
sits in front of **both** the linking and the auto-creation step, because putting it only in front of
creation would repeat the mistake below.

`OIDC_REQUIRE_VERIFIED_EMAIL=false` turns it off, for a provider that omits the claim entirely and
whose addresses you trust. Before setting it, check what your provider actually returns from its
userinfo endpoint — many send the claim and some do not.

### authentik returns `false`, on purpose

Verified against a live instance (authentik 2026.8): the discovery document lists `email_verified`
under `claims_supported`, and the built-in email scope mapping returns it as **false**. That is not a
misconfiguration — authentik's documentation states it "has no way to confirm whether a user's email
is verified", and that defaulting to true "could introduce unintended security risks". Enough
integrations hit this that authentik documents a custom mapping for each of them.

So an unmodified authentik has its logins refused by the gate above. That is the gate doing its job:
the provider is saying it cannot vouch for the address, which is exactly the condition being refused.
The question it hands back to the operator is whether the addresses are trustworthy for another
reason — typically that accounts are created by hand in a directory nobody else can register in.

Two ways to say yes, and they differ in reach:

- **`OIDC_REQUIRE_VERIFIED_EMAIL=false` in Capado.** The trust decision applies to Capado alone.
- **A custom scope mapping in authentik returning `email_verified: true`.** Every application
  connected to that provider now hears that the address is verified, including ones that decide
  account merging on it.

Prefer the first unless the second's reach is what you want.

**The obvious mitigation still does not mitigate this.** `OIDC_AUTO_CREATE_USERS=false` prevents *new*
users from being created; the linking step runs BEFORE that check, so an operator who reads that flag
as "nobody unexpected gets in" is wrong. That is why the verification gate is a separate setting rather
than folded into it.

Two things the gate does **not** cover:

- **An already-linked account** is matched by `external_id`, the provider's subject, and needs no email
  trust — so it is deliberately exempt. Refusing there would lock out every SSO user the moment a
  provider stopped sending the claim, which is a self-inflicted outage rather than a safeguard.
- **The claim is read from the userinfo endpoint**, not from the ID token. A provider that returns it
  only in the token is treated as not asserting it.

## Self-service is read-only, and the link is set by hand

`GET /api/me/plan` lets a person read their own assignments, absences and qualifications once an
administrator has linked their account to the scheduled person (`users.resource_id`). Two absences
somebody will look for as soon as they see that screen:

- **No calendar feed.** There is no ICS endpoint, so the plan cannot be subscribed to from Outlook or
  a phone. It is a page you visit.
- **No leave request.** A person cannot ask for absence and a manager cannot approve it here.
  Absences are entered by whoever plans them. That is not an oversight of convenience: an approval
  workflow around absence data is a co-determination question of its own, so it was deliberately
  separated from read access rather than bundled with it.

**The link is deliberately manual, one account at a time.** Nothing matches accounts to people by
name or email address: `personal_resources` has no email column, and matching on a name is the kind of
heuristic that silently connects the wrong Müller — to somebody else's plan, absences and
qualifications. The cost is that an operator links accounts by hand; the alternative was a guess with
personal data on the other side of it.

An account with no link behaves exactly as before, and answers 409 rather than an empty plan.

## Dates are localised on the display side only, and not everywhere

`formatDate` and `formatDateTime` take a `locale`, but it defaults to German, and only the
digest panel passes one. Every other screen renders `DD.MM.YYYY` whatever language the UI is
in. The helper is locale-capable; the app is not yet locale-consistent.

**The input side is why it stopped there.** `DateField` uses `DISPLAY_DATE_FORMAT` for typing
as well as display, and `parseDisplayDate` reads `DD.MM.YYYY`. Localising display alone would
show a date in one order and demand it typed in another — worse than being uniformly German,
because a user who copies what they see back into a form gets it rejected, or worse, accepted
as a different day.

Finishing it is therefore not a formatting change. It changes how people type dates, which
for the current audience means changing something that works, so it wants its own decision
rather than being carried along by a display fix.

Ordering is done by rearranging ISO parts textually, never through `Intl.DateTimeFormat`:
that needs a `Date`, and constructing one is the bug class `utils/date.ts` exists to prevent
(see [date handling](date-handling.md)). Any future locale has to be expressible as a
rearrangement of year, month and day, or it needs a different mechanism — a locale wanting
month NAMES would need them translated, and that is the point at which this approach stops
being enough.

## Brand-colour contrast has not had a full interface audit

The navigation and header use darker shades of the configured brand colour rather than the raw value.
For the default `#0d9488`, white text has about 6.04:1 contrast on the navigation and 8.20:1 on the
header; the user's small name in the header is not the failure previously described here.

The small company subtitles and navigation labels now use a fully opaque foreground selected for the
4.5:1 normal-text threshold on those surfaces, including pale custom brand colours. The generic
`readableForeground` helper still uses the 3:1 threshold for large text and icons. A full contrast
audit of the rest of the interface is still outstanding.

## The query layer does not cover session state or client state

Every server READ in the frontend goes through TanStack Query, and every WRITE through a mutation that
declares the affected keys untrue. Three things are deliberately outside that, and each is a category
difference rather than a screen nobody got to:

**The authentication session.** `AuthContext` holds the access token, the signed-in user, and the
restore-on-mount bootstrap in plain state. A session is not a cacheable server value: the token is
consumed by the request interceptor on every call, and "stale" is not a meaningful thing for it to be.
Caching it would also invert the dependency — the query client would need a token that the cache is
supposed to hold.

**User preferences.** Colour scheme and locale live in `localStorage` and are never sent anywhere. There
is no server copy for them to be stale against. They sit beside the branding in `SettingsContext`, which
*is* a query, and the two are kept apart on purpose.

**Commands.** Signing in, first-run setup and changing a password are `useMutation` without any
invalidation, because there is no cached value they make untrue — a login decides who is asking, it does
not change what the answer is. The report downloads are the same shape.

The measurement that answers "is anything left" is not a single grep, and one grep is what made an
earlier version of this section wrong. `grep -rl useQuery frontend/src/features` finds hand-rolled READS
in the feature tree; it does not find a file that only writes (`ConflictResolutionActions` tracked its
pending state as `setSaving` and was invisible), a file outside `features/` (`RequirementsEditor` held a
module-level cache), or a different spelling of the flag (`setIsLoading`). Searching for a hand-rolled
loading flag of any spelling across all of `frontend/src` is the question that finds those.

The order that has worked is by shared *insight* rather than by file size — the keys before the second
screen, the first mutation before the fifth read screen, everything that changes capacity in one batch —
because each batch's decisions are what the next one copies.
