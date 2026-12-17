# Lobbies, Matchmaking, and Assignment

[Technical index](architecture.md) · [Tournament policy](tournaments.md) ·
[Game execution](game-rulesets.md)

## Source map

- [services/matchmaking.py](../src/sitg_bot/services/matchmaking.py): `LobbyService`,
  invitations, readiness, validation, hybrid matching, and atomic start.
- [services/ruleset_content.py](../src/sitg_bot/services/ruleset_content.py): versioned
  content adapters, stored-content projections and claim filtering.
- [domain/game_rulesets.py](../src/sitg_bot/domain/game_rulesets.py): ruleset contract,
  play units, validation and immutable plans.
- [services/concurrency.py](../src/sitg_bot/services/concurrency.py): shared stale-write error.
- [test_matchmaking.py](../tests/unit/test_matchmaking.py) and
  [test_lobby_architecture.py](../tests/integration/test_lobby_architecture.py): matching,
  plan, freshness, and transaction regressions.

## Responsibility boundaries

| Level | Responsibilities |
| --- | --- |
| Platform and lobby core | Persistent lifecycle, creator authority, invitations, membership, readiness, expiry, one active lobby/game per player, concurrency, events, hybrid-search mechanics, structured validation, and atomic assignment |
| Tournament type | Permitted assembly methods, stage and participant eligibility, scheduling, capacity restrictions, packet-count restrictions, and rating model |
| Tournament policy | Manager enablement of type-supported hybrid search, enrollment and packet access, effective defaults, player-mutability grants, appeals, rating enablement, and other manager-controlled restrictions |
| Game ruleset | Parameter schema and validation, a versioned content adapter, play units, exposure claims, start restrictions, and immutable assignment-plan construction |
| Game host | Execution and recovery of the stored plan, including progression, input, judgment, scoring, ranking, events, disclosure, and finalization |

Constraints compose by intersection. Ruleset approval cannot bypass a tournament restriction,
and a tournament cannot expand platform technical limits.

## Universal lobby model

A lobby stores its pinned tournament, tournament-type version, game-ruleset version, and
tournament-policy version. It also stores the creator, ordered active members, invitation and
search state, target capacity, selected packet versions, ruleset-owned parameter document,
structured validation results, readiness, expiry, lifecycle status, version, events, and the
assigned game reference.

The core enforces only rules it can express without interpreting a ruleset:

- the lobby is assembling and unexpired;
- the actor has lobby authority;
- members have active tournament membership and no other active lobby or game;
- selected packets are assigned and accessible;
- all members are ready for the current lobby version;
- validation, content reservation, game creation, and lobby closure share one transaction.

Every lobby and packet workflow requires an explicit tournament. There is no implicit
tournament, automatic enrollment, or unscoped packet access.

The owner can remove any other player or observer from an assembling lobby through the
Mini App member list. Kicking checks the lobby version and ownership under the lobby lock,
clears readiness and revalidates membership, and refreshes remaining members' summaries.
It does not ban the removed participant from joining again.

## Ruleset planning contract

The shared `GameRuleset` contract parses and validates parameters, validates packet content,
validates a lobby against candidate play units, and prepares an immutable assignment plan.
A separately registered adapter for the same ruleset version projects stored packet content
into play units and filters claims already reserved or burnt for any member. The lobby service
depends on these two contracts and contains no SI content queries.
Plans contain the ruleset identity, complete parameters, pinned packet versions, ordered play
units, canonical exposure claims, a stored random seed, and ruleset-owned initial state.

Validation returns stable codes with structured details. Current codes include
`packet_not_playable`, `insufficient_fresh_content`, `ruleset_player_limit_exceeded`,
`tournament_capacity_restriction`, and `tournament_packet_limit_exceeded`. The packet
limit composes the tournament type's packet range with the tournament policy
`packets_per_lobby` (`one` by default, `any` to allow the full range). Presentation
adapters translate these results without reproducing ruleset logic.

## Canonical exposure claims

An exposure claim is a namespaced logical identity that cannot be concurrently reserved or
previously burnt for the same player. Claims are stable across content corrections because
they use logical identities instead of revision IDs.

Claims move through this lifecycle:

1. `reserved` during the assignment transaction;
2. `burnt` at the ruleset's disclosure boundary;
3. `released` if the game terminates before that boundary.

The partial unique index on player, claim namespace, and claim identity makes reservation
universal and race-safe. Packet-version provenance remains separately stored on the game.

## Player packet blocks

Players may block packets they dislike (`services/packet_blocks.py`, the
`tournaments.packets.list.v1`, `packets.block.v1`, and `packets.unblock.v1` operations).
A block row (`player_packet_blocks`) is keyed by player and logical packet, so blocking a
packet assigned to several tournaments blocks it in all of them, and blocks are removable.
The content adapter treats every theme and question of a blocked packet as burnt for
fresh-content computation — suggestion lists, validation, auto-assignment, and plans —
without writing exposure claims. Library viewing ignores blocks and still burns content
normally. Blocking requires current discoverable access to the packet through an active
tournament role; the lobby and tournament packet cards expose the controls, and lobby
projections flag the viewer's blocked packets.

## Settings and mutability

The ruleset owns parameter names, types, defaults, and validation. A tournament type can
narrow valid values or combinations. Tournament-policy versions store effective defaults and
the fields lobby creators may override. The raw `theme_count` value may be the `max`
sentinel, meaning every theme of the selected packets; the lobby resolves it to a concrete
count for validation, snapshots, and assignment plans while preserving the sentinel in
stored settings. The sentinel is SI-only: lobby setting updates for other rulesets go
through the same strict ruleset parameter parsing, so SI-only fields such as
`theme_count`, `question_values`, or `minus_multiplier` are rejected server-side for a
flat 7o3x lobby even when a stored mutability grant names them. Flat lobbies expose the
`SevenOThreeXSettings` fields only (win/loss targets plus applicable shared player-limit,
pause, token, buzz/answer, and between-question timings). Any effective parameter, packet, membership,
entitlement, or policy change clears readiness. Assigned games retain their captured policy,
parameters, and plan.

Observer fresh-content consent is given once per lobby membership and survives packet,
settings, and policy changes. An observer who joined without confirmation still blocks the
start with the `observer_confirmation_required` readiness reason and can confirm through the
observer role action, which stays available until consent is given.

Manual readiness changes send the player readiness list to every active Telegram
participant, including the player who changed readiness. Observers receive the notice
but are excluded from the ready/total player count. Bulk resets keep the existing
overall notice. Console clients follow persisted lobby/game versions, so
starts and readiness changes made through Telegram or HTTP also reach their sessions.

Lobby information omits packet suggestions unless `include_packet_suggestions` is true.
The Mini App requests them only in the packet picker; Telegram requests them only for
automatic selection when starting without selected packets. Other actions and overview
or settings refreshes may validate selected content but do not scan the packet catalogue.

Rating is derived only from the snapshotted tournament-type rules, tournament policy, and
tournament ordering.
Appeal escalation is derived only from the snapshotted appeal policy.

### Reusing the creator's last game settings

Telegram lobby creation offers Yes/No to load the creator's last assigned game in the
same tournament and ruleset, after the normal lobby messages. Retained started lobbies
are the persistent snapshots: their raw settings (including `max`, privacy, and all SI
parameters) and ordered packet selections survive assignment. New or cancelled lobbies
never overwrite this history; no additional schema or snapshot write is needed.

`lobbies.settings.restore.v1` is an owner-only, version-checked, idempotent gateway
mutation. It atomically restores parameters allowed by current tournament policy and
reselects the prior logical packets using current access and adopted versions. Packets
no longer accessible or with zero fresh themes are omitted with a warning. Packets
with any fresh themes remain selected even if insufficient for the configured game;
other eligible settings are still restored. Readiness is cleared and ordinary
validation/exposure/start safeguards remain unchanged. Yes edits the prompt to success
or a bold fresh-theme warning; No deletes it without changing the lobby.

## Start and recovery

Authoritative start repeats validation under locks, asks the ruleset to prepare a plan,
reserves all claims for all participants, persists the game and its packet provenance,
uses the same host materializer as direct assignment to pin ordered round provenance,
closes lobby memberships, and marks the lobby started in one transaction. SI additionally
stores selected game themes. Dormant Ladder-only 7o3x stores every question of exactly one
whole packet without themes/values and burns all planned question claims for participants
and consenting observers in this transaction. Rollback burns nothing; cancellation or failed
joins after a successful assignment do not release burns. SI disclosure/release is unchanged. The stored plan and seed make selection
auditable. Recovery executes the stored plan through the game host; it does not reconstruct
selection from mutable packet state.

Assigned players explicitly join the created game before its countdown begins. Console
clients receive its ID and join prompt; Telegram replaces the Join button with a
confirmation and joined/total count while waiting for the remaining players.

## Packet card content metadata

Lobby packet suggestions/cards, ongoing-lobby cards, and the tournament packet listing
(`tournaments.packets.list.v1`) carry the generic `total_play_unit_count` /
`fresh_play_unit_count` pair plus content identity metadata: `content_schema` and, for flat
`7o3x.packet.v1` versions, the real ordered `question_count` and a `whole_packet_fresh`
boolean. A flat play unit is the entire packet, so its unit counts are always 1/0 and must
never be presented as question counts; presentation uses `question_count` and
`whole_packet_fresh` for flat cards and keeps theme counters for SI cards.

## Current SI adapter

SI version 1 interprets a logical theme revision as a play unit. It selects the configured
number of fresh themes with a stored seed and orders selected units by packet selection and
theme position. Each unit claims both its logical theme and every logical question it
contains; announcing the initial theme list is the disclosure boundary that burns those
claims. The SI game host materializes theme and question execution rows from the stored plan.

These are SI choices, not lobby-core assumptions. The lobby core does not inspect question
values, themes, buzzing, or SI progression. Full SI behavior is defined in
[game-rulesets.md](game-rulesets.md).

## Hybrid matchmaking

The platform provides ruleset-neutral hybrid-search orchestration, but availability is not
universal. It requires both a tournament type whose immutable rules declare
`supports_hybrid_matchmaking: true` and a current tournament policy with
`hybrid_matchmaking_enabled: true`. Managers control the latter but cannot override the type.

Ladder supports this capability and defaults to disabled per tournament. Classic does not
support it because its opponents are designed to come from preset matches or earlier
results. It rejects a policy that tries to enable hybrid search; invitation assembly is its
only currently implemented lobby path while type-specific scheduling remains future work.

When available, candidates share a tournament and compatible pinned type, policy, and
ruleset context; fit the surviving lobby capacity; pass directional blacklists and widening
rating/reputation tolerances; and admit a valid combined assignment plan. Merging clears
readiness and recomputes validation. Disabling the policy stops searches in assembling
lobbies without affecting invitation joining.
