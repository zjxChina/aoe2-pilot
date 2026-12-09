"""Provide the lesson's objectives, progress and teaching panel."""

import json
import re
import unicodedata

import numpy as np
from PIL import Image

from ..trials.feudal_goal import CASTLE_TOOL, RESEARCH_TOOL, opening_tool_instructions
from ..trials.task_mode import action_options, actions_for_tasks, task_progress, task_training_progress, upgrade_food_reserve
from .production import production_summary
from .production_rally import production_rallies


TASK_GUIDE = """
第 3 张图放大右上角原版任务栏，教学字幕见主画面。在同一个 JSON 顶层先写 screen_tasks，再提交动作或短批次。
screen_tasks 按行照录任务原文和数字，例如 [{"text":"任务栏中实际显示的一行","mark":"plain"}]。mark 描述可见标记，绿色文字或划线写 green，打勾写 checked，普通白字且未勾写 plain，看不清标记写 unclear。任务栏遮挡或无法读全时写 screen_tasks:null。同轮查阅后可沿用刚才的读数。
mark 取本帧画面上的颜色、划线或勾选。screen_green_strikes 是本帧直接读到的绿色划线数，与任务行数相同表示各行均有完成标记。用 task_progress.last_screen_read 回看上次读数，用 tasks 核对游戏遥测。库存、在研状态和屏幕完成标记可以同时保留。教学字幕和升级前置供选择做法。
岗位计数的 screen_current/screen_target 是任务栏实读。workers_observed_at_least 是另行观察到的在岗人数下界。任务栏计数已够时，无需为该计数再增加人手；关卡结算仍以游戏为准。
task_actions 说明哪些动作可能推进已知任务。造房、建设交付点和其他合法准备动作仍可用通用工具提交，顺序、人手和选址由你决定。
upgrade_food_reserve 出现时，生产工具为关卡的未受理升级保留实际所需食物。额外出村须在付费后仍保有这笔食物。"""

PANEL_MARKS = {"green": True, "checked": True, "plain": False, "unclear": None}


def task_instructions(profile):
    objective = "唯一目标是完成游戏右侧任务栏列出的任务。"
    if profile.target_medal is not None:
        medal = {"gold": "金牌", "silver": "银牌", "bronze": "铜牌"}[profile.target_medal]
        minutes, seconds = divmod(dict(profile.medal_deadlines)[profile.target_medal], 60)
        objective = (f"唯一目标是在游戏时钟 {minutes:02}:{seconds:02} 前完成右侧任务，"
                     f"争取官方结算授予{medal}或更高奖牌。")
    scoring = "获奖以游戏结算为准。" if profile.target_medal else "奖牌倒计时供安排节奏参考，获奖以游戏结算为准。"
    research = RESEARCH_TOOL + CASTLE_TOOL if any(task.key == "castle" for task in profile.objectives) else RESEARCH_TOOL
    return (f"你正在玩《帝国时代 II：决定版》的 {profile.name}。{objective}"
            "按原版任务栏的项目和勾选推进，使用游戏遥测核对进度。"
            f"{scoring}\n"
            + TASK_GUIDE + (f"\n可选的教学参考。{profile.guidance}" if profile.guidance else "")
            + opening_tool_instructions(research=research))


def tutorial_panel(image):
    """Keep task text and completion marks legible at the model's image size."""
    width, height = image.size
    panel = image.crop((width * 2 // 3, height // 12, width, height * 9 // 20))
    scale = min(2, 900 / panel.width, 540 / panel.height)
    return panel.resize((round(panel.width * scale), round(panel.height * scale)), Image.Resampling.LANCZOS)


def task_green_strikes(image):
    """Confirm a stack of evenly spaced green strike-throughs on the dark task panel."""
    width, height = image.size
    top = height // 9
    region = image.convert("RGB").crop((width * 5 // 6, top, width, height * 2 // 5))
    line_width = max(15, width // 45)
    if region.width < line_width or region.height == 0:
        return None
    red, green, blue = np.moveaxis(np.asarray(region, dtype=np.int16), -1, 0)
    green_ink = (green >= 132) & (green - red >= 70) & (green - blue >= 70)
    dark_panel = ((red < 130) & (blue < 130)).mean(axis=1) >= 0.60
    counts = np.pad(green_ink, ((0, 0), (1, 0))).cumsum(axis=1)
    windows = counts[:, line_width:] - counts[:, :-line_width]
    rows = np.flatnonzero(dark_panel & (windows.max(axis=1) >= 0.85 * line_width))
    bands = np.split(rows, np.flatnonzero(np.diff(rows) > 2) + 1)
    if len(bands) < 3:
        return None
    centers = np.array([band.mean() + top for band in bands])
    spacing = np.diff(centers)
    pitch = float(np.median(spacing))
    if (centers[0] > height * 0.165 or not height * 0.010 <= pitch <= height * 0.035
            or np.max(np.abs(spacing - pitch)) > max(2, pitch / 5)):
        return None
    return len(bands)


def read_task_panel(profile, answer, game_s, *, green_strikes=None):
    """Match the model's reading of the current panel to known objectives."""
    entries = answer.get("screen_tasks") if isinstance(answer, dict) else None
    if not isinstance(entries, list) or not entries:
        return None
    rows = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("text"), str) or not entry["text"].strip():
            return None
        mark = entry.get("mark")
        if mark is None:
            checked = entry.get("checked")
            if checked is not None and type(checked) is not bool:
                return None
        elif isinstance(mark, str) and mark in PANEL_MARKS:
            checked = PANEL_MARKS[mark]
        else:
            return None
        text = entry["text"].strip()
        normalized = "".join(unicodedata.normalize("NFKC", text).split()).strip("+✓✔☑☐□。.!！")
        row = dict(text=text, checked=checked)
        if mark is not None:
            row["mark"] = mark
        for task in profile.objectives:
            if task.panel_pattern and (match := re.fullmatch(task.panel_pattern, normalized)):
                counts = {key: int(value) for key, value in match.groupdict().items() if value is not None}
                if counts.get("target", 1) > 0:
                    row.update(objective=task.key, **counts)
                break
        rows.append(row)
    panel = dict(game_s=game_s, rows=rows)
    if green_strikes == len(rows):
        for row in rows:
            row["checked"] = True
        panel["screen_green_strikes"] = green_strikes
    return panel


def task_turn_context(profile, snapshot, samples, *, production, foundations, panel=None, green_strikes=None,
                      planned_villager_target=None, progress=None, rally_context=None):
    if profile is None:
        return production_summary(production, planned_villager_target=planned_villager_target,
                                  rally_context=rally_context), {}
    if progress is None:
        progress = task_progress(profile, snapshot, samples, panel=panel)
    remaining = progress["remaining_tasks"]
    training = task_training_progress(profile, production, progress)
    allowed = actions_for_tasks(profile, remaining, training_progress=training)
    rallies = (rally_context or {}).get("production_rallies")
    if rallies is None:
        rallies = production_rallies(snapshot)
    goals = dict(task_progress=progress, task_training_progress=training,
                 task_actions=action_options(allowed, foundations, rally_kinds={row["kind"] for row in rallies},
                                             resource_rally=any("target" in row["destination_fields"] for row in rallies)))
    if reserve := upgrade_food_reserve(profile, snapshot, progress, training):
        goals["upgrade_food_reserve"] = reserve
    if green_strikes is not None:
        goals["screen_green_strikes"] = green_strikes
    visible_training = [counts for key, counts in training.items()
                        if key in remaining or counts["remaining_after_accepted_orders"] == 0]
    heading = ("先从第 3 张图写出本帧的 screen_tasks，再选本轮动作。下方是上次任务栏读数和本轮游戏遥测。"
               if panel is not None else "下方是你自定的阶段任务及其当前进度。")
    lines = (heading + "\n" + production_summary(production, task_training=visible_training,
                                                 planned_villager_target=planned_villager_target,
                                                 rally_context=rally_context)
             + json.dumps(goals, ensure_ascii=False) + "\n")
    return lines, goals
