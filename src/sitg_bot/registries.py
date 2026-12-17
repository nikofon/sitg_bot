"""The single composition owner of the default ruleset and content registries.

Every service constructor defaults to these registries, so activating them here wires
the whole composition root: ``ApplicationServer`` services, ``ApplicationGateway``
(including ``TelegramGameService``, ``PacketBlockService`` and ``PacketLibraryService``),
the background ``PacketAvailabilityService`` reconciliation and the console dispatch
path. ``domain/game_rulesets.py`` cannot own this composition because
``domain/seven_o_three_x.py`` imports its shared contracts; this module sits above both
and is the only place that composes the shipped rulesets.

Database descriptor registration (which rulesets users may actually select) lives in
migration ``0025_register_7o3x_descriptors``; registry composition and descriptor
registration ship together.
"""

from sitg_bot.domain.game_rulesets import GameRulesetRegistry, SIGameRuleset
from sitg_bot.domain.seven_o_three_x import SevenOThreeXRuleset
from sitg_bot.services.ruleset_content import (
    RulesetContentRegistry,
    SevenOThreeXContentAdapter,
    SIContentAdapter,
)

DEFAULT_RULESETS = GameRulesetRegistry((SIGameRuleset(), SevenOThreeXRuleset()))
DEFAULT_CONTENT_ADAPTERS = RulesetContentRegistry(
    (SIContentAdapter(), SevenOThreeXContentAdapter())
)
