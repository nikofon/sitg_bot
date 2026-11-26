# Anki interchange

[Knowledge integration](training-knowledge-integration.md) · [Training AI](training-ai.md) ·
[Mini App](mini-app.md) · [Database operations](database-operations.md)

SITGBot imports/exports deck packages (`.apkg`), without an Anki server, plugin or
application-provider change. The existing Mini App Knowledge window includes localized
Anki staging/export controls and optional AI tagging in Pending imports. Combined final
integration/acceptance remains separate; these controls are not a deployment claim.

## Formats and limits

Import reads ZIP `collection.anki2` or `collection.anki21` containing SQLite schema 11.
When both exist, `collection.anki21` wins: older-compatible Anki exports can include a
dummy `collection.anki2`. The legacy `media` manifest is a JSON object mapping numeric
ZIP entry names to filenames; an absent manifest means no media. ZIP entries are read,
never extracted; HTML/scripts/templates are not executed and remote content is not fetched.
SQLite must contain concrete `notes`/`col` tables, schema 11 and valid model metadata;
reads are query-only, bounded to 2,001 rows with a SQLite instruction budget.

- Upload: at most 4 MiB decoded (5,592,408 base64 characters); existing HTTP limit 6 MiB.
- Import: at most 2,000 notes total, including invalid/unknown-model notes; collection
  at most 64 MiB, media manifest at most 4 MiB. Invalid notes are skipped with counts;
  exceeding the package/note/collection bounds rejects the entire import.
- Images: PNG/JPEG/WebP headers/dimensions validated by the existing image service,
  at most 2 MiB each, eight distinct attachments per fact, 32 MiB total imported media.
  Missing, corrupt, unsupported and oversized media are skipped and reported.
- Export: nonempty owner library, at most 10,000 non-deleted facts, 32 MiB total
  referenced media and 32 MiB ZIP output. Larger exports fail, not silently truncate.
  The export limit intentionally exceeds the import limit; large exports may need
  splitting in Anki before reimporting into SITGBot.

`collection.anki21b` (modern compressed/protobuf packages) is explicitly rejected,
even when accompanied by a dummy legacy database. Re-export with **support older Anki
versions**. Full-collection backups (`.colpkg`) are not a supported workflow. Scheduling,
review history, note templates/deck structure, audio, SVG and cloze behavior are not
imported. Cloze markup remains literal text; sound markers are stripped and counted.

## Mapping and review

Export creates schema-11 Legacy1 `collection.anki2` plus the legacy media manifest:
one `SITG Fact` notetype (`Front`/`Back`), one card per fact, and a
`SITG Knowledge Library` deck. Titles/descriptions are HTML-escaped; descriptions retain
line breaks, with source links, images and author appended. GUIDs derive from fact IDs;
modification times are current at export. Tag names containing spaces replace spaces
with underscores for Anki (this is lossy and can collapse distinct names). Saved-copy
images remain exportable even when uploaded by their original sender. No packet-private
provenance, statistic snapshots or scheduling enters the package.

Import uses field 0 as title (1–200 characters) and field 1 as description; additional
fields append `FieldName: value` lines (fallback `Field N`). HTML becomes plain text,
entities decode and block boundaries become newlines; description must be 1–4,000
characters. Anchors become up to 16 bounded HTTP(S) source links. Anki tags normalize
to up to 32 names (64 characters each). Invalid notes and dropped links/tags/media/audio
are reported, not silently truncated. Repeated deck images reuse owner-scoped immutable
content identities, preserving repeated-import deduplication.

Import stages an owner-private pending review, not saved facts. Existing review sections
classify new/potential duplicate/exact duplicate content. Only explicit candidate IDs are
approved. Permanent fingerprint claims prevent overwriting/resurrecting previously imported
content; decisions retry identically and conflicting terminal decisions fail. Approval
rechecks the import switch/quota under the account lock. Added facts have origin `anki`;
plain note tags can create owner tags, except intentionally deleted default tags are not
reseeded. No source packet rights are granted.

## Mini App workflow

In **Knowledge → Library → Anki import / export**, select a `.apkg` file and explicitly
stage it. The picker shows its size and enforces the 4 MiB limit before reading; the server
also enforces note/archive bounds. The result distinguishes skipped notes from skipped
media/audio/links/tags. Review the staged **Anki import** in **Pending imports** using the
existing new/potential duplicate/duplicate sections and selected approval/rejection controls.
No upload starts AI or approves facts. Ordinary approval is independent of AI availability,
including disabled/unconfigured AI and NO AI accounts.

The review offers a separate **Suggest tags with AI (optional)** action, describes the
one-run quota and current palette, and shows suggestions separately from original note tags.
Active and terminal status is durable: reopening observes it without starting another run.
Active work polls the existing training analysis reconciler, then refreshes only suggestions
and status, preserving candidate selection and expanded rows. Cancel uses the existing
cancellation/refund endpoint. Closing, changing tabs or navigating stops observation, not the
durable job. Stable localized errors never include model error text or imported markup.

Download uses an authenticated binary GET (session refresh included), a fixed `.apkg`
filename and a temporary object URL, revoked after browser handoff or navigation. It does
not navigate to an untrusted response URL/filename. Selected files and library filters stay
in place while switching Knowledge tabs; pending file reads are aborted on navigation.

The existing **Management → AI functionality** tab saves all import/tagging fields with
`expected_version`. Explicit Unlimited stays distinct from integer zero. Save/reset update
metadata without overwriting unsaved drafts; stale writes retain the reload prompt. Plain
import units are newly approved facts per selected UTC window, AI tagging units are runs,
and the UI explicitly warns that AI reset does not reset the plain-import counter.

## HTTP/API

All operations require the existing authenticated Mini App exact-origin session boundary.
POSTs require CSRF and idempotency headers. Responses are direct data, not gateway envelopes.

| Endpoint | Contract |
| --- | --- |
| `POST /api/miniapp/knowledge/anki_import` | `{source_base64,filename?}` → `{import_id,status:"pending",imported_count:0,skipped_count,skipped_details:[{reason,count}]}`. Filename is optional/ignored by the parser. Gateway replays the original response for the same idempotency key. |
| `GET /api/miniapp/knowledge/anki_export` | Binary `.apkg`, `application/octet-stream`, attachment filename `sitg-knowledge-library.apkg`, `no-store`, `nosniff`. |
| `POST /api/miniapp/knowledge/anki_classify` | `{import_id}` → existing analysis request view plus `import_id`. |
| Existing `knowledge/imports`, `knowledge/imports/{id}`, `knowledge/import_decide` | Cards include `type:"anki"`; detail adds `ai_classification:null\|{request_id,status,error}` and candidate `suggested_tag_names`. Explicit selected approval/rejection is unchanged. |
| `GET /api/miniapp/training/analysis?request_id=...` | Existing owner-scoped analysis polling with stale-job/lease reconciliation. Poll while classification is queued/running, then reload review detail. Pending-import detail alone is not a stale-job reconciler. |
| `POST /api/miniapp/knowledge/cancel` | Existing analysis cancellation body `{request_id}`; refund semantics unchanged. |

`skipped_count` counts skipped notes, not skipped attachments. `skipped_details` can include
`invalid_notes`, `unknown_model_notes`, `links`, `tags`, `media`, `images`, `audio`.
Unsupported formats/schema use `feature_disabled` + `error.anki_unsupported`; malformed or
oversized packages use `validation_failed` + `error.anki_invalid_package`. Import-switch
and AI admission failures retain existing `feature_disabled`, `quota_exceeded` and
`queued_cap_exceeded` error families. Classification detail errors are the stable generic
`classification_failed`, never raw provider or imported text. Localized strings are UI work.

## Optional AI and administration

Plain import and selected approval make zero provider calls and work without configured,
enabled or allowed AI, including NO AI accounts. Tag classification is a separate explicit
request on a pending owner Anki review, using only the current initialized owner palette
(1–200 names). It never creates tags. Unknown/repeated tags, duplicate/unknown candidates
and excessive tag counts are rejected server-side; omitted candidate assignments mean no
suggestion. Suggestions are separate from original note tags and re-filter against the
current palette on read/approval; deleting a tag cannot resurrect it through the model.

Classification uses private durable `training.analysis` artifacts, at most 40 candidates
or 12,000 title/description characters per provider call, at most 32 calls. Large imports
can therefore exceed classification bounds while remaining valid plain imports. Calls run
outside transactions, completed batches checkpoint, stale writes are lease-fenced, and
failure/cancellation refunds the reserved unit. An active run is reused without a second
reservation; a succeeded run with the same candidate digest/palette is reused too. Failed
or cancelled work can be explicitly retried with a fresh identity; no bounded-history
counter is used. A changed palette after success permits a new charged run.

Existing administrator AI settings require these additional editable fields:
`anki_import_enabled`, `anki_import_limit`, `anki_tagging_enabled`, plus `anki_tagging` in
both `free`/`premium` quota objects. All editable fields are required on POST alongside
`expected_version`. Limits are integers 0–2147483647 or explicit null (unlimited).

Plain imports default enabled, with 1,000 newly approved facts per player/day. The limit
applies to all tiers; zero blocks additions. Selected duplicates, rejected imports and
terminal retries cost nothing. Soft deletion does not restore capacity. The plain counter
uses saved Anki-origin fact creation times within the managed UTC hour/day/week; changing
the limit/window changes subsequent approval checks. **Manual AI quota reset does not
reset this non-AI fact counter.** AI classification uses the separate
`anki_tag_classification` entitlement feature, one unit/run, NO AI denies it, and existing
AI generation resets/tier policies/refunds apply. Existing managed policy locking and
administrator-only authorization are retained; provider/model/credentials remain server-only.

## Migration and verification limits

Apply `0033_anki_interop` after `0032_play_history_revision_index`: it extends review/kind
checks and adds the disabled classification feature to existing policies without changing
other feature settings. Fresh initialization retains existing configured-provider default
semantics. ORM check names match migration names. Downgrade refuses active classification
requests (cancel/refund them first, with workers stopped); it removes staged Anki reviews
and classification records, but preserves saved facts/images and usage ledgers. Downgrading
past 0032 crosses its existing concurrent-index autocommit boundary and is not all-or-nothing.

Automated backend evidence is codec/schema tests, independently constructed legacy fixtures,
fake-provider transport tests and disposable-PostgreSQL behavior/migration tests. Frontend
Vitest/jsdom tests cover authenticated payloads/binary handling, bounded staging/loss reports,
plain-vs-opt-in AI flow, selected review/suggestions, durable statuses, cancellation, polling
cleanup, download URL lifetime and complete admin saves/draft preservation. Run the existing
`npm run typecheck`, `npm test`, and `npm run build` commands from `web/`; mock-backed UI
tests are not actual external-client, paid-provider or deployed-browser acceptance.
There has been **no real Anki desktop/mobile import**, modern-package support,
paid-provider quality/strict-schema acceptance, browser UI acceptance, live Telegram run
or deployment. Source-schema conformance is not a guarantee of acceptance by every Anki
client/version. The existing separate provider/dissection decision is not resolved here.
