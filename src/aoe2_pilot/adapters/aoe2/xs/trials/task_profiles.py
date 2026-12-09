"""Match a supported game's task panel to its objective definitions."""

from dataclasses import replace

from .early_economy import EARLY_ECONOMY
from .fast_castle import FAST_CASTLE


TASK_PROFILES = {"early-economy": EARLY_ECONOMY, "fast-castle": FAST_CASTLE}


def selected_task_profile(args):
    map_name = getattr(args, "map", "arena")
    profile = None
    if getattr(args, "task_mode", False):
        if map_name not in TASK_PROFILES:
            raise ValueError(f"No task profile is configured for {map_name}")
        profile = TASK_PROFILES[map_name]
    elif map_name == "early-economy" and getattr(args, "feudal", False) and not getattr(args, "post_feudal_game_seconds", None):
        profile = TASK_PROFILES[map_name]
    medal = getattr(args, "task_medal", None)
    if medal is None:
        return profile
    if profile is None or medal not in dict(profile.medal_deadlines):
        raise ValueError(f"--task-medal {medal!r} needs a task profile with that medal")
    return replace(profile, target_medal=medal)
