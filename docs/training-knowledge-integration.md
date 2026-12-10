# Training knowledge and analysis integration

Knowledge and analysis/entitlement services use shared SQLAlchemy metadata.
`PostgresKnowledgeStore` implements the knowledge repository; `KnowledgeApplication`
connects persistence, source access, staged fact review, statistics and Best buzz.
See [database operations](database-operations.md#schema-baseline) for migrations.

## Anki interchange

The backend supports owner-only legacy `.apkg` export and staged selected import, with
optional palette-only AI tagging and import/tagging controls in the administrator AI settings.
See [Anki interchange](anki-interchange.md) for exact API/limits, quota distinctions,
format/media mapping, migration and verification limitations. Mini App controls/localization
remain a subsequent UI batch; plain import never requires or calls AI.

## Integration decisions

- Sharing stages an immutable private review of the current collection. Only the
  recipient's explicitly selected candidates become permanent, independently editable copies
  in their own library. Later edits/deletions never propagate. Repeating
  a send adds only uncopied facts; it never overwrites or resurrects prior copies.
  Approval skips an already-copied source before claiming any new content fingerprint,
  so a skipped edited resend cannot block that content from an independent sender.
  Durable recipient/content-fingerprint claims also deduplicate equivalent facts
  arriving through different sources or sharing links, including after editing or
  deleting the imported copy. Existing copies are preserved by migration.
  Tags and available current statistics are copied without new AI calls. Copies
  grant no packet rights and expose no private source metadata.
- Training disclosure, cross-mode exclusion and modifiers belong in
  [training](training.md); analysis cache isolation and provider setup belong in
  [Training AI](training-ai.md). Instructions/comments remain verbatim, including
  whitespace and ambiguous dates such as “before 1500 A.C.”.
- Initial free policy defaults are 24 themes for dissection and a separate 24 themes for
  Best buzz per trainee per day; Common knowledge defaults to 50 estimates per day.
  These are not fixed plan guarantees: effective tier allowances and administrator overrides
  follow [AI administration](training-ai.md#administrator-ai-functionality).
  Packet requests reserve their distinct theme count, settle that count on success,
  and refund it on failure/cancellation. Over-budget packets are rejected atomically.
  The initial reset is midnight UTC, with free cache hits and feature authorization still
  enforced. Category cache charging and request caps remain configurable; initial caps are
  3 queued requests and 2 concurrent computations per feature. Coalesced waiters count as
  one computation. Custom category assignments are preserved;
  former free defaults migrate to 24 themes. Recorded usage is not repriced.
- Common knowledge is an LLM estimate for adults in the relevant language
  community, rather than quiz specialists. Packet language takes precedence;
  otherwise use trainee locale. Manual facts use their owner's locale.
- Analysis accepts at most 16 chunks of 12,000 characters, never splitting
  questions, and at most 200 extracted facts per provider response. Packet aggregates
  and provider-free cache reuse have no separate fact-count ceiling; cached transformations
  still obey the per-response bound. Calls have a 120-second deadline.
  A separate worker uses an hour-long job lease. Gameplay workers claim only
  their registered kinds.
- Completed request/status records are pruned after 30 days; old cached AI results
  are removed once no surviving request references them.
  Saved facts/copies, uploads, training history and pinned session boundaries remain.
  Expired preparations require recomputation and can use quota again. This storage
  management default remains unchanged. Hourly reconciliation refunds orphan
  reservations older than a day, excluding active requests. Private retirement
  denies reads immediately and emits a durable event for payload/checkpoint cleanup.
- Mentions is unavailable until supported GotQuestions access is established.
  Bingo is `pending_calibration`; missing values never become zero. Extracted
  source URLs must already occur in the pinned source.

## Configuration and persistence

Provider setup, policy enablement and live acceptance prerequisites belong in
[Training AI](training-ai.md#enabling-and-live-acceptance-operator-steps-not-automated-test-claims).
The same guide owns provider API evidence and exact model-ID examples.

Facts keep content and provenance in separate fields. Ordered links, provenance,
application outcomes and immutable statistic snapshots use JSONB; tags and
ownership-enforced associations are relational. SQL filters, keyset cursors and
batched tags/statistics bound fact pages to 25 cards without per-card reads.

Dissection stages a durable owner-private review after another source-access check;
completion never silently adds facts. Approval adds only explicit selected candidate IDs.
New and normalized-name duplicate candidates default selected; exact editable-content
matches default unselected. Editable equality compares normalized title, description,
author, ordered link URLs/titles and image IDs, ignoring internal link origin and packet
provenance; tags and statistics do not affect equality. Classification and approval use
the same comparison without changing stored provenance or historical retry fingerprints.
Approval rechecks current content and durable source/hash claims
under account locks: it never overwrites or resurrects deleted/edited imports. Decisions
are terminal and retryable with the same selection. Follow-up comments create another
analysis revision; rejected reviews add nothing.
Statistics run separately with quotas; unavailable metrics never prevent saving facts.

## Coloured tags, durable links and packet cards

Tags persist a normalized six-digit RGB `colour` (`#64748b` for existing tags).
`GET /api/miniapp/knowledge/tags` returns `{items:[{tag_id,name,colour}]}`.
Default tags are seeded once on first palette/tag-mutation access for existing and new
users; deleting a default never reseeds it. Custom tags are retained. Canonical names stay
normalized; palette items add `label` with the requested display capitalization (including
`Chemestry`). The existing `tag_create`/`tag_rename` POSTs accept `colour`; omitting colour
on rename preserves it. Fact detail tags add `colour` while fact lists keep
`tag_names`. Fact create/update still accept selected `tag_names` for compatibility.
The Mini App should select from this palette, with explicit new-tag creation.
Fact search accepts repeated `tags` query parameters and matches **all** selected
normalized tags (at most 32); legacy `tag` intersects them. Fact merging is removed
from HTTP, gateway and services. Historical merge tombstones remain intact.

Facts retain internal content versions for stale-write protection. List cards now
include description, links, images and the version without separate detail reads.
Fact cards and details always expose `packet_name:null`; packet provenance remains
internal. `author` is independently editable text, unknown as an empty string. Manual
create defaults to the creator's public nickname; extraction uses trusted pinned
question/theme authors, never model guesses. Search includes author, and the optional
`author` query filters by a literal case-insensitive substring. Sender attribution on
an import card is separate from fact authorship.

Images are immutable persisted raster attachments, not URLs embedded in fact text
or source links. POST `/api/miniapp/knowledge/image_upload` with `{source_base64}`
uses normal session, CSRF and idempotency protection and returns `{id,url,content_type}`.
PNG/JPEG/WebP headers and dimensions are checked; uploads are limited to 2 MiB and
20 million pixels. SVG and remote fetching are unsupported. Fact create/update
accepts up to eight distinct `image_ids`; omission preserves existing images and
an empty array removes them. GET `/api/miniapp/knowledge/images/{image_id}` checks
live uploader, owned-fact or owner-private review snapshot reference access, and serves raster bytes with
`no-store`/`nosniff`. List/detail `images` contains `{id,url,content_type}` metadata,
never image bytes. Permanent copies retain immutable attachments independently of
source edits/deletion and grant no packet metadata. Apply migration
`0026_knowledge_images` before deploying this API.

`GET /api/miniapp/knowledge/sharing` retains historical `grants` and `shared`
copy summaries and adds the creator's `links`. POST `knowledge/link_create`
with `{}` creates a reusable multi-recipient link. POST `knowledge/link_deactivate`
with `{link_id}` deactivates only a link owned by the actor. There is no expiry,
recipient binding or single-use consumption. Repeating a creation idempotency key
returns its original link even after deactivation. Every link exposes
`{id,token,url,created_at,deactivated_at,active}` only to its creator.

The HTTP response's share `url` is
`https://t.me/<actual_bot_username>?start=kl_TOKEN`. The existing cached Telegram
notifier resolves the actual bot identity; no Mini App short name is assumed.
The bot's `/start kl_TOKEN` handler sends an inline WebApp launch button to
`<MINI_APP_BASE_URL>/knowledge?_launch=1#import=TOKEN`, preserving a deployment
prefix. Opening this button in Telegram supplies signed initData to the existing
session bootstrap. Registration-required recipients retain the import launch URL
in FSM state and receive the button when registration completes. The bot never
imports facts itself. After authentication the frontend presents confirmation and
POSTs `{token}` to `knowledge/import` using the existing CSRF/idempotency headers.
No GET imports data. The token stays in the WebApp URL fragment, outside server
HTTP access logs/referrers. The HTTP response also includes `app_url` (the relative
in-session fragment route) and `launch_available`. If bot identity is unavailable,
`url` is null and `launch_available` is false: the UI must not offer the plain
HTTPS fallback as an externally working launch link. Active links still offer Deactivate
when launch identity is unavailable; hiding URL/copy controls does not revoke existing links.
This uses the existing bot
notifier/token and HTTPS `MINI_APP_BASE_URL` configuration, not new BotFather setup.
The import response is `{import_id,status:'pending',owner_id,recipient_id,imported_count:0,
skipped_count:0}`. Unknown/deactivated links fail without staging; self-import is rejected.
Direct grants also stage recipient review. GET `knowledge/imports` accepts `cursor` and
`limit` (1–100, default 100), returning `{items,next_cursor}` with newest-first,
owner-private cards. The Pending imports tab loads subsequent pages on demand so older
pending and terminal imports remain reachable. GET `knowledge/imports/{import_id}` groups candidates under
`sections:{new,potential_duplicates,duplicates}`. POST `knowledge/import_decide` accepts
`{import_id,decision:'approve'|'reject',selected_candidate_ids?:string[]}`; approval requires
an explicit list, including an empty list to add none. Identical decisions retry safely;
changed terminal decisions return stale-write. Review snapshots survive source edits and
application restarts and never grant source packet rights. Creator account locks and a locked
link recheck serialize revocation against import. Sorted two-account locks and the
unique `(recipient_id,content_fingerprint)` claim make concurrent imports safe.
Copies retain separate source/owner/recipient provenance rows; sharing grants no
packet entitlement. Deactivation never removes or revokes permanent copies.
The legacy `revoke` operation still rejects revoking permanent copies.

Both Mini Apps use `GET /api/miniapp/training/packets`, which keeps the existing
readable-packet predicate (own unretired uploads and authorized published tournament
versions). It adds regular catalogue-style literal case-insensitive `name`/`author`
filters and inclusive `year_from`, `year_to`, `publication_from`, `publication_to`.
Orders are `id_asc` (legacy default), `name_asc`, `name_desc`, `year_asc`, `year_desc`;
unknown years sort as 0 and UUID breaks ties. `owner_uploads_only=true` intersects
readability with private training scope and uploader=caller before pagination;
this filter is shared by Knowledge and the training lobby. Preserve opaque `next_cursor` values
and reset them on filter/order changes. Legacy UUID cursors remain valid with
`id_asc`. Pages remain at most 25 and use the shared background batch pacer.

Each card retains version `id`, logical `packet_id`, name/year/scope and adds:

- `authors:[{id,name}]`: batched lead/content author attribution. Own private
  uploads include lead, theme and question names from the owner-authorized draft,
  with `id:null`; these names also participate in author filtering but never enter
  public author catalogues.
- `tournaments:[{id,name}]`: only currently readable associations for this user.
- `total_theme_count`, `fresh_theme_count`: existing SI content-adapter freshness,
  including reserved/burnt question/theme identities and user packet blocks.
- `dissected`: this user has a successful/partial completed dissection for this version,
  including a staged review not yet approved.
- `dissected_theme_count`: distinct known fully dissected themes; **null**, not zero,
  if partial/legacy data prevents exact coverage (unless another complete request
  covers all themes). No dissection is known zero.
- `best_buzz_calculated`: durable successful calculation history for this user/version,
  not a buzz score or a guarantee that the prepared cache still exists.

Calculation history and known dissection coverage survive analysis-request/cache
cleanup. Migration backfills surviving successful requests; information purged
before upgrade cannot be reconstructed. Per-user analysis state is never inferred
from another user's shared cache. All metadata loads are page-batched, never
per-card HTTP or SQL fetches. Listing does not disclose/consume exposures or run
analysis. Dissection accepts optional `theme_revision_ids` (omitted = all; explicit empty/foreign
IDs are rejected) and up to 32 owned `tag_ids`. Only selected themes are disclosed and
charged. GET `knowledge/themes?version_id=...` returns metadata-only theme IDs/names and
`quota:{enabled,remaining,reset_at}` without burning content. POST `knowledge/theme_preview`
with `{version_id,theme_revision_id,confirm_exposure}` reveals only that theme after explicit
exposure confirmation, including trusted author, theme commentary, questions and answers.
Existing instructions/comments, quotas and cancellation remain enforced server-side. Dissection identity lookup is exact even
when the request is older than the bounded 100-row history listing.

Execution-profile compatibility, cache isolation and legacy-work handling belong in
[Training AI caching](training-ai.md#analysis-requests-jobs-and-caching).
New statistic snapshots use the producing artifact's model and versions, not the current
application configuration; historical metadata remains unchanged. Best-buzz position
compatibility belongs to the [playback port](training.md#best-buzz-playback-port).
Statistics batches acquire accounts in UUID order, matching collection imports.

## Adapters

The Mini App links `/training` and `/knowledge`. Knowledge supports fact create/edit
(with the independently editable snapshotted `author` field, omitted on manual create
to fall back to the creator nickname), source URLs, tags, delete, tag rename/delete,
search plus a dedicated case-insensitive `author` substring filter, additive tag filtering,
sorting, pagination, and permanent copy sharing. Fact cards never display the internal
source-packet provenance (privacy on imported libraries); the description renders as
regular text. Dissection launches from a packet card into a closable General/Themes
composer window: General carries the selected-theme counter, one optional Additional
instructions field (any commentary or guidance for the analysis, with a short memo;
the two legacy Instruction/Commentary inputs fed one merged model payload, so the
composer now collects a single text and submits it as the request's `instructions`;
the legacy API fields, stored provenance, revision/cache identities and historical
records are preserved without rewriting or merging old data),
auto-assign tag selection (tag ids) with select/deselect all, and the
start action. The tag toggle is hidden when no tags are available and leaves the text
field and theme selection unchanged. Themes lists collapsed theme rows whose
checkboxes are independent of expansion, with select/deselect all, the remaining theme
quota and reset time, and full theme reveal only through the exposure-confirmed
`theme_preview` mutation. Started dissections are durable: closing the window never
cancels them. Completion stages facts for review instead of applying them.
The Knowledge window's **Pending imports** tab lists dissection and incoming
collection imports with type, author, status (working/pending/approved/rejected/failed),
fact count and — for the user's own authorized dissections — the source packet;
collection imports never expose the sender's private provenance. Review opens the
candidate lists in New / Potential duplicates / Duplicates sections (server-side
classification defaults: new and potential selected, exact duplicates deselected), with
per-section select/deselect all, per-fact checkboxes independent of expansion, and
Add selected / Reject controls at the top and bottom; approval refreshes the library
and the pending list. Job polling preserves
form input. Each training card offers Best buzz preparation: the request opens a
confirmation dialog that states how many of the packet's themes the player's quota
can prepare (unlimited, sufficient, or honestly short) and requires an explicit
**Begin preparation**; fresh content is exposure-confirmed inside the dialog, and
no preparation starts merely by opening it. An accepted preparation shows a
"Preparing best buzz…" plaque on that packet card with status until the durable
request reaches a terminal state, which clears the plaque and updates the card's
calculated flag; a failed status query marks the status unknown and retries instead
of claiming completion or leaving a permanently stale preparing plaque. Reopening
the Mini App restores owner-scoped active preparation from the catalogue. The
authoritative backend path suppresses duplicate concurrent preparation of the same
packet by returning the owner's active request (see
[Training AI](training-ai.md#analysis-requests-jobs-and-caching)); independent packets
are unaffected. Dissection start, confirmed theme exposure and confirmed Best buzz
begin give mobile haptic feedback (see the [Mini App guide](mini-app.md)).
HTTP follows existing GET-query and CSRF/idempotency-protected POST-mutation
conventions, including edits and deletion.

**Flashcard practice** opens from the Knowledge window's library tab. A settings
window precedes the initial run and every normal **Practice again**, which
reopens the previous choices and waits for confirmation before collecting cards:
the card count (a positive integer), the side shown first (fact name or
description), and a tag selection. The tag selection uses the user's existing
tag palette (read-only checkboxes, no palette maintenance) with the library's
all-selected-tags semantics: only facts carrying **every** selected tag are
eligible, and it combines with the library scope's own tag filter, search and
author filters. With no tag selected, every fact in the current practice scope
is eligible. Eligibility is applied before sampling across **every** matching
API page, never just the loaded cards; pending or unapproved imports are never
included, an empty matching set is reported as nothing to practice with rather
than widened to unfiltered facts, and tag names removed from the palette or a
failed palette load never silently widen the intended filter (removed tags
stay selected; a failed load says so and keeps saved selections).
The combined, deduplicated practice and library tag selection must contain at
most 32 names, matching the facts API limit. A larger selection stays in the
settings window with an explanation to deselect tags; it is not saved or sent,
and is never truncated to broaden eligibility.
Settings are persisted device-locally in the Mini App's `localStorage`.
Count and side remain device-wide; private tag names are stored separately under
the authenticated player ID returned by the Knowledge route and restored only
for that player. Legacy account-independent tag names are never restored or
migrated, though legacy count and side settings remain usable. Without a player
identity, tag selections work for the open dialog and its restarts but are not
persisted or restored. Unavailable storage never blocks practice; corrupt fields
fall back to defaults. No fact bodies or cloud synchronization are stored. A run
draws the requested number of **distinct** facts at random from
the user's currently accessible saved library facts matching the merged
filters at the moment the button is pressed — following
every page of the capped 25-per-page facts listing through its opaque cursor,
not just the already loaded first page — and shows them one card at a time.
Closing the practice window stops collection before any subsequent page request.
Each card starts concealed showing only the chosen side (a missing description
shows a placeholder, never the opposite side); activating the card reveals the
complete fact through the same detail contract and renderer as a normal
library card expansion (description, author, source links, images, tags,
statistics, read-only notice) without editing controls and without private
packet provenance. Runs shorter than the requested count happen when fewer
facts are available and say so; empty scopes and read failures are reported
honestly instead of leaking either side. Next-card, progress, finish, restart
and close controls manage the run. After finishing, **Quick restart** starts
another run immediately without reopening the settings window, reusing the
last played count, side and tag selection with a fresh random draw (runs may
naturally repeat facts; there is no disjoint-run guarantee) and every card
concealed again. There is no spaced-repetition scheduling,
scoring or AI involvement, and the library's CRUD, filtering, sharing and
import flows are unchanged.

Ordinary library listing/CRUD and dissection tag-limit validation remain outside
this quick-restart/tag-selection feature.

Telegram exposes Knowledge library through the Training keyboard, launching the
knowledge Mini App. When the Mini App is not configured, the keyboard falls back
to the read-only Telegram library with lazy detail callbacks. Training and
knowledge slash commands are no longer registered; editing, tags, sharing,
analysis preparation/status, and entitlements use Mini App controls instead.

Deleting a dissection import requires confirmation.
Exposure prompts use explicit confirmation controls. See [training.md](training.md)
for the keyboard-driven training lobby and settings flow.

## Outstanding requirements and limitations

- Establish supported GotQuestions programmatic access and response/count semantics
  before enabling Mentions. Do not assume an undocumented API or bypass throttling.
  Mentions counts distinct matching question IDs across aliases/pages, retaining
  query-policy version, retrieval time, sample matches and corpus size/date when
  available. Partial/capped counts must not be presented as complete.
- Calibrate a versioned Bingo formula against supplied examples (fact, Mentions,
  Common knowledge estimate and desired score), including ordering, zero knowledge,
  missing corpus counts and small samples. Until then, keep `pending_calibration`;
  unavailable, denied and failed values are not zero.
- Clarify ambiguous dates such as “before 1500 A.C.” without rewriting user input.
  Commercial tiers/billing remain deferred; introductory defaults are above.
- The legacy `KnowledgeService` dissection digest still joins instructions/comment
  with a newline, so distinct arrangements can collide. The current persisted
  `KnowledgeApplication` request path uses JSON-framed fields; no historical identity
  conversion is implied. Legacy identity compatibility remains a follow-up.

The upgrade converts existing active shares into recipient-owned copies and disables
legacy source access. Downgrading retains the copied facts. The deprecated revoke
operation is rejected; legacy `/sharedfacts` lists the recipient's own library.

Tests cover migration upgrade/downgrade, PostgreSQL CRUD/copy independence, bounded
query counts, private isolation/cleanup, staged review and selected approval, Best buzz
conversion, quotas/refunds/recovery, authenticated contracts and browser views.
Live Telegram delivery and a configured-provider smoke test remain deployment checks.
