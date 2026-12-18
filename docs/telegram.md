# Telegram Adapter

[Technical index](architecture.md) · [Application contract](application.md) ·
[Configuration](database-operations.md)

## Source map

After an appeal decision or escalation submission, delivery waits the game's
`message_delay` before subsequent events. The per-chat deadline persists across
retries and restarts, including when several events arrive in one batch.

| Module | Responsibility |
| --- | --- |
| [bot/app.py](../src/sitg_bot/bot/app.py), [router.py](../src/sitg_bot/bot/router.py) | Polling composition, middleware order, routers, remote clients, consumers |
| [bot/middleware](../src/sitg_bot/bot/middleware) | Correlation, update deduplication, private identity, player context, locale, errors |
| [bot/handlers](../src/sitg_bot/bot/handlers) | Registration, navigation, player, lobby, game, manager, admin, chat inputs |
| [bot/state](../src/sitg_bot/bot/state) | Backend facade, conversation models, settings |
| [bot/presenters](../src/sitg_bot/bot/presenters), [keyboards](../src/sitg_bot/bot/keyboards), [i18n](../src/sitg_bot/bot/i18n) | Projections, rendering, controls, Russian/English text |
| [bot/callbacks.py](../src/sitg_bot/bot/callbacks.py), [miniapps](../src/sitg_bot/bot/miniapps) | Actor-bound callback references and Mini App launch links |
| [bot/game_delivery.py](../src/sitg_bot/bot/game_delivery.py), [lobby_delivery.py](../src/sitg_bot/bot/lobby_delivery.py), [chat_delivery.py](../src/sitg_bot/bot/chat_delivery.py) | Outbox presentation and Telegram message handling |
| [services/telegram_game.py](../src/sitg_bot/services/telegram_game.py), [chat.py](../src/sitg_bot/services/chat.py) | Authorized game views/actions, durable presentation state, participant chat |
| [bot/logging_config.py](../src/sitg_bot/bot/logging_config.py), [log_context.py](../src/sitg_bot/bot/log_context.py) | Redacted rotating logs and update/correlation context |

## Update handling and state

The bot connects to the authenticated application protocol and has no direct PostgreSQL
dependency. Handlers use `BotBackend` and gateway projections, not storage models.

Outer middleware runs correlation logging, durable update deduplication, private-chat identity
validation, player-context loading, locale selection, and error mapping. Identity must match
the update's `from_user`; group-chat identities are not accepted as private sessions.
Per-user event isolation prevents rapid input from bypassing an active conversation.

`/start`, `/menu`, `/help`, `/command_help`, `/cancel`, and `/language` support recovery and
registration. `/help` shows a short tutorial (choosing a tournament, joining or creating a
lobby, starting a game, answering questions) and is also sent once when a player completes registration;
the packet licensing notice follows that tutorial once on completed registration, and `/license`
returns the same notice to any private chat (no registration required). When `MINI_APP_BASE_URL`
is set, the terms name links to the public `license.html` page on that Mini App host. When it
is unset, both registration and `/license` still show the complete notice, with a bold terms
name and no URL; no fallback host or additional configuration is required.
`/command_help` lists every command with a description and the context where it applies.
Tournament menus expose **Registration link** to managers; active participants find the same
link in the tournament profile Mini App's general section while registration is open.
Shared `/start reg_…` links ask for registration confirmation; private links include a sharing warning
when requested. `/start join_…` offers registration to nonparticipants before lobby joining.
Both flows recheck registration availability. The player menu omits rating/history placeholders.
Real name, public nickname, locale, and Telegram visibility consent are separate choices.
Navigation and registration are recovered from backend state. Short-lived callback references
may expire; re-opening a destination must regenerate authorized controls.

Menus derive from capabilities and current context. Player and manager tournament selections
are independent. Back may change navigation without leaving a lobby; Quit tournament also
does not implicitly leave an active lobby. A creator's departure confirms cancellation.
Unknown tournament action descriptors are ignored and logged.

Lobby creation and joining deliver a short menu message carrying the reply keyboard,
the participant/packet summary, and a separate settings button. The summary has no reply
keyboard so Telegram permits editing it. Membership, readiness, settings, and packet changes
refresh the summary through the outbox. **Lobby info** replaces these messages;
message identities persist on lobby membership so refreshes survive bot restarts.
Kicking sends the removed member a notice with their current navigation keyboard and
notifies remaining participants by name. The removed member's lobby context falls back
to the tournament (or main menu); other contexts are preserved. Delivery reads navigation
at send time so a queued notice does not restore an outdated keyboard.

## Implemented interaction surfaces

- Player registration, profile settings (`/set` and buttons), mode switching, tournament
  discovery/registration/selection, information, invitation lobbies, readiness, observers,
  settings, packet selection, hybrid search, native SI gameplay, and the "My profile" Mini App
  button for player profiles.
- **Other... → Authors** opens the player author catalogue and question-performance profiles
  in the Mini App; list cards show only name, tournament count, and question count.
- In player tournament context, **Packets** opens the tournament packet list Mini App window
  (`/tournaments/{id}/packets`): every packet assigned to the tournament that the player may
  discover, with a **View in library** action (subject to library viewing rules) and
  **Block/Unblock** controls. The **Chats** action moved into the **Other...** submenu next to
  **Upload packet**.
- In player tournament context, **Other... → Upload packet** starts the shared upload flow
  when community uploads are enabled. The prompt warns that published packets can only be
  modified or deleted by tournament managers; unavailable uploads return an error message.
- `/bug` reports: `/bug <description>` submits a bug report to the administrators; a bare
  `/bug` prompts for the description. Reports store the reporter, commentary, and timestamp,
  and notify every active administrator through the admin notification audience and the
  throttled Telegram alert.
- Manager token requests, inventory, token-backed tournament creation, anonymous appeal
  review, selected tournament management and profiles, and JSON/DOCX packet upload.
- Administrator credential authentication (`/admin`) and token-request decisions with
  optional commentary and receipts.
- **Admin message** broadcasts up to 4000 characters to all registered users as player
  notifications. Telegram alerts display the message text directly, respecting active-game
  suppression and the shared alert cooldown. Deferred messages are queued on menu recovery;
  notifications retain the text for later reading. `/cancel` aborts message entry.
- Administrator moderation is opened through the **Management** keyboard button. Player
  cards provide Ban/Unban and suspicion review/clearance. Banned players receive
  "You have been banned! Reason: … You can still use your library" on every interaction
  except opening their packet library, which stays available in both the bot and the Mini App.
- Mini App buttons for tournament lists, ongoing games/lobbies ("Ongoing games"), the player profile ("My profile"), lobby
  packet/settings views, management, packet draft/editing flows,
  and administrator management (Tournaments, Authors, Players, Packets). Joining a lobby from
  the "Ongoing games" view (as player or observer) updates the navigation context, and the durable
  join notice installs the lobby reply keyboard (readiness for players, lobby info, leave, back)
  in the returning member's chat.

The player tournament context opens the tournament profile Mini App window through the
**Info** button (**Leaders** deep-links the same window on its leaders section), and the
manager tournament context opens it through the **Tournament profile** button. The lobby
menu offers readiness, start/search, leave, and a **Lobby info** button. Lobby info lists
the tournament, every player and observer with the lobby owner marked, global and
tournament ratings (when present), readiness, and the selected packets, followed by an
actor-bound **Lobby settings** Mini App link: any participant may view settings and
packets there, while changes remain owner-only. Starting a
lobby without selected packets proposes an
automatic assignment instead of refusing: packets playable for every member are picked,
preferring the least (but non-zero) fresh themes and adding packets until the theme count
is satisfied, then a Yes/No inline confirmation applies the selection and starts the game.

Nicknames in lobby rosters/readiness lists and game participant lists/scores link to player
profiles. Register a named Mini App through BotFather's `/newapp` with short name
`profiles` and URL matching `MINI_APP_BASE_URL`. The Main Mini App can remain disabled.
Links use `https://t.me/<bot>/profiles?startapp=player_<UUID hex>`, which opens `/players/{UUID}`.
Authentication and profile authorization still run normally. Single-action notices such as
joining or buzzing retain plain nicknames; Chairs have no profile link.
Without a valid packet the bot reports that the tournament does not contain one.
Readiness notices list every player's status with ✅/⏳ indicators instead of reporting a
single player.

The manager creation wizard confirms token consumption and supports revising previous inputs.
Upload checks tournament permission before accepting a bounded file; it reports validation,
counts, and authors, then offers authorized preview/edit, publish, or reject actions. The
upload session accepts several files — sent one after another or as a Telegram media group;
each file is imported separately into the same tournament until `/cancel` ends the session.
The upload prompt follows the tournament's ruleset eligibility: the flat 7o3x ruleset
shows a JSON-only prompt (schema `7o3x.packet.v1`) instead of the DOCX/PDF document prompt.
Manager packet modification uses the Mini App. Packet reupload starts there through an
actor-authorized `/start reupload_<draft-id>` link, then accepts exactly one file for that
draft and adopted version. A flat 7o3x reupload prompts for ONE ordered-question JSON file
instead of the SI theme/question-count document prompt. Successful intake exits the session and sends the same upload
preview/edit and publish/reject controls. Reupload publish controls pin the displayed draft
revision; after editing, confirmation must use the updated editor revision. `/cancel` stops
intake without changing published content. Remaining placeholder destinations are tracked
in [planned features](future-work.md).

## Native SI delivery

Gameplay uses Telegram messages and controls; there is no game Mini App.

1. Assignment sends a Join button with the tournament, packets, and participants. Once
   players join, the bot announces participants and
   installs a persistent keyboard: `+` for buzzing, `||` for pause/resume, `!` for appeal.
2. Ordered events announce numbered themes and question value, then reveal text by editing a separate
   question message. Long questions use stable adjacent chunks.
3. Buzz hides all question chunks and prompts the answering player with the answer form.
   Other players receive a named buzz notice and see the submitted answer; everyone sees the verdict or timeout.
   Rejected actions explain the current restriction, including another player's answer,
   a spent attempt, paused play, or an expired question/appeal. Server rejections cover races.
4. A wrong answer restores the previous reveal position. Question completion fully reveals
   the text and sends answer, commentary, and author separately. The answer message also
   lists accepted answers when the displayed question has any, including on reconnect;
   they are never exposed before that question's answer is revealed.
5. Results show shared places, score, and points before penalties. Opponent reputation votes
   have independent controls; reports use explicit confirmation and receipts.
   Each player's settled global and, when applicable, tournament rating appears with
   before/after values and a signed change. Pending settlement is indicated; finalization
   updates the same results message with the recorded ratings.

When a player leaves, the other participants receive a notice naming that player,
including when an early departure cancels the game.

Scores are displayed from highest to lowest. `/themes` lists the game's themes during active
play, only after the initial theme reveal and only for rulesets that announce themes.
`/score` and `/results` provide private projections. Before everyone joins, `/score` shows
joined players' zero scores and marks players who have not connected yet. During play,
disconnected players retain their scores with a connection-status note. `/answer` reopens an answer
prompt. `/pause`, `/resume`, `/appeal`, `/escalate yes|no`, and `/commentary` supplement
buttons. With multiple eligible answers, appeal selection lists each answer and offers
buttons to credit the player's rejected answer or reject another credited answer. A single
eligible target is submitted automatically. The server pauses before showing choices, even
when manual pausing is disabled. Selection and voting share the voting deadline; choosing
an answer does not reset it. Manual resume is blocked during selection. If selection expires,
no ballot starts and late choices are refused. Play resumes unless it was already paused.
Choice buttons retain their original question and answer identities across restarts;
stale choices are refused. Inline vote messages
update totals against a fixed electorate. Manager Appeals and `/appeals` show anonymous tickets.

The service rechecks membership, pinned SI capabilities, and question/appeal identity under
the game lock. Persisted prompts keep their original target across restarts, so an old reply
cannot become an answer to a later question. Public views use platform player IDs; username
links require consent and a shared completed game.

## Native flat 7o3x delivery

The same delivery engine (ordered event cursor, message/prompt ledger, per-chat locks,
reveal coalescing and chunking, durable timing, cleanup) also projects the flat
7o3x ruleset for Ladder games. The gateway constructs `TelegramGameService` with the
activated default registries (`registries.py`), matching every other consumer. Flat differences:

- No themes or costs: the flat beginning replaces the SI theme list with two extra
  messages sent together with the start message: a short rules outline built from the
  effective snapshotted targets (`Answer {correct} questions correctly to win. If you
  answer {incorrect} questions incorrectly, you automatically lose.`) and the assigned
  packet size (`Game is played on {count} questions`) taken from the immutable
  materialized round count, never from mutable packet content. Ledger keys `start:rules`
  and `start:questions` make both idempotent across retries and restarts.
  `game_started` is followed by `question_started`, which announces the ordered question
  number in its own message (`Question №N`, U+2116) from the materialized packet rounds.
  Question `value` is null and never rendered; `/themes` and theme lists stay unavailable
  because flat games announce no themes (capability-gated, never a fake list).
- Scores are pairs: participant scores are `{correct, incorrect}`. `/score`, `/results`,
  `scoreboard` events and explicit recovery counters render ✅/❌ counts ordered by the backend
  ranking contract (`domain/seven_o_three_x.ranking_key`); presenters never re-derive flat rules.
  Automatic scores are fresh, event-ledger-deduplicated messages only after question completion,
  and only if that question changed official counters/progress. They use the event's immutable
  scoreboard snapshot, not a newer live view. Wrong attempts never send/edit a score mid-question;
  later changed questions each get their own summary. Unchanged/practice-only questions are silent.
  The separate `counters` recovery/appeal projection remains editable.
  Final results show the backend's shared places, won/lost markers and the recorded
  ruleset/tournament rating changes — never point totals or “Without penalties”.
- Winning and losing: reaching the correct target wins; reaching the incorrect target
  eliminates. `answer_counts_updated` carries the effective counter/outcome/winning-order
  facts and triggers a one-time localized notice naming the winner/loser. Terminal
  players remain participants and spectators: they keep viewing, reconnect, chat, pause,
  appeal and the appeal electorate. Before Bananza, buzz/answer are denied with outcome-specific
  messages (`game.denied.outcome_won` / `game.denied.outcome_lost`) instead of generic
  ineligibility text. When every actual player has won/lost, `bananza_activated` sends one
  localized, event-ledger-deduplicated notice that everyone may continue playing/buzzing without
  affecting final results. Its `message_delay` gate persists across retries/restarts.
  Bananza restores normal per-question eligibility; spent attempts, pauses and other restrictions
  still apply. Displayed official counts stay unchanged by practice answers.
- Appeals reuse the existing selection/voting/escalation flow unchanged. A mid-game
  `appeal_score_corrected` re-edits the durable counters message; after completion it
  re-renders the final results message. Corrections restore or remove buzz eligibility
  and can revise the winner order without any replay.
- Reconnection shows the same ordered question number header instead of a theme/cost
  announcement, then restores the question text (hidden while another player answers),
  the answer, commentary and accepted answers only after completion, plus the counters
  message.
- Flat message spacing: `FLAT_FLOW_DELAYS` measures `game_started → question_started`
  with `message_delay`, `question_completed → question_started`/`game_completed` with
  `between_questions_delay`, and `question_started → question_token_revealed` with
  `message_delay`, all from actual Telegram delivery time. The numbered header is therefore
  spaced from its own question routine twice over: the gameflow emits `question_started`
  alone and reuses progression stage `question_reveal_start` with a persisted
  `message_delay` deadline, so the reveal, buzz and answer deadlines only start after it and
  never expire unseen, while the delivery-relative gate keeps the visible spacing correct
  when a header send is flood-waited, retried or restarted after that backend deadline.
  The gate expires once, so later token frames of the same question are never re-delayed,
  and with `message_delay` of zero the header and the first reveal stay in one transition.
  Bananza continuation retains the ordinary backend reveal/buzz timings for remaining questions.

## Recovery, exit, and cleanup

`telegram_game_views` stores the ordered event cursor, message/prompt ledger, and dismissal
state. The game-event consumer coalesces adjacent reveal events only, preserving lifecycle
boundaries. Manual and outbox sends share per-chat locking and durable message identities.

`/abandon` requires confirmation. Completed-game `/quit` restores menu context, stops
delivery to the departing user, and tells remaining participants “Player_name left the game.”
The notice uses the durable game event stream, including retry/restart deduplication.
Ordinary menu commands do not reopen historical games. Explicit `/reconnect`
restores an abandoned running game until a later game assignment forfeits that right.

A paused game with no meaningful game activity for seven days completes with its earned
scores. Delivery sends a localized inactivity-closure notice and the ordinary ending/results
message through the same ordered event stream and durable message ledger. Resume cancels
eligibility; merely fetching views, reconnecting or retrying delivery does not extend it.
See [game execution](game-rulesets.md#paused-game-inactivity-completion) for activity semantics
and the server-side duration constant. This completion is distinct from finished-view cleanup.

Finished games close themselves `FINISHED_GAME_CLOSURE_TIMEOUT` (12 hours) after the
terminal status timestamp, through the periodic `game.finished_closure` durable job:
every view that was never quit is dismissed with the same message cleanup as `/quit`,
attached observers are detached, reserved exposure claims are released, and a
`game_closed` event records the closure.

Exit queues durable best-effort deletion of tracked inputs and gameplay messages. Cleanup
retains the old presentation session's message IDs, so retries cannot delete a reconnected
session. Telegram deletion limits still apply.

Connected adapters maintain presence for their joined players during pause handling; blocked
chat delivery clears presence. Game lifecycle and termination rules remain in
[game execution](game-rulesets.md) and [data rules](data-rules.md).

## Participant chat

Unhandled text and supported media relay to other current lobby/game participants, independent
of menu or mode. Commands, menu actions, and active conversations take precedence; token
commentary is never broadcast. Answer/commentary prompts also accept plain text.

`/whisper` lists public nicknames and platform IDs. `/whisper "Nickname" message` or an ID
targets one participant; duplicate nicknames require an ID. Omitting the message targets the
next text/media; captions may contain the command. `/cancel` clears that prompt.

Media relay uses Telegram `copyMessage`; file bytes do not pass through the game server.
Supported categories include photos, video, animation, audio, voice/video notes, documents,
stickers, contacts, locations, venues, dice, and copyable polls. Albums relay individually
while retaining the whisper target. Protected/service messages, paid media, invoices,
giveaways, and quiz polls lacking a known correct answer are unsupported.

Chat uses the outbox and rechecks both memberships at delivery. Abandoned players cannot send
or receive before reconnection; queued messages from an old game session are discarded.
Game chat and whisper receipts participate in the cleanup ledger, including late send results.

## Tournament chats

Classic tournaments with a preset composition offer per-match **Chats** from the player
tournament menu. Pressing it lists every round that has not been played, whose match
composition is already known, and whose round packet is assigned and playable; each room
message carries an actor-bound inline button that opens the chat. Opening a chat stores it
as the navigation context, removes all reply-keyboard buttons, and replays up to the last
50 stored messages through the outbox, so regular typing relays to the other players of
that match exactly like lobby and game chat (whispers included). Chats whose match has
been played or lost are closed automatically by the navigation snapshot.

While a chat is open, `/set_game_time` opens a Mini App scheduling window
(`/chats/{chat_id}/schedule`) where any participant sets or removes the shared, advisory
game time; the time applies to all participants, and setting or removing it posts a system
message to the chat and schedules player-role reminders 24 hours and one hour before the
time. `/quit` clears all chat messages for the player (cleanup ledger and best-effort
deletion) and restores the tournament context, like quitting a game. New messages for a
closed chat produce a single "new messages in chat" notification until the chat is opened
again. See [tournaments](tournaments.md) for the underlying match-chat rules.

## Extending and verifying

Add localized copy and presenters alongside handlers; do not put database queries or gameplay
rules in rendering. Preserve input precedence, opaque actor-bound callbacks, and stale target
rejection. Authentication material and message contents must stay out of logs.

Targeted tests are [test_telegram_frontend.py](../tests/unit/test_telegram_frontend.py),
[test_telegram_gameplay.py](../tests/unit/test_telegram_gameplay.py),
[test_participant_chat.py](../tests/unit/test_participant_chat.py), and delivery/logging unit
tests. PostgreSQL recovery and chat tests are in [tests/integration](../tests/integration).
Live Telegram rendering, media, and cleanup still need manual validation after affected changes.
