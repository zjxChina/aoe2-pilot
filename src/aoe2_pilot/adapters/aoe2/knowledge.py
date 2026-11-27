"""Read the AoE2 reference cards shipped with the package."""

from importlib.resources import files


KNOWLEDGE_ROOT = files(__package__).joinpath("knowledge")


def read_card(name):
    return KNOWLEDGE_ROOT.joinpath(name).read_text(encoding="utf-8").strip()
