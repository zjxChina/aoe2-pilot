"""Command line for local AoE2 DE play."""

import argparse
import json
from pathlib import Path

from ..bridge.installer import OPENING_SCENES, install, install_early_economy
from ..bridge.xs_bridge import prepare
from ..trials.records import audit
from ..trials.task_profiles import selected_task_profile


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path)
    modes = parser.add_subparsers(dest="mode", required=True)
    setup = modes.add_parser("install")
    setup.add_argument("--stock-map", type=Path, required=True)
    campaign_setup = modes.add_parser("install-early-economy", help="Install a local listener for the official lesson")
    campaign_setup.add_argument("--game-root", type=Path, required=True)
    control_setup = modes.add_parser("install-aoe2control", help="Install the AoE2Control camera module")
    control_setup.add_argument("--modules-dir", type=Path, help="AoE2Control modules folder (default: the user config)")
    prepare_parser = modes.add_parser("prepare")
    play_parser = modes.add_parser("run")
    play_parser.add_argument("--confirm-offline-single-player", action="store_true", required=True)
    play_parser.add_argument("--backend", choices=("xs", "aoe2control"), default="xs",
                             help="Game observation and command backend (default: xs)")
    play_parser.add_argument("--map", choices=(*OPENING_SCENES, "fast-castle"), default="arena")
    prepare_parser.add_argument("--map", choices=tuple(OPENING_SCENES), default="arena")
    play_parser.add_argument("--civ-id", type=int, help="Reject the match if player 1 is a different civilization")
    play_parser.add_argument("--output", type=Path, required=True)
    play_parser.add_argument("--seconds", type=float, help="Wall-clock play budget after the game connects")
    play_parser.add_argument("--turns", type=int, help="Maximum decision rounds for this invocation")
    play_parser.add_argument("--max-model-requests", type=int, help="Maximum API request attempts for this invocation")
    play_parser.add_argument("--model-seconds", type=float, help="Wall-clock timeout per model decision")
    play_parser.add_argument("--listen-wait", type=float, help="Wall-clock wait for the game to connect")
    play_parser.add_argument("--window-title", default="Age of Empires II: Definitive Edition")
    play_parser.add_argument("--window-handle", type=int, help="Use this window when the title matches multiple windows")
    play_parser.add_argument("--provider", choices=("deepseek", "openai-compatible"), default="deepseek",
                             help="Model API (default: deepseek)")
    play_parser.add_argument("--api-base-url", help="Base URL for an OpenAI-compatible Chat Completions API")
    play_parser.add_argument("--model", help="Vision model name for --provider openai-compatible")
    play_parser.add_argument("--effort", choices=("off", "low"), default="off",
                             help="DeepSeek reasoning effort (default: off)")
    play_trial = play_parser.add_mutually_exclusive_group(required=True)
    play_trial.add_argument("--xs-smoke-test", action="store_true",
                            help="Test XS dispatch with a wood-gathering and villager-training task")
    play_trial.add_argument("--build-dropoffs", action="store_true", help="Test resource buildings and delivery")
    play_trial.add_argument("--feudal", action="store_true", help="Reach Feudal Age on a standard map")
    play_trial.add_argument("--task-mode", action="store_true",
                            help="Complete a supported scene's task panel")
    play_trial.add_argument("--castle", action="store_true", help="Reach Castle Age from Dark or Feudal Age")
    play_trial.add_argument("--first-army", action="store_true",
                            help="Rush Castle Age, then train and rally three new military units")
    play_parser.add_argument("--task-medal", choices=("bronze", "silver", "gold"),
                             help="Aim for this medal or higher in a supported medal task")
    play_parser.add_argument("--resume", action="store_true", help="Continue this live match and log")
    play_parser.add_argument("--post-feudal-game-seconds", type=int,
                             help="Continue a resumed Feudal match for this many in-game seconds")
    play_parser.set_defaults(window_wait=3, wgc_timeout=6, capture_backend="wgc")
    analysis = modes.add_parser("analyze", help="Compare recorded matches offline without a game or API key")
    analysis.add_argument("directories", nargs="*", type=Path, help="One or more run directories")
    analysis.add_argument("--latest", type=int, help="Choose the N most recent matches from --runs-root")
    analysis.add_argument("--runs-root", type=Path, default=Path("runs"))
    analysis.add_argument("--map", choices=(*OPENING_SCENES, "fast-castle"))
    analysis.add_argument("--output", type=Path, required=True, help="Destination for HTML, JSON and JSONL")
    regression = modes.add_parser("regress", help="Replay fixed Early Economy cases offline against a reference")
    regression.add_argument("--case", dest="cases", action="append", help="Limit to one case ID (repeatable)")
    regression.add_argument("--baseline", type=Path, help="Compare against a previous results.json")
    regression.add_argument("--output", type=Path, default=Path("runs/regression/early-economy"))
    audit_parser = modes.add_parser("audit")
    audit_parser.add_argument("directory", type=Path)
    audit_trial = audit_parser.add_mutually_exclusive_group(required=True)
    audit_trial.add_argument("--xs-smoke-test", action="store_true")
    audit_trial.add_argument("--build-dropoffs", action="store_true")
    audit_trial.add_argument("--feudal", action="store_true")
    audit_trial.add_argument("--castle", action="store_true")
    audit_trial.add_argument("--first-army", action="store_true")
    audit_trial.add_argument("--task-mode", action="store_true")
    args = parser.parse_args(argv)
    if args.mode == "regress":
        from ..analysis.regression import regress

        try:
            return regress(args)
        except (ValueError, OSError) as error:
            regression.error(str(error))
    if args.mode == "analyze":
        from ..analysis.report import analyze

        try:
            return analyze(args)
        except (ValueError, OSError) as error:
            analysis.error(str(error))
    if args.mode == "audit":
        try:
            return audit(args.directory, args.build_dropoffs, args.feudal, castle=args.castle,
                         first_army=args.first_army, task_mode=args.task_mode)
        except ValueError as error:
            audit_parser.error(str(error))
    if args.mode == "install-aoe2control":
        from ...aoe2control.view import install_view_module

        try:
            print(install_view_module(args.modules_dir))
        except (OSError, ValueError) as error:
            control_setup.error(str(error))
        return 0
    control = args.mode == "run" and args.backend == "aoe2control"
    if args.profile is None and not control:
        parser.error("--profile is required for installation, prepare and run")
    if args.mode == "run" and args.map == "fast-castle" and (not control or not args.task_mode):
        play_parser.error("--map fast-castle requires --backend aoe2control and --task-mode")
    if control and (args.resume or args.xs_smoke_test):
        play_parser.error("--resume and --xs-smoke-test currently require --backend xs")
    if args.mode == "run" and args.max_model_requests is not None and args.max_model_requests <= 0:
        play_parser.error("--max-model-requests must be positive")
    if args.mode == "run" and args.resume and args.xs_smoke_test:
        parser.error("--resume requires a supported objective mode")
    if args.mode == "run" and args.post_feudal_game_seconds is not None:
        if not (args.resume and args.feudal) or args.post_feudal_game_seconds <= 0:
            parser.error("--post-feudal-game-seconds requires --resume --feudal and a positive duration")
    if args.mode == "install":
        install(args.profile, args.stock_map)
    elif args.mode == "install-early-economy":
        install_early_economy(args.profile, args.game_root)
    elif args.mode == "prepare":
        try:
            print(json.dumps({"token": prepare(args.profile, scene=OPENING_SCENES[args.map])}))
        except ValueError as error:
            prepare_parser.error(str(error))
    else:
        from .runner import run

        try:
            task_profile = selected_task_profile(args)
        except ValueError as error:
            play_parser.error(str(error))
        if args.post_feudal_game_seconds is not None:
            limits = dict(seconds=600, turns=120, model_seconds=24, listen_wait=120)
        elif args.first_army:
            limits = dict(seconds=1620, turns=270, model_seconds=24, listen_wait=120)
        elif args.castle or (task_profile is not None and task_profile.requires_castle):
            limits = dict(seconds=1320, turns=220, model_seconds=24, listen_wait=120)
        elif args.feudal or task_profile is not None:
            limits = dict(seconds=780, turns=150, model_seconds=24, listen_wait=120)
        elif args.build_dropoffs:
            limits = dict(seconds=600, turns=100, model_seconds=24, listen_wait=120)
        else:
            limits = dict(seconds=360, turns=38, model_seconds=18, listen_wait=30)
        for key, default in limits.items():
            if getattr(args, key) is None:
                setattr(args, key, default)
        try:
            return run(args)
        except ValueError as error:
            play_parser.error(str(error))
    return 0
