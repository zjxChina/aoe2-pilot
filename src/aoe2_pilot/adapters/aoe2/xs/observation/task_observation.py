"""Provide the lesson's objectives, progress and teaching panel."""

import json

from ..trials.feudal_goal import opening_tool_instructions
from ..trials.task_mode import action_options, actions_for_tasks, task_progress, task_training_progress


TASK_GUIDE = """
游戏动作以本轮 task_actions 为准。subject 是资源、建筑或科技类型，tasks 列出可能推进的未完成任务。按完工、实际出生和时代变化核对进度，按局势自主选择顺序和人手。
task_training_progress 若显示已受理订单覆盖剩余出生，可利用这段时间推进其他任务。
第 3 张图是任务栏与教学提示的局部图，结合主图确认新出现的提示。"""


def task_instructions(profile):
    objective = "唯一目标是完成游戏右侧任务栏列出的任务。"
    if profile.target_medal is not None:
        medal = {"gold": "金牌", "silver": "银牌", "bronze": "铜牌"}[profile.target_medal]
        minutes, seconds = divmod(dict(profile.medal_deadlines)[profile.target_medal], 60)
        objective = (f"唯一目标是在游戏时钟 {minutes:02}:{seconds:02} 前完成右侧任务，"
                     f"争取官方结算授予{medal}或更高奖牌。")
    scoring = "获奖以游戏结算为准。" if profile.target_medal else "奖牌倒计时供安排节奏参考，获奖以游戏结算为准。"
    return (f"你正在玩《帝国时代 II：决定版》的 {profile.name}。{objective}"
            "按原版任务栏的项目和勾选推进，使用 XS 数据核对进度。若发现无法对应的任务，在 observe 的 reason 记录它。"
            f"{scoring}\n"
            + profile.guidance + TASK_GUIDE + "\n任务编号对应任务栏项目。\n"
            + json.dumps({task.key: task.label for task in profile.objectives}, ensure_ascii=False)
            + opening_tool_instructions())


def tutorial_panel(image):
    """Keep the original task list and central coach subtitle free of map markers."""
    width, height = image.size
    panel = image.crop((width // 4, height // 12, width, height * 9 // 20))
    panel.thumbnail((1200, 450))
    return panel


def task_turn_context(profile, snapshot, samples, *, production, foundations):
    progress = task_progress(profile, snapshot, samples)
    allowed = actions_for_tasks(profile, progress["remaining_tasks"])
    goals = dict(task_progress=progress, task_training_progress=task_training_progress(profile, production),
                 task_actions=action_options(allowed, foundations))
    lines = "关卡进度和可匹配动作。\n" + json.dumps(goals, ensure_ascii=False) + "\n"
    return lines, dict(goals, task_labels={task.key: task.label for task in profile.objectives})
