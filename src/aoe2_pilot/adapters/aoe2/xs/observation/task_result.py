"""Identify the official result banner at the end of a task run."""

import unicodedata

from aoe2_pilot.adapters.windows.ocr import read_text_lines


_RESULT_HEADINGS = {
    "您获胜了": "victory",
    "您已经输了": "defeat",
    "youarevictorious": "victory",
    "youhavebeendefeated": "defeat",
}


def observe_task_result(output, capture, same_window):
    """Capture a terminal frame without relying on a fresh XS sample."""
    try:
        _, image, *_, captured = capture()
    except Exception as error:
        return None, dict(status="unknown", capture_error=str(error))
    if not same_window(captured.window):
        return None, dict(status="unknown", reason="window_changed")
    try:
        result = read_task_result(image, output)
    except (OSError, RuntimeError, ValueError) as error:
        return image, dict(status="unknown", read_error=str(error))
    return image, result or dict(status="unknown")


def read_task_result(image, output):
    """Look only at the center banner and retain the frame crop when it is recognized."""
    width, height = image.size
    banner = image.crop((width // 8, height // 3, width * 7 // 8, height * 3 // 5))
    matches = {}
    for line in read_text_lines(banner):
        text = "".join(char for char in unicodedata.normalize("NFKC", line).casefold() if char.isalnum())
        if status := _RESULT_HEADINGS.get(text):
            matches[status] = line
    if len(matches) != 1:
        return None
    status, heading = next(iter(matches.items()))
    result = dict(status=status, source="game_result_banner", heading=heading)
    path = output / "task-result.jpg"
    try:
        banner.convert("RGB").save(path, quality=88)
    except OSError as error:
        result["image_error"] = str(error)
    else:
        result["image"] = path.name
    return result
