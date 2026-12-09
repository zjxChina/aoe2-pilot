"""Read the game's result banner and statistics header after a task run."""

import re
import unicodedata

from PIL import Image, ImageOps

from aoe2_pilot.adapters.aoe2.action_gate import Blocked, guarded_input
from aoe2_pilot.adapters.windows.ocr import read_text_lines


_RESULT_HEADINGS = {
    "您获胜了": "victory",
    "您已经输了": "defeat",
    "youarevictorious": "victory",
    "youhavebeendefeated": "defeat",
}
_MEDAL_LABELS = {
    label: tier for tier, labels in (
        ("gold", ("gold", "goldmedal", "金牌", "黄金", "黄金勋章")),
        ("silver", ("silver", "silvermedal", "银牌", "白银", "白银勋章")),
        ("bronze", ("bronze", "bronzemedal", "铜牌", "青铜", "青铜勋章")),
    ) for label in labels
}
_MEDAL_PREFIX = re.compile(r"^(?:(?:您|你)?(?:已)?(?:获得|赢得|荣获)(?:了)?(?:一枚|一块)?|本局奖牌|"
                           r"you(?:have)?(?:earned|won|received)(?:a|the)?|medal(?:earned|awarded))")
_STATISTICS_HEADING = re.compile(r"^(?:统\s*计|統\s*計|statistics)(?:$|\s*(?:时\s*间|時\s*間|time)\s*[:;])",
                                 re.IGNORECASE)
_STATISTICS_CLOCK = re.compile(r"(?:时\s*间|時\s*間|\btime)\s*[:;]\s*([0-9]{1,3}(?:\s*[:;]\s*[0-5][0-9]){1,2})"
                               r"(?!\s*[:;]|[0-9])", re.IGNORECASE)
_STATISTICS_CLOCK_FIELD = re.compile(r"([0-9]{1,3})(?:\s*[:;]\s*|\s+)([0-5][0-9])(?:\s*[:;]\s*|\s+)([0-5][0-9])")
_READ_ERRORS = (OSError, RuntimeError, ValueError)
_RESULT_IMAGE = "task-result.jpg"
_STATISTICS_IMAGE = "task-statistics.png"
_LEGACY_STATISTICS_IMAGE = "task-statistics.jpg"


def normalized_label(line):
    return "".join(char for char in unicodedata.normalize("NFKC", line).casefold() if char.isalnum())


def medal_evidence(lines, *, result_banner=False):
    matches = {}
    for line in lines:
        label = normalized_label(line)
        award = _MEDAL_PREFIX.match(label)
        if (award or result_banner) and (tier := _MEDAL_LABELS.get(label[award.end():] if award else label)):
            matches[tier] = line
    if len(matches) != 1:
        return {}
    tier, text = next(iter(matches.items()))
    return dict(medal_awarded=tier, medal_text=text)


def banner_evidence(lines):
    headings = {status: line for line in lines if (status := _RESULT_HEADINGS.get(normalized_label(line)))}
    if len(headings) != 1:
        return None
    status, heading = next(iter(headings.items()))
    medals = medal_evidence(lines, result_banner=True) if status == "victory" else {}
    return dict(status=status, source="game_result_banner", heading=heading, **medals)


def clock_seconds(parts):
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def statistics_evidence(lines, *, clock_lines=()):
    # The statistics title identifies this clock even if no result banner is available.
    lines = [unicodedata.normalize("NFKC", line).strip() for line in lines]
    if not any(_STATISTICS_HEADING.match(line) for line in lines):
        return {}
    # Windows OCR sometimes splits the two digits of a clock field into words.
    text = "\n".join(re.sub(r"(?<=[0-9])\s+(?=[0-9])", "", line) for line in lines)
    clocks = {clock_seconds(re.split(r"[:;]", match[1])) for match in _STATISTICS_CLOCK.finditer(text)}
    if not clocks:
        clocks = {clock_seconds(match.groups()) for line in clock_lines
                  if (match := _STATISTICS_CLOCK_FIELD.fullmatch(unicodedata.normalize("NFKC", line).strip()))}
    result = medal_evidence(lines)
    if len(clocks) == 1:
        result.update(settlement_game_s=clocks.pop(), settlement_source="game_statistics")
    return result


def result_panel(image):
    width, height = image.size
    return image.crop((width // 8, height // 3, width * 7 // 8, height * 3 // 4))


def save_evidence(image, output, filename, result, *, key="image"):
    options = {"quality": 88} if filename.endswith(".jpg") else {}
    try:
        image.convert("RGB").save(output / filename, **options)
    except OSError as error:
        result[f"{key}_error"] = str(error)
    else:
        result[key] = filename


def read_statistics_header(header):
    lines = read_text_lines(header)
    result = statistics_evidence(lines)
    if "settlement_game_s" in result:
        return result

    # The parchment decorations interfere with OCR of the small title and time on some window sizes.
    width, height = header.size
    title = header.crop((round(.45 * width), round(.515 * height), round(.55 * width), round(.66 * height)))
    title = title.resize((3 * title.width, 3 * title.height), Image.Resampling.LANCZOS)
    lines = (*lines, *read_text_lines(title))
    if not any(_STATISTICS_HEADING.match(unicodedata.normalize("NFKC", line).strip()) for line in lines):
        return result
    clock = header.crop((round(.755 * width), round(.445 * height), round(.837 * width), round(.615 * height)))
    clock = ImageOps.autocontrast(clock.convert("L"), cutoff=1)
    clock = clock.resize((3 * clock.width, 3 * clock.height), Image.Resampling.LANCZOS)
    clock = ImageOps.expand(clock, border=8, fill=255)
    return statistics_evidence(lines, clock_lines=read_text_lines(clock))


def read_statistics(image, output, *, retain_unread=False):
    width, height = image.size
    header = image.crop((0, 0, width, height // 5))
    try:
        result = read_statistics_header(header)
    except _READ_ERRORS as error:
        if not retain_unread:
            raise
        result = dict(statistics_read_error=str(error))
    if result or retain_unread:
        save_evidence(header, output, _STATISTICS_IMAGE, result, key="statistics_image")
    return result


def continue_button(image):
    width, height = image.size
    label = image.crop((round(.42 * width), round(.65 * height), round(.58 * width), round(.686 * height)))
    # The native button label can be too small for Windows OCR.
    label = label.resize((2 * label.width, 2 * label.height), Image.Resampling.LANCZOS)
    return any(normalized_label(line) in ("继续", "繼續", "continue") for line in read_text_lines(label))


def observe_statistics(output, capture, same_window, captured, outcome, *, clock, clicker):
    def confirm_button(_, fresh_image):
        result = banner_evidence(read_text_lines(result_panel(fresh_image)))
        if result is None or result["status"] != outcome["status"] or not continue_button(fresh_image):
            raise Blocked("result_continue_unconfirmed")
        width, height = fresh_image.size
        return width // 2, round(.668 * height)

    statistics = {}
    try:
        receipt, _ = guarded_input(clock=clock, captured=captured, expires_at=captured.captured_at + 8,
                                   recapture=capture, clicker=clicker, action="left_click", resolve_point=confirm_button)
        if receipt.status == "rejected":
            return dict(statistics_read_error=receipt.code)
        # Inspect the result of a sent or uncertain click, without sending it again.
        for delay in (.4, .8, 1.2):
            clock.sleep(delay)
            _, frame, *_, fresh = capture(foreground_timeout_seconds=0, capture_timeout_seconds=2)
            if not same_window(fresh.window):
                return dict(statistics_read_error="window_changed")
            reading = read_statistics(frame, output, retain_unread=True)
            statistics = merge_result_readings(statistics, reading)
            if "settlement_game_s" in statistics:
                return statistics
    except Blocked as error:
        return dict(statistics_read_error=error.reason)
    except (OSError, RuntimeError, ValueError, TimeoutError) as error:
        return dict(statistics_read_error=str(error))
    statistics.setdefault("statistics_read_error", "statistics_clock_unconfirmed")
    return statistics


def observe_task_result(output, capture, same_window, *, clock, clicker):
    """Capture a terminal frame without relying on a fresh XS sample."""
    try:
        _, image, *_, captured = capture()
    except Exception as error:
        return None, dict(status="unknown", capture_error=str(error))
    if not same_window(captured.window):
        return None, dict(status="unknown", reason="window_changed")
    try:
        result = read_task_result(image, output)
        if result is None:
            return image, dict(status="unknown", **read_statistics(image, output))
    except _READ_ERRORS as error:
        return image, dict(status="unknown", read_error=str(error))
    statistics = observe_statistics(output, capture, same_window, captured, result,
                                    clock=clock, clicker=clicker)
    return image, merge_result_readings(result, statistics)


def read_task_result(image, output):
    """Retain the recognized part of the result screen for offline review."""
    banner = result_panel(image)
    result = banner_evidence(read_text_lines(banner))
    if result:
        save_evidence(banner, output, _RESULT_IMAGE, result)
    return result


def merge_result_readings(result, statistics):
    combined = dict(result, **statistics)
    if "settlement_game_s" in statistics:
        combined.pop("statistics_read_error", None)
    old_medal, new_medal = result.get("medal_awarded"), statistics.get("medal_awarded")
    if combined.get("medal_read_error") or (old_medal and new_medal and old_medal != new_medal):
        combined.pop("medal_awarded", None)
        combined.pop("medal_text", None)
        combined["medal_read_error"] = "conflicting_screen_readings"
    return combined


def replay_task_result(output, recorded):
    """Recover screen evidence from saved crops without changing the journal."""
    result = dict(recorded or {"status": "unknown"})
    if not result.get("medal_awarded") and not result.get("medal_read_error"):
        try:
            with Image.open(output / _RESULT_IMAGE) as banner:
                reading = banner_evidence(read_text_lines(banner))
            if reading and result["status"] in ("unknown", reading["status"]):
                result.update(reading, image=_RESULT_IMAGE)
        except _READ_ERRORS:
            pass
    if result.get("settlement_game_s") is None or not (result.get("medal_awarded") or result.get("medal_read_error")):
        try:
            path = output / _STATISTICS_IMAGE
            if not path.is_file():
                path = output / _LEGACY_STATISTICS_IMAGE
            with Image.open(path) as header:
                statistics = read_statistics_header(header)
            if result.get("settlement_game_s") is not None:
                statistics.pop("settlement_game_s", None)
                statistics.pop("settlement_source", None)
            if statistics:
                result = merge_result_readings(result, dict(statistics, statistics_image=path.name))
        except _READ_ERRORS:
            pass
    return result
