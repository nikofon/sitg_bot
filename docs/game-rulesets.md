# Game Rulesets and Execution

This document defines the implemented ruleset boundary and the initial **SI** game
ruleset. Tournament structure and game rules are separate concerns: a tournament type
defines organization such as Ladder or Classic, while its selected game ruleset
defines how individual games are played.

Universal assignment, versioning, claim-lifecycle, and tournament-ordering invariants are
defined in [data-rules.md](data-rules.md). This document owns ruleset-specific behavior.

## Source map

| Module | Responsibility |
| --- | --- |
| [domain/game_rulesets.py](../src/sitg_bot/domain/game_rulesets.py) | Registry, common planning/validation contract, SI implementation |
| [domain/game_settings.py](../src/sitg_bot/domain/game_settings.py) | SI settings, limits and defaults |
| [domain/game.py](../src/sitg_bot/domain/game.py), [game_deadlines.py](../src/sitg_bot/domain/game_deadlines.py) | Domain gameplay state and deadline rules |
| [domain/answers.py](../src/sitg_bot/domain/answers.py), [appeals.py](../src/sitg_bot/domain/appeals.py) | Answer judgment and appeal decisions |
| [services/persistent_game.py](../src/sitg_bot/services/persistent_game.py) | Transactional execution, locks, snapshots, events, appeals and settlement |
| [services/ruleset_content.py](../src/sitg_bot/services/ruleset_content.py) | Database content adapter used during planning |

See the [technical index](architecture.md) for adapters and
[ratings/statistics](data-and-statistics.md) for rating calculations. Start validation with
[test_game_rulesets.py](../tests/unit/test_game_rulesets.py),
[test_answers.py](../tests/unit/test_answers.py), [test_appeals.py](../tests/unit/test_appeals.py),
and PostgreSQL [gameplay integration](../tests/integration/test_telegram_gameplay_integration.py).

## Persistent execution

Both assignment entry points use `PersistentGameService._materialize_plan` to pin ordered
rounds and their packet-version/position provenance. SI additionally materializes game themes;
flat 7o3x questions have no theme or value. Participant state remains shared. Commands lock the game row, validate the actor/current phase, apply domain decisions,
and commit state, score facts, and ordered events together. `Transition` returns the resulting
snapshot and events; adapters render them rather than advance their own game state.

`recover` reconstructs the current snapshot from persisted execution rows. `progress_due`
advances stored deadlines; the server's durable scheduler resumes work after restart. Keep
join, answer, reveal, pause, appeal, and settlement timing persisted. Delivery delay must not
silently choose a different question or appeal target.

Ordinary game status progresses from `lobby` through `active`, `completed`, and `finalized`.
Join failure and cancellation before disclosure release reservations without rating. Abandonment
after disclosure preserves earned facts and permanent exposure. A game also terminates when
no active or reconnectable players and no active observers remain; temporary abandonment alone
does not meet that condition. See [data rules](data-rules.md) for exact join/pause deadlines.

### Paused-game inactivity completion

An active game left paused for seven days without meaningful game activity completes
normally with the scores actually earned. The persisted `pause_inactivity_deadline` starts
a full window on every actual manual or appeal pause. Accepted appeal selection, voting,
escalation choices/commentary and manager decisions, explicit participant score requests,
player departures, and new accepted in-game chat/whispers (including media and observers)
refresh it while paused. Rejected/duplicate actions, repeated pause requests, background
ticks, presence/reconnect, projection reads and delivery retries do not refresh it.
Resume invalidates it; a later pause starts a new full window.

The existing durable deadline scheduler rechecks active/paused state and the current deadline
under the game lock. Closure rejects unresolved appeals without score corrections, clears
selection/timer obligations, releases only reserved exposure, and runs normal completion,
ranking and rating settlement. Completed question history and burnt exposure remain intact;
there is no inactivity penalty or abandonment status. Participants receive a localized
inactivity notice followed by the usual results (including deferred rating updates).

Like the existing join and finished-game timeouts, the duration is a server-side constant:
`PAUSED_GAME_INACTIVITY_TIMEOUT` in `domain/game_deadlines.py` (default seven days).
Changing it affects new/refreshed windows, not deadlines already persisted. Migration
`0022_paused_game_inactivity` conservatively gives already-paused active games a full week
from migration time, because historic `last_activity_at` includes background work. This is
independent of the existing five-minute disconnected-player pause abandonment rule.

## Common game-host contract

The implemented boundary combines a ruleset contract with a same-version content adapter. It
covers parameter parsing, stored-content projection, content and lobby validation, play-unit
and claim planning, seeded immutable assignment, answer judgment, scoring, and ranking.
The stored plan and round provenance are ruleset-neutral. The shared persisted countdown,
reveal, buzz, answer, pause, recovery and appeal flow supports SI and 7o3x v1 through
ruleset-owned parameters, judgment and ranking. Both rulesets are registered in the single
composition owner `registries.py`; SI Classic remains unavailable for 7o3x.

All supported rulesets share these properties:

- games use one or more packets assigned to their tournament;
- packets contain questions, but need not organize them into themes;
- a game has one or more players, subject to platform and ruleset limits;
- the bot presents some form of question and players submit some form of answer;
- the game maintains scores and has a competitive element, including for a solo game
  where the ruleset may define a target or another basis for competition;
- games pin the exact game-ruleset version, effective parameters, packet versions, and
  question revisions used for play;
- gameplay decisions and results remain reconstructible and auditable after restart.

A ruleset supplies its own content schema, play units and canonical exposure claims,
progression state, answer and judgment model, scoring formula, ranking method, events,
and settings schema. Future rulesets may therefore omit themes, buzzing, fixed question
values, or other SI concepts.

Managers select a game ruleset when creating a tournament and configure the parameters
that ruleset exposes. The tournament type may restrict compatible game rulesets or
parameter ranges. Managers also decide which configurable parameters lobby players
may override. An assigned game stores the effective parameter snapshot so subsequent
manager changes cannot alter it.

Tournament type and ruleset can change during setup and become immutable at setup
finalization. Assigned games always keep their original version and parameters.

## 7o3x v1 backend (Ladder-only, activated)

`domain/seven_o_three_x.py`, `domain/seven_o_three_x_settings.py` and the shared persistent
host implement **Ladder-only** planning and execution. Classic combinations are
rejected, not assigned SI standings semantics. `registries.py` is the single composition
owner of `DEFAULT_RULESETS` and `DEFAULT_CONTENT_ADAPTERS` and registers both shipped
rulesets, so every default-constructed consumer (server services, gateway, Telegram game
delivery, packet blocks/library, notification reconciliation, console dispatch) resolves
7o3x. Migration `0025_register_7o3x_descriptors` registers the matching database
descriptors: active `7o3x` version 1 (display name exactly `7o3x`) and Ladder type version 2
declaring `["si", "7o3x"]` compatibility; Classic stays SI-only. Registry wiring and
descriptor registration ship together; running deployment/migration execution against
production databases is separate authority. The [packet backend](packet-administration.md#7o3x-packet-backend)
and execution tests additionally cover explicit same-version registry injection.

- Identity is `7o3x`, version `1`; content schema is `7o3x.packet.v1`.
- `FlatPacket` holds ordered `questions`, without themes or question values. The shared
  `Question` fields and answer-matching logic are reused; `value=None` is internal only
  and is omitted from flat JSON. SI still requires integer values and retains its JSON shape.
- `SevenOThreeXSettings` exposes `correct_target=7`, `incorrect_target=3`, shared ready/message,
  reveal, buzz, answer and between-question timings, pause permission and player limits.
  The existing 12-player hard cap and shared setting validation apply. Targets are positive
  integers, independent of packet length. Player defaults remain four; policy controls
  defaults/overrides, and tournament types can narrow capacity. SI-specific parameters are absent.
- `packet_play_unit` projects one **complete packet** with ordered pinned question revisions
  and canonical `question` claims using logical question IDs. `fresh_packet_unit` returns
  that entire unit or none if any participant's reservation/burn conflicts, or the packet is
  blocked. `SevenOThreeXContentAdapter` supplies this projection from ordered immutable
  `flat_packet_questions` placements, reusing transactional global claims, block filtering
  and database-scoped caches. It never returns a fresh subset.
- `prepare_assignment` requires exactly one selected packet and one compatible whole-packet
  unit. It retains every question in placement order, independent of seed, snapshots all
  parameters, and defensively freezes its plan mappings. Initial state contains `phase=lobby`,
  zero-based `next_question=0` and `exposure_boundary=successful_start`. Execution must burn
  every planned question for participants and consenting observers in the successful lobby
  start/assignment transaction, not at an SI theme-list announcement. Both start paths implement
  this atomically; rollback burns nothing. Later cancellation, failed joins or observer departure
  never release those burns. Observers admitted after assignment burn immediately after consent.
  SI's theme-list disclosure and pre-disclosure release behavior remain unchanged.
- `AnswerCounts` holds correct/incorrect counters and ordinary threshold classification.
  The descending `ranking_key` puts winners first by persisted winning-answer event order;
  all others compare correct descending then mistakes ascending. Equal keys are actual ties.
  The host persists correct/incorrect counters, outcome (`won`, `lost`, or null), and the
  effective winning answer's immutable game-event sequence. Finished competitors remain ordinary
  participants: only future buzz eligibility changes, not audience presence, appeal rights,
  electorate membership, results or rating participation. Reconnection does not clear outcomes.

When every actual game player (including disconnected competitors, excluding observers/Chairs)
has a competitive won/lost outcome, **Bananza** activates automatically. It is a persisted,
one-way continuation phase, not another tournament setting. All active, joined players regain
buzz eligibility, subject to the normal once-per-question, reveal, pause and accepted-buzz
rules. Remaining packet questions continue with ordinary deadlines; competitive terminal
outcomes alone never end the packet. A localized notice explains that everyone can keep
playing without affecting the final results.

Bananza attempts retain judgments, content history and exposure, but persist
`competitive=false` and zero official ledger deltas. Official counters, winner order, results
and ratings exclude them permanently. Appeals still recalculate competitive answer facts
without replay, even after activation; this may change official outcomes but never unsets
Bananza or promotes a later practice answer into competition. Practice-answer appeals can
correct/neutralize practice history without changing official results. Migration
`0026_bananza_continuation` adds `games.bananza` (historical default false) and
`answer_attempts.competitive` (historical default true). Reads never activate continuation or
reopen finished historical games.

Every selected question uses ordinary reveal and close deadlines, even when nobody can buzz.
There are no theme/value announcements or synthetic SI points. After countdown, `message_delay`
precedes the first question; each question then emits its ordered number header and waits
another `message_delay` before revealing the text. A zero delay puts the header and first reveal
in the same transition. Live Telegram receipts anchor the header and reveal delays, the buzz
window after the full reveal, and the answer window after the buzzer's prompt.
`between_questions_delay` gives players time to appeal after the answer is delivered,
including on the final question.

Approved appeals recalculate effective counters, status and winning order from corrected
chronological answer facts (`recalculate_answers`), without replay or hypothetical answers.
The first effective threshold crossing determines terminal status; later actual facts still
count. This also handles corrected histories whose totals reach both targets without guessing
from totals alone. Accepting an incorrect answer retains earlier wrong attempts and explicitly
neutralizes later attempts on that question: neutralized answers count neither way. Original
attempts and original judgments remain, with append-only corrective ledger/event facts.
Current-question eligibility is restored or removed only for active, joined, unattempted
participants; an already accepted buzz remains its original in-flight opportunity.

Migration `0024_flat_game_execution` follows `0023_flat_packet_content`, backfills SI round
provenance and historical accepted-incorrect neutralizations, and preserves SI scalar columns
and defaults. Counter deltas on `score_ledger` are authoritative flat score facts; its legacy
scalar delta remains zero for flat answers. Participant and result rows carry both counters,
outcome and winning order. Result/rating context is the pinned game's ruleset; global ratings
remain keyed by ruleset. Library aggregates exclude neutralized attempts.
`0025_register_7o3x_descriptors` then registers the active descriptors above. It owns
exactly two canonical rows, identified by deterministic ids plus their full expected
contract: absent rows are inserted, exactly matching rows make re-runs idempotent and
reactivate a legitimately retired canonical row, and any non-owned or divergent collision
refuses the upgrade atomically instead of normalizing foreign data. Downgrade deletes only
unpinned positively identified canonical rows and retires (never rewrites) pinned ones.

Backend projections for later surfaces:
- `GameSnapshot.settings` is the actual ruleset parameter type, not an SI fallback.
- Flat participant/scoreboard/finalized `score` is `{correct, incorrect}`; counters, `outcome`
  and `winning_order` are also explicit. SI scores remain scalar.
- `QuestionSnapshot.value` is null for flat content; pinned `question_revision_id`,
  `source_packet_version_id` and `source_position` identify the question path.
- Flat start emits `game_started` then `question_started` (round/sequence), reusing shared
  token, buzz, judgment and close events. No SI theme or cost events are emitted. A positive
  `message_delay` makes `question_started` its own transition before the reveal events.
- Flat `answer_judged` supplies `count_delta` instead of `score_delta` and its `competitive`
  scope. Competitive attempts are followed by `answer_counts_updated`; practice attempts have
  zero deltas and no competitive-counter update. A changed-score question emits one immutable
  `scoreboard` (`reason=question_completed`) immediately after `question_completed`, including
  actual correct/incorrect counters, even though its SI scalar delta is zero. Unchanged questions
  (including practice-only questions) emit no automatic scoreboard. Appeal corrections include
  counter deltas and explicit neutralization; attempt snapshots expose `neutralized` and
  `competitive`, and game snapshots expose `bananza`. Finalized events include ruleset key/version.

This backend is not user-facing activation or flat Telegram-delivery acceptance. Consumers
must render counter pairs/terminal spectators and handle the flat events before registration.

## SI ruleset

**SI** is the name of the currently implemented style of game flow. The existing
implementation is only the first game ruleset, not the permanent shape of the game
host.

### Content structure and progression

An SI packet contains ordered themes. Every theme contains one ordered question for
each configured entry in `question_values`. All themes in the same game use the same
ordered positive values. A theme may additionally start with one question whose `value`
is `0`. It follows normal gameplay, including timeouts and appeals, but always changes
the score by zero, regardless of tournament/lobby scoring settings or `minus_multiplier`.
It contributes to no game or tournament tiebreaker.

SI play follows this flow:

1. Assigned players join and a configurable pre-start countdown runs.
2. The selected theme list is announced. Disclosing a logical theme permanently marks
   it exposed for every participant.
3. The host announces each theme and its author, when present.
4. Before each question, the host announces its configured value and reveals the text
   in readable, character-budgeted tokens. Players may buzz during reveal; the normal
   buzz countdown starts after full reveal.
5. The accepted buzzer sees the answer form and receives an answer deadline. An
   incorrect answer or timeout applies the configured negative score and reopens
   buzzing to eligible players. A player cannot attempt the same question twice.
6. The answer and commentary are revealed when the question closes. The host announces
   theme completion and scores after the theme's final question.
7. After the final theme, the host calculates places and results. Appeals may delay
   final settlement under the tournament's snapshotted policies.

Live Telegram delivery confirms each question reveal before the host schedules the
next chunk. The shared buzz window follows the last active player's full reveal;
the answer window follows delivery of the accepted buzzer's prompt. Receipts survive
restarts and retries do not restart a window. Observers and terminal delivery failures
do not block progression. Games without a live Telegram adapter retain server-driven timing.

SI uses a logical theme as its play unit and claims both that theme and every logical
question it contains. A player cannot play a unit that overlaps a reserved or burnt
claim across their complete bot history. Corrections, packet revisions, and assignment
through a different tournament do not make preserved logical identities fresh again.

Announcing the initial theme list is SI's disclosure boundary. It burns the selected
logical-theme and logical-question claims for every participant. Cancellation before that
announcement releases them. A packet can be reused only when enough themes have no claim
conflict for any participant.

### SI abandonment, appeals, and ranking

Automated answer judgment compares normalized text against the primary and accepted answers:
Unicode NFKC normalization, case folding, accent removal (preserving Russian `й` and `ё`),
punctuation-to-space replacement, and collapsed whitespace. Text in balanced parentheses
or square brackets is optional, including nested groups. Accepted answers allow one
insertion, deletion, or substitution per four normalized expected characters, capped at
three edits. Both texts must have at least five characters for fuzzy matching, and digit
sequences must match exactly. Thus `центл Памптду` matches `Центр Помпиду`. When an accepted
answer's letters are all Latin, Russian letters in the submission are transliterated before
comparison; reverse transliteration is not applied. Appeals handle disputed judgments.
A question's unaccepted answers (`rejected_answers`, labeled `Незачёт`) are checked first
using exact normalized matching, without fuzziness or transliteration: a matching submission
is incorrect even when it also matches an accepted answer.

If a participant abandons while their answer is pending, SI records an answer timeout. A
participant who leaves during another player's question becomes ineligible for the remaining
attempts on that question until reconnection.

SI finalization waits until all questions and their appeal windows are complete and every
escalated appeal has a decision. Appeal corrections use the snapshotted question value and
`minus_multiplier`:

```text
incorrect → correct correction = value × (1 + minus_multiplier)
correct → incorrect correction = -(value × (1 + minus_multiplier))
```

Overturning a correct answer does not award hypothetical points or replay the question for
other players. When an incorrect answer is accepted, earlier incorrect attempts keep their
penalties, the appealed attempt receives the correct-answer score, and later attempts on that
question are neutralized.

After a rejected appeal, another eligible answer on the same question may be appealed
while its appeal window remains open, including during a pause. Each answer can be
appealed only once; unresolved or accepted appeals still block further appeals on that question.

SI ranks participants by score, then points earned from correct answers before deductions,
then correct-answer counts for every configured value except the lowest in descending-value
order. Players still equal split the occupied places; the tied pairwise rating result is a
draw.

### Scoring parameters

`question_values` is the ordered list of question point values used by every theme in
an SI game. Its default is `[10, 20, 30, 40, 50]`; a tournament may configure another
list such as `[100, 200, 300, 400, 500]`. Each theme must contain exactly one question
at every configured value, optionally preceded by a zero-point question. Zero is not
included in `question_values`.

`minus_multiplier` controls the penalty for an incorrect answer or answer timeout:

```text
correct score change   = question_value
incorrect score change = -(question_value × minus_multiplier)
```

Its default is `1`. For example, with a value of `50` and a
`minus_multiplier` of `0.5`, an incorrect answer changes the score by `-25`.
The multiplier is snapshotted on the game with the other effective SI parameters.

Configured question values are positive, strictly increasing integers up to `1,000,000,000`.
`minus_multiplier` is between `0` and `1,000,000` with at most eight decimal places.
Scores and ledger deltas use `NUMERIC(24, 8)`, so every accepted configuration is
stored without integer truncation.

### Other SI parameters

SI also exposes the pre-start delay, question token size and speed, buzz and answer
timeouts, pause permission, inter-message delays, and other presentation timings.
Defaults are defined by `GameSettings`; each tournament policy snapshots effective values
and player-mutability grants.

A theme may carry optional commentary. When a started theme has commentary, the game
announces the theme name and author, waits `theme_author_to_commentary_delay`, announces
the commentary, then waits `theme_commentary_to_question_delay` before the first question.
A theme without commentary sends no commentary message and uses
`theme_to_first_question_delay` between the theme announcement and its first question.

The SI technical limits currently include at most 12 players and at most 128 themes in
one game. A tournament type may impose narrower limits.

### SI suspicion signals

SI records the fraction of question tokens revealed and, after the normal buzz timer has
started, the fraction of that timer remaining when a buzz is accepted. Its queued suspicion
evaluator processes completed weekly windows and owns three SI-specific signals:

- a player's average revealed fraction at accepted buzzes being substantially lower than the
  average for their established rating cohort;
- buzzes accepted with no more than 10% of the normal buzz timer remaining;
- correct answers on reliably measured questions in the lowest 20% of overall correct rates.

The first signal compares mean reveal fractions; the second compares late-buzz rates among
accepted buzzes. The last compares correct answers among eligible question exposures.
All comparisons use established players within
200 points of the subject's current cross-tournament SI rating. The minimum sample, margin,
and z-score thresholds are documented in
[data-and-statistics.md](data-and-statistics.md). Rulesets added later define their own
signals without changing the global suspicion ledger.

Raised signals snapshot their statistical decision and contributing question actions. These
snapshots retain the algorithm version and values used at evaluation time so later question
statistics do not change the evidence presented to an administrator.

Additional rulesets and compatibility decisions are tracked in [planned features](future-work.md).
