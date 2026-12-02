"""Match a supported game's task panel to its objective definitions."""

from .early_economy import EARLY_ECONOMY


TASK_PROFILES = {"early-economy": EARLY_ECONOMY}


def selected_task_profile(args):
    map_name = getattr(args, "map", "arena")
    if getattr(args, "task_mode", False):
        if map_name not in TASK_PROFILES:
            raise ValueError(f"No task profile is configured for {map_name}")
        return TASK_PROFILES[map_name]
    if map_name == "early-economy" and args.feudal and not getattr(args, "post_feudal_game_seconds", None):
        return TASK_PROFILES[map_name]
    return None
