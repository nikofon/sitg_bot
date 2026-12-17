# Tournament Packet Administration

[Technical index](architecture.md) · [Mini App editor](mini-app.md)

## Source map

| Module | Responsibility |
| --- | --- |
| [packet_import.py](../src/sitg_bot/packet_import.py) | Bounded DOCX/PDF parsing, multi-packet splitting, JSON serialization/parsing |
| [domain/packet.py](../src/sitg_bot/domain/packet.py) | Packet/theme/question values and validation |
| [services/packets.py](../src/sitg_bot/services/packets.py) | Drafts, preview/edit, publication, management and authorization |
| [storage/packets.py](../src/sitg_bot/storage/packets.py) | Logical content, immutable revisions and publication persistence |
| [services/author_exposure.py](../src/sitg_bot/services/author_exposure.py) | Permanent exposure burns for linked authors, packet uploaders, and tournament managers |
| [services/library.py](../src/sitg_bot/services/library.py), [packet_export.py](../src/sitg_bot/packet_export.py) | Library access, exposure, and DOCX export |
| [packet_admin.py](../src/sitg_bot/packet_admin.py) | Trusted local administration CLI |

Start tests with [test_packet.py](../tests/unit/test_packet.py),
[test_packet_changes.py](../tests/unit/test_packet_changes.py), and
[test_packet_management.py](../tests/integration/test_packet_management.py).

## Scope

This document defines how authorized tournament users import, verify, publish, and
modify question packets. A packet must be assigned to at least one tournament but may
be assigned to several. Its logical identity and immutable revisions can therefore be
shared, while use and access are controlled independently by each tournament-packet
assignment. Server packet commands require permission in the relevant tournament. The
standalone local import tool requires an explicit tournament ID.

Initial draft import, Telegram upload, Mini App preview/editing, rejection, publication,
tournament scoping, packet management, corrections, and substitutions are implemented.
Community uploads are opt-in; original-file retention remains [planned work](future-work.md).

## Input formats

JSON has packet fields `name`, `themes`, optional `year`, `lead_author`, `testers`
(a list of names, default empty), and `language` (default `und`). Each theme has `name`, optional `authors` (name list) and `commentary`, and `questions`.
Each question requires integer `value`, `text`, and `answer`; optional fields are `accepted_answers`
(string list), `rejected_answers` (string list of unaccepted answers), `form`, `commentary`,
`source`, and `authors`. Missing or empty question authors inherit all theme authors; explicit
lists replace them. Legacy `author` strings denote one person; `authors` takes precedence. Use
`packet_to_json`/`packet_from_data` in the importer as the serialization contract.
Uploads also accept an array of packet objects. JSON remains supported internally but is
not advertised in the SI Telegram upload prompt; the dormant 7o3x ruleset instead shows a
JSON-only upload/reupload prompt derived from its upload eligibility.

A theme may optionally start with one zero-point question (`"value": 0`), followed by
its usual increasing positive values. DOCX/PDF use `0. [answer form] Question text`.
Zero-point questions play normally but never affect scores or tiebreakers.

The DOCX converter uses Heading 1 for each packet name and Heading 2 for theme names
(including Russian style names), question lines such as `10. [answer form] Question text`,
and fields labeled `Ответ:`, `Зачёт:`, `Незачёт:`, `Комментарий:`, `Источник:`, and
`Автор:`/`Авторы:`/`Author:`/`Authors:`. Separate document authors with commas, semicolons,
or repeated author lines; enter one per line in the editor.
A theme-level commentary line starts with `Комментарий к теме:` (or `Theme commentary:`)
after the theme heading or author line; following plain lines continue it.
Accepted alternatives in `Зачёт:` are comma-separated; `Незачёт:` entries are comma-separated
unaccepted answers; `Источники:` is also supported.

PDF uploads use `pypdf` layout extraction and require selectable text; scanned images need
OCR before upload. Both PDF and DOCX recognize standalone `Бой I`/`Бой 1`, numbered or
spelled-out stage headings (`ПЕРВЫЙ ЭТАП`, `2-й ЭТАП`, `Этап 2`), `ГРАНД-ФИНАЛ`, `ФИНАЛ`,
and `ЗАПАС`. Section names are appended to the source filename without its extension;
Roman fight numbers become decimal, e.g. `Чемпионат Воронежа по СИ 2017. Бой 1`.
Text before the first section and theme indexes before the first theme are ignored.
Plain theme headings include `1. ТЕМА: Название`, `Тема 1. Название`, and `Тема: Название`.
Before a theme's first question, `Комментарий:` also denotes theme commentary.
Wrapped question fields continue across lines and pages. These are structural heuristics;
review the extracted text and correct interpretation errors in the editor.

Convert with `sitg-import-packet packet.pdf packet.json` (DOCX also works). Output is one
JSON object for a single packet or an array for several. The shared byte API is
`packets_from_document_bytes(source, source_filename)`; existing singular DOCX helpers
reject multi-packet input instead of silently discarding packets. Limits include 128 packets
per document, 512 PDF pages, and 8 MiB of extracted text. Uploads retain the existing 4 MiB
file and combined interpreted-content limits. These are separate from per-game SI limits.

### Dormant 7o3x packet backend

`FlatPacket`, `flat_packet_from_data` and `packet_to_json` implement `7o3x.packet.v1`.
JSON intake, drafts, publication/revisions, author/tester exposure and library backend
projections support this content through explicitly injected ruleset/content registries.
The Mini App packet editor and library presentation consume these flat contracts
(see [mini-app](mini-app.md)); library cards add a narrow flat-only `question_count`
projection, and management packet cards expose `content_schema` for reupload prompts.
**7o3x is not activated or selectable:** persistent gameplay and the remaining
browser/Telegram surfaces are separate integration work. The dedicated parser requires an
object of this shape:

```json
{
  "schema": "7o3x.packet.v1",
  "name": "Packet name",
  "questions": [
    {"text": "Question text", "answer": "Primary answer", "authors": ["Author name"]}
  ]
}
```

Packet metadata (`year`, `lead_author`, `language`, `testers`) and all individual SI question
fields except `value` are supported. Question order is array order; there are no themes,
implicit authors inherited from themes, or point values. Explicit `authors` takes precedence
over legacy `author`, and tester slots preserve namesakes. The parser rejects themes, values
(including null), empty names/text/answers, invalid metadata/types and question counts outside
1–4096. `schema` is required. `content_packet_from_data` dispatches the explicit schema;
missing schema remains legacy SI. `packet_data` is the editable/stored projection and
omits flat question values entirely (including null). SI parsing/serialization is unchanged.
JSON uploads can still batch multiple packet objects into independent drafts; batching does
not permit multiple packets in a 7o3x game. Upload eligibility advertises only `.json` for
7o3x and supplies `upload_prompt`; DOCX/PDF intake reports a JSON-only error before any SI
converter runs. No new document parser is implemented.

Flat editor fields use `questions.<zero-based-position>.<field>` instead of theme paths.
Question text, primary/accepted/rejected answers support correction or substitution; other
fields remain correction-only. Reuploads require the same content schema and question count,
retaining logical question identities by position. Saves preserve optimistic versions,
manager authorization, assignment propagation/branching, immutable historical revisions,
author bindings and ordered tester bindings. Flat warnings retain author, form/source,
duplicate and published-similarity checks but never suggest SI theme counts.

`SevenOThreeXContentAdapter` is same-version (`7o3x`, 1), but not in the default registry.
It projects one play unit for the entire ordered packet using real logical/revision IDs.
Any reserved/burnt question for any participant, or any participant's packet block, removes
the entire unit; no fresh subset is returned. The shared global `question` claim namespace,
transactional filtering and cache isolation remain in use. Successful-start burns belong
to execution integration; this backend does not make game creation operational.

Flat library pages have `kind: questions`, `content_schema`, and ordered `questions`, with
`position`, revision `id`, `logical_id` and author IDs; they have no synthetic title or value.
Access/release/confirmation/reservation checks and transactional download queues are shared
with SI. Shared DOCX export numbers flat question positions without inventing point values
or theme headings; export support is not document-import support. Library responses/cards
include ruleset/content context, and question statistics filter the originating ruleset.
The current SI author profile's counts remain SI-only; shared author-link attribution and
exposure enumeration also find flat placements. Full flat profile statistics are not added.
The [ruleset foundation](game-rulesets.md#7o3x-v1-foundation-not-activated) defines the
whole-packet planning and question-identity contract for execution integration.

## Initial import and verification

1. An authorized administrator, tournament manager, or community uploader imports a DOCX, PDF, or JSON
   file in a specific tournament context. Publishing creates tournament assignments using
   each destination's configured access defaults. Automatic library release is disabled by
   default and can be enabled with `packets_released_by_default`.
2. The application parses all packets and saves their drafts in one transaction without
   making them available for games. Each draft has the source filename and checksum.
   Telegram sends a separate preview/edit link and publish/reject controls for each packet.
   A parse failure creates a validation-failed draft; it does not import a partial batch.
   The upload response retains the existing summary for one draft; multiple drafts return
   an ordered `drafts` array of those summaries. The Telegram upload session stays open
   after each file, so one prompt can receive several files, sent one after another or as
   a media group; each file is imported separately into the same tournament until the
   uploader cancels the session.
3. The application validates the draft and presents its complete interpreted content
   back to the uploader and authorized reviewers. The preview includes packet
   metadata, ruleset-specific content structure and ordering, resolved authors, and
   every question's interpreted fields. For SI this includes themes, question values,
   text, accepted answers, form, commentary, and source.
4. Structural errors prevent confirmation. Warnings are displayed but may be accepted
   by an authorized reviewer.
5. If the interpretation is wrong, the uploader or reviewer edits the interpreted draft in the
   ruleset-provided Mini App editor and revalidates it, or rejects it and imports a corrected file.
6. If the interpretation is correct, an authorized reviewer confirms it. The bot
   publishes the complete packet to PostgreSQL in one transaction. Publication does
   not itself make the packet visible or playable; tournament stage and access policy
   determine those rights. It permanently burns every theme and question of the
   published version for the uploader (when one is recorded) and every active
   manager of each destination tournament, so none of them can ever play it.

The preview must represent exactly the content that confirmation would publish. A
confirmation identifies a specific draft, preventing an older command from publishing
a later import.

JSON imports accept optional top-level `year` and `lead_author` fields. The current
DOCX/PDF converter does not infer either field, so converted drafts leave them empty.

The Mini App's packet details list distinct author names found in packet, theme, and question
author fields. Each name can be associated with a registered author or a newly registered author
using the same name, surname, optional second name, and Telegram-link form as tournament settings.
The lead author can also be selected or registered there. Associations preserve the source spelling
in the draft while publication uses the chosen author IDs. Saving adds these authors to the
tournament's author list. A name without an explicit association is treated as the same person as
an existing author whose name matches it exactly except for capitalisation and word order; when
several registered authors match, the earliest by display name, then identifier, wins. To keep a
genuine namesake separate, the uploader explicitly registers a new author and associates the name
with it. Repeated saves reuse the persisted associations. Publication
also adds authors when the draft is published directly from Telegram without an editor save.

Packet testers use separate private identities, not authors. The draft editor API accepts
`tester_bindings` from zero-based tester slot (a decimal string) to tester ID and
returns `associated_testers`. Slots preserve distinct namesakes even when their display
names are identical, in both draft and published editors.
Unassociated names match existing testers using the same case/word-order rules as authors;
explicit registration and association distinguish namesakes. Repeated saves and direct
Telegram publication preserve those bindings. Testers cover every theme and question.
Authorized library reads return tester names separately from theme pages (for a frontend
page zero), and DOCX downloads place `Testers:` before themes. DOCX/PDF input accepts
`Тестировщики:`, `Тестеры:`, or `Testers:` with the same delimiters as authors.

Approved player-to-tester links permanently burn all content of all versions of the tested
logical packets. Later versions, including replacement themes/questions, remain exposed even
if the tester is removed. Late approval covers historical and current versions. Tester
identities have no public profiles, reverse-player projections, or competitive statistics.
Private linked-profile views expose only identity names and tested packet metadata that
the caller can discover through an active tournament assignment.

A draft has an explicit lifecycle:

```text
valid import → awaiting confirmation ┬→ published
                                     └→ rejected
invalid import → validation failed
```

Rejected and failed drafts are never used in games and currently remain in PostgreSQL.
The runtime stores their interpreted content, source filename, and checksum, but not
the original source file. Draft and source-file retention remain future decisions.

## Published content and revisions

Published content is never changed in place. Every confirmed modification creates a
new immutable packet version for future games. A game retains the exact packet and
question revisions with which it started, so an active or historical game cannot
change underneath its players.

The database distinguishes a logical content item from its revisions. At minimum:

```text
logical packet   → packet versions
logical question → question revisions
```

Game rulesets may add versioned logical containers, such as SI themes, without making
those containers mandatory for every packet.

The logical ID determines statistical continuity. The revision ID identifies the exact
text and metadata that were played.

## Corrections

A correction fixes a negligible mistake without materially changing what the question
tests, which answers are substantively correct, or its difficulty. A
typo, punctuation error, or formatting problem is normally a correction.

When an authorized tournament editor confirms a correction:

- the bot creates a new packet version and question revision;
- the logical packet and logical question IDs remain unchanged;
- existing games continue using their pinned revisions;
- future games use the corrected revision;
- all past statistics remain attached to the same logical question, and future results
  continue accumulating with them.

Statistics may still be inspected per revision for auditing, but ordinary question
statistics aggregate all correction revisions under the logical question ID.

Authorship corrections update the logical packet/theme/question's statistical authors, transferring
attribution without rewriting played revisions or result facts. Existing authorship counts use
logical identities, including retained historical content. Each coauthor receives full credit once
per identity. Theme-author corrections transfer inherited question attribution; explicit question
authors remain independent, even when identical to the theme authors. Clearing question authors
restores inheritance.
Legacy document imports that copied theme authors into question fields may need those fields cleared.
All themes containing a linked author's work (and every question in those themes) are permanently
burnt for that player. Changing authorship never removes or resets the former author's burns.

Correction-only saves replace the edited version in every active tournament assignment using it.
The previous version is marked deleted and archived; its underlying rows remain as immutable game
snapshots and statistical evidence. Independently substituted versions are not overwritten.

## Packet reupload

Managers may reupload an assignment's adopted packet to correct bulk parsing errors.
This is always a correction, not a substitution: packet, theme, and question logical
identities are retained by position. The file must contain exactly one packet with the
same theme count and the same question count in each corresponding SI theme; equal overall
question totals alone are insufficient. Flat 7o3x reuploads instead require the same ordered
question count and content schema, without themes or values.

The manager starts reupload from the packet management card, then follows an actor-authorized
Telegram intake link and sends one DOCX, PDF, or JSON file. Intake is bound to a prepared
draft and the exact adopted version. Unlike ordinary upload, the session ends after one
successful file. Invalid files and shape mismatches leave published content untouched and
allow another intake attempt. `/cancel` ends intake; rejection closes the draft, including
one still awaiting its file.

After intake, the ordinary upload preview/editor, metadata, author associations, and
publish/reject controls are reused. All edits are corrections, without per-field
classification. Shape is checked on intake, editor save, and final confirmation. Confirmation
requires the displayed draft revision (`expected_version`) and rechecks manager authority,
assignment activity, and the target's adopted version. Stale controls cannot publish unseen
editor changes or overwrite another correction. Publication atomically uses the same correction
revision writer and shared-assignment propagation as normal corrections, preserving rights,
exposure identities, statistical continuity, and assigned game snapshots.

Prepared drafts use status `uploaded`; their server-owned `_reupload_target` JSON metadata
records tournament, assignment, packet and adopted-version IDs plus the expected packet version
number. It is excluded from editable packet projections and preserved independently of editor
input. No reupload schema migration is required.

## Substitutions

A substitution materially changes a question's meaning, expected knowledge, difficulty,
or set of substantively correct answers, or replaces it completely.

When an authorized tournament editor confirms a substitution:

- the old logical question is replaced in this tournament but retained for history and other tournaments;
- the replacement receives a new logical question ID and its first revision;
- a new packet version places the replacement in the old question's position;
- existing games continue using the old question revision;
- future games use the replacement;
- the old question keeps its accumulated statistics, while the replacement starts with
  no question statistics.

In SI, the packet and its unchanged themes retain their logical identities across
versions. Theme and question claims therefore continue across corrections: substituting
one question does not make an already burnt theme fresh again. Packet statistics can be
reported both across the logical packet and for an exact packet version so material
substitutions remain visible. Other game rulesets define their own optional content
containers, play units, and canonical claims.

Substituting a theme name replaces the entire theme and every question with new logical identities,
fresh statistical histories, and fresh exposure identities. A question-only substitution preserves
the theme identity, so an already burnt theme stays burnt.

Every confirmed correction or substitution save also permanently burns the new version's themes
and questions for the editing actor and every active manager of the editing tournament. Already
burnt identities stay burnt; freshly substituted theme identities are burnt with the save.

A save containing any substitution changes only the current tournament assignment. The old version
is inaccessible through that assignment, but other tournaments keep their existing version and
rights; managers of those tournaments receive a notification naming the manager who substituted it.
The old version is archived when no active assignment still adopts it. Assignments that previously
followed the latest version are pinned before branching so substitutions cannot spread implicitly.

## Modification workflow

Managers can use **Add existing packet** in Tournament management to look up a packet
by its displayed logical ID, review its metadata, and confirm or cancel. Lookup requires
an active assignment in another tournament they manage. If managed tournaments use
different versions, lookup selects the newest published version among those assignments.
Confirmation rechecks both roles, version, and destination ruleset compatibility; duplicate
active assignments are rejected. New assignments use destination access defaults and burn
the content for its managers. Re-adding a retired assignment preserves its access settings.

1. A tournament manager selects Modify on a packet card in Tournament management.
2. The upload-style editor displays the assignment's adopted version with every field locked.
3. A green pencil enables a field as a correction. Theme names and question text/answer fields
   also offer a red substitution arrow; theme commentary is correction-only. Author fields
   resolve registered identities independently.
4. Save changes verifies that every enabled field changed and every change was classified,
   validates the result in each affected tournament, and publishes in one transaction.
5. A concurrent edit or deleted assignment rejects the stale save. Managers reload and review
   the current version before trying again.

Each save retains a confirmed draft, the previous-version link, actor, timestamp, overall change
type, and the per-field change classification in the immutable version's change-reason record.
Assignment-wide and per-player rights stay on the same assignment; library release transfers to
the new version. Assembling lobbies lose readiness and revalidate their selections; assigned games
continue with their snapshots.

Delete retires only the current tournament assignment, preventing discovery, play, and library
access there without changing results or statistics. Release opens the adopted version's global
library gate. The read decision requires both this gate and tournament-scoped read eligibility;
the library reader enforces both gates before returning content or queuing a download.

## Validation rules

Every packet has at least one question and declares or can be validated against a
compatible game-ruleset content schema. Assignment to a tournament is rejected when
the packet is incompatible with that tournament's selected game ruleset or configured
parameters.

### Current SI validation

The current importer implements the SI content schema. SI domain and ruleset validation
require:

- a non-empty packet name and at least one theme;
- non-empty theme names;
- one ordered question at each value in the tournament's effective `question_values`;
- non-empty question text and primary answer;
- a four-digit creation year when a year is supplied.

The non-blocking warnings cover a
missing lead author, missing theme or resolved question author, theme counts outside
the recommended 8–12 range, duplicate normalized question text, and missing question
form or source. Draft creation also compares question texts and answers — never
metadata — against published packets: when at least 90% of a draft's distinct
questions match one packet, a warning names that packet's name, packet ID, and the
tournaments actively using it, and suggests rejecting the draft and assigning the
existing packet by packet ID instead. The Telegram upload flow delivers that similarity
warning as a dedicated follow-up message with an attention emoji rather than inside the
draft's warning list, so it is not lost among structural warnings. All author fields are
optional and a draft with warnings may be published; nothing is rejected automatically.

An upload interpreted as having no themes at all stores the failed draft and flags the
returned summary with `themes_missing`; the Telegram upload reply then adds a dedicated
warning that links an LLM prompt for correcting the source file's formatting.

`packet_versions.content_schema` distinguishes immutable SI and flat versions, with the safe
legacy default `si.packet.v1`. `flat_packet_questions` places existing question revisions by
positive position (primary key: version/position; unique version/revision). It adds neither
a new question format nor optional SI themes/values. Writers and projections reject repeated
logical questions. Shared logical questions/coauthors preserve attribution and historical
exposure across corrections; substitutions create new logical questions. A flat question's
linked authors burn that question, while packet leads, uploaders, managers and historical
testers protect the entire flat packet; removing credits/roles/tester membership never
clears permanent burns.

SI values are stored on packet question placements. Import validates those values against
the creation tournament's current SI parameters; selection and assignment validate the
pinned packet version again in the applicable tournament context.

## Persistence implications

The implemented initial-publication model stores:

- packet-import drafts and their status;
- the creation tournament and intended assignments on every packet draft;
- explicit tournament-packet assignments and their lifecycle;
- logical packets and immutable packet versions;
- optional packet-version creation year and lead-author reference, plus a BCP 47-style
  language tag (`und` when omitted);
- manager-controlled packet-version library-release time;
- logical questions and immutable question revisions;
- the packet content schema and compatible game-ruleset versions;
- the source file name, checksum, uploader, and confirmation timestamps;
- the packet version pinned to each game and question revision pinned to each round;
- assignment-wide member rights and per-player packet entitlement grants/revocations;
- assignment-wide library viewing rules, independent of playability.

Correction and substitution saves also store field classifications, publishing actor, previous
version, and logical statistical attribution. They enforce assignment-version concurrency checks.

The parsed packet content is stored in PostgreSQL. The original DOCX is an import
artifact, not the runtime source of truth; whether it is archived separately and for
how long is a retention decision.

## Community uploads

Managers enable **Community packet uploads** (`member_uploads`, default `false`) in tournament
settings. Active participants use **Other... → Upload packet** in the tournament's player menu.
The button remains available when uploads are disabled and explains that uploading is unavailable.
The prompt warns that only tournament managers can modify or delete packets after publication.

Community uploaders use the same validation, preview, author association, draft editing,
publish/reject controls, and file limits as managers, restricted to their own drafts and one
tournament. Permission is rechecked for each operation; disabling the policy or removing active
membership blocks further work on existing drafts, which managers can still review.

Publication applies the destination's current access defaults, library release default, and
library viewing rule, and permanently burns content for the uploader and managers. Uploading
grants no published-content editing, deletion, release, or library access rights. Published
draft preview links cannot bypass the library's access rules.

## Visibility and authorization

Packet assignment, discoverability, selection eligibility, question-content access,
and editorial access are separate states. Every list, preview, download, assignment,
and modification operation enforces the relevant tournament entitlement. Access
through one tournament does not carry into another tournament using the same packet.
Enrollment alone grants none of these rights implicitly. A game may pin an authorized
packet revision without granting every tournament member access to that revision's
questions.

Tournament-scoped packet rights and their current composition are defined in
[tournaments.md](tournaments.md).

Assigning an already-published packet to a tournament burns the adopted version (or the
packet's latest published version) for that tournament's active managers. Granting a
tournament manager role retroactively burns every version currently assigned to that
tournament for the new manager, including on re-grant after revocation. Burns are
permanent; removing the role or the assignment never resets them.
