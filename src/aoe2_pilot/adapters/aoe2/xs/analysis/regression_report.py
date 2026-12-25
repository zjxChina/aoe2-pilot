"""Standalone HTML and machine-readable results for the offline regression command."""

from html import escape
from importlib.resources import files
import json


def pretty(value):
    return escape(json.dumps(value, ensure_ascii=False, indent=2))


def change_table(problem):
    if "error" in problem:
        return f'<pre class="error">{escape(problem["error"])}</pre>'
    rows = "".join(f'<tr><td><code>{escape(item["field"])}</code></td>'
                   f'<td><pre>{pretty(item["before"])}</pre></td><td><pre>{pretty(item["after"])}</pre></td></tr>'
                   for item in problem["changes"])
    return f'<table><thead><tr><th>变化字段</th><th>基线</th><th>本次</th></tr></thead><tbody>{rows}</tbody></table>'


def case_html(case, archive, rows, issues):
    key = escape(case["id"])
    first, last = case["first"], case["last"]
    label = f"第 {first} 轮" if first == last else f"第 {first}–{last} 轮"
    origin = {"saved_decision": "已保存的离线答复", "probe": "构造的对照动作"}.get(case.get("origin"), "原局动作参数")
    badge = '<b class="error">有差异</b>' if issues else '<b>一致</b>'
    parts = [f'<details id="{key}" {"open" if issues else ""}>',
             f'<summary>{badge}<strong>{escape(case["title"])}</strong> {case["run"]} · {label} <code>{key}</code></summary>',
             f'<section><p>{origin} · {escape(archive["run"])}</p>']
    if "staffing_targets" in case:
        parts.append(f'<p>评测用分工目标 <code>{pretty(case["staffing_targets"])}</code></p>')
    for number in range(first, last + 1):
        turn = str(number)
        point = archive["turns"][turn]
        minutes, seconds = divmod(point["game_s"], 60)
        parts.append(f'<h3 id="{key}-{turn}">第 {turn} 轮 · {minutes:02d}:{seconds:02d} '
                     f'<small>actions.jsonl 第 {point["action_line"]} 行 · '
                     f'telemetry.jsonl 第 {point["telemetry_line"]} 行</small></h3>')
        if number in issues:
            parts.append(change_table(issues[number]))
        if turn not in rows:
            parts.append("<p>本场景未完成这一轮。</p>")
            continue
        row = rows[turn]
        staffing = row["assigned"]
        parts.append(f'<p>采食 {staffing["food"]} 人 · 伐木 {staffing["wood"]} 人 · 空闲 {len(row["idle"])} 人'
                     f'　食物 {row["food"]} · 木材 {row["wood"]} · 空田 {len(row["open_farms"])} 块</p>')
        payload = {"观察与预检": row}
        if actions := case.get("batches", {}).get(turn):
            payload = {"固定动作": actions, **payload}
            parts.append('<p>轮初预检　' + '　'.join(escape(a.get("reason_code", a["status"]))
                                                   for a in row.get("actions", [])) + '</p>')
        if point["history"]:
            payload["原局动作记录"] = point["history"]
            parts.append('<p>原局反馈　' + '　'.join(f'{a["game_s"]}s {escape(a["reason_code"])}'
                                                   for a in point["history"]) + '</p>')
        parts.append(f'<details><summary>本轮数据</summary><pre>{pretty(payload)}</pre></details>')
    return "".join(parts) + "</section></details>"


def write_report(output, selected, archives, result, summary):
    output.mkdir(parents=True, exist_ok=True)
    for name, data in (("results.json", result), ("diff.json", summary)):
        (output / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    issues = {}
    for item in summary["issues"]:
        issues.setdefault(item["case"], {})[item["turn"]] = item
    ordered = sorted(selected, key=lambda c: c["id"] not in issues)
    blocks = "".join(case_html(c, archives[c["run"]], result["cases"][c["id"]], issues.get(c["id"], {}))
                     for c in ordered)
    template = files(__package__).joinpath("regression.html").read_text(encoding="utf-8")
    html = (template.replace("__MATCHED__", f"{summary['passed']} / {summary['cases']}")
            .replace("__FAILED__", str(summary["failed"])).replace("__ROUNDS__", str(summary["rounds"]))
            .replace("__BASELINE__", escape(summary["baseline"])).replace("__CASES__", blocks))
    (output / "report.html").write_text(html, encoding="utf-8")
