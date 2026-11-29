from datetime import timedelta

INITIAL_PLAYER_JOIN_TIMEOUT = timedelta(minutes=5)
REMAINING_PLAYERS_JOIN_TIMEOUT = timedelta(minutes=5)
PAUSED_GAME_ABANDONMENT_TIMEOUT = timedelta(minutes=5)
PAUSED_GAME_INACTIVITY_TIMEOUT = timedelta(days=7)
FINISHED_GAME_CLOSURE_TIMEOUT = timedelta(hours=12)
