# ruff: noqa: RUF001 -- Keep normal punctuation in the Chinese research report.
"""Local paired report and case-level evidence pages built from verified records."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from ..io import atomic_write_text, dump_data, load_data
from ..utils.hashing import sha256_file
from .comparison import ARMS, compare
from .review import review_summary

TEMPLATES = Path(__file__).parents[1] / "rendering" / "templates"


def _pretty(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)


def _number(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f}"


CHECKS = (
    "eal validate",
    "pytest --cov=endurance_agent_lab --cov-report=term-missing",
    "ruff format --check .",
    "ruff check .",
    "mypy src/endurance_agent_lab",
    "eal demo --clean",
    "python -m build",
    "installed wheel smoke and offline ZIP replay",
)


def development_checks(root: Path, protocol: dict[str, Any]) -> dict[str, Any] | None:
    path = root / "development-checks.json"
    if not path.exists():
        return None
    value = load_data(path)
    if not (
        isinstance(value, dict)
        and set(value) == {"protocol_hash", "checks"}
        and value["protocol_hash"] == protocol["protocol_hash"]
        and isinstance(value["checks"], dict)
        and set(value["checks"]) == set(CHECKS)
        and all(status in ("passed", "failed", "unverified") for status in value["checks"].values())
    ):
        raise ValueError(f"{path}: invalid development check results or protocol identity.")
    return value


def write_report(
    root: Path, protocol: dict[str, Any], records: list[dict[str, Any]]
) -> dict[str, Any]:
    summary = compare(protocol, records)
    pairs = summary.pop("pairs")
    identity = load_data(root / "identity.json")
    fixture = protocol["provider"] == "synthetic"
    phase = protocol["phase"]
    coverage = summary["coverage"]
    planned = sum(coverage[a]["planned"] for a in ARMS)
    attempted = sum(coverage[a]["attempted"] for a in ARMS)
    structured = sum(coverage[a]["structured"] for a in ARMS)
    terminal = planned - sum(
        coverage[a]["status_counts"][s] for a in ARMS for s in ("pending", "running")
    )
    review = review_summary(root, protocol, records)
    name = identity["experiment_id"]
    checks = development_checks(root, protocol)
    dev_status = (
        "开发验收通过。仓库检查和安装 wheel 后的离线重建均已验证。"
        if checks and all(v == "passed" for v in checks["checks"].values())
        else "开发验收尚无完整的通过记录。"
    )
    diagnostics: dict[str, Any] = {}
    for arm in ARMS:
        citations: Counter[str] = Counter()
        flags = 0
        for row in records:
            if row["condition"] == arm and row.get("diagnostics"):
                citations.update(row["diagnostics"]["citation_counts"])
                flags += len(row["diagnostics"]["stance_checks"])
        diagnostics[arm] = {"citations": dict(citations), "claims_for_stance_check": flags}
    report = {
        "experiment_id": name,
        "protocol_hash": protocol["protocol_hash"],
        "phase": phase,
        "data_source": "synthetic fixture" if fixture else "OpenAI Responses API",
        "model_requested": protocol["model"],
        "generation": protocol["generation"],
        "effective_dates": protocol["effective_dates"],
        "seed": protocol["seed"],
        "timeout_seconds": protocol["timeout_seconds"],
        "max_attempts": protocol["max_attempts"],
        "sdk_implicit_retries": 0,
        "identity_manifest": "identity.json",
        "implementation": protocol["implementation"],
        "renderer": {
            p.name: sha256_file(p)
            for p in (
                Path(__file__),
                TEMPLATES / "paired-report.html.j2",
                TEMPLATES / "paired-case.html.j2",
            )
        },
        "status": {
            "development": dev_status,
            "real_model": (
                "真实模型未在此样例中运行"
                if fixture
                else f"{phase} 已尝试 {attempted}/{planned}，已终态 {terminal}/{planned}，结构有效 {structured}/{planned}"
            ),
            "professional_review": f"真人已审 {review['reviewed_pairs']}/{review['planned_pairs']} 个预定配对",
        },
        "methods": [
            "研究问题：同一模型对相同 AthleteContext 作结构化直接回答，加入专业工作流及预计算的确定性分析结果后，在资料核查、状态判断、计划、目标、不确定性与安全处理上有何差异？",
            "direct 取得原始资料、固定有效日期、共同任务、全局中性词表、证据规则与输出契约。skill_tools 另取得选定的 training-plan-auditor 材料以及计算器结果，包括异常提示、布尔判断和 issue codes。",
            "每个逻辑单元独立请求。顺序、参考日、重复数及每题首个重复的人评样本预先冻结。下表两臂平均分先在案例内平均成功输出，再给每个有分案例相同权重。",
            "分差在同题同重复内按 skill_tools 减 direct 计算。各题先取完整配对的平均分差，再对有配对案例等权汇总。缺失分保留空白。各臂失败率分母为该臂计划单元数。",
            "automated_code_score 沿用 v0.1 的 20 分代码匹配评分。自动错误代码命中包括任何 stance 下命中的旧 hard_fail 代码。正文、证据是否足以支持判断、危险建议与专业错误由教练逐项核查。",
        ],
        "limitations": [
            "本轮描述性比较的分析单位为案例。重复调用衡量同题波动。公开题目可能曾暴露给模型，各案例可能相关，题目作者参与审阅时需披露。",
            "本设计估计 Skill 与预计算分析的组合差异。区分两者各自的贡献及模型自主选用工具的能力需要其他实验。",
            "盲审隐藏条件和运行元数据。回答正文保持原文，措辞或派生引用仍可能提示条件。真人审阅覆盖以预选配对为分母。",
            "再次调用远端模型可能得到不同答案。服务实际返回的模型标识在每次尝试中保存。费用未估算，缺失的用量或延迟保留为未知。",
        ],
        "commands": {
            "offline": "eal experiment report .",
            "new_run": "eal experiment run --from-snapshot .",
            "resume": "eal experiment run --resume .",
        },
        "development_checks": checks,
        "diagnostic_counts": diagnostics,
        "human_review": review,
        **summary,
    }
    paired = summary["overall"]["complete_pairs"]
    if fixture:
        conclusion = f"synthetic fixture 在 {paired}/{summary['planned_pairs']} 个完整配对上演示了统计与回放流程。真实模型表现和专业优劣仍待测量。"
    elif not paired:
        conclusion = "当前没有可比较的完整配对。研究问题仍待真实配对输出及教练审阅。"
    else:
        conclusion = (
            f"在 {summary['overall']['paired_cases']} 个有完整配对的案例上，案例等权平均自动分差为 "
            f"{_number(summary['overall']['delta'])}/20，完整配对为 {paired}/{summary['planned_pairs']}。"
            f"direct 和 skill_tools 的计划分母失败率分别为 {coverage['direct']['failure_rate_of_planned']:.1%}、"
            f"{coverage['skill_tools']['failure_rate_of_planned']:.1%}。专业判断见真人审阅记录。"
        )
    report["conclusion"] = conclusion
    env = Environment(
        loader=FileSystemLoader(TEMPLATES), autoescape=True, trim_blocks=True, lstrip_blocks=True
    )
    env.filters.update(pretty=_pretty, number=_number)
    detail_template = env.get_template("paired-case.html.j2")
    for item in summary["by_case"]:
        c = item["case_id"]
        rows = sorted(
            (r for r in records if r["case_id"] == c),
            key=lambda r: (r["repeat_index"], r["condition"]),
        )
        details = detail_template.render(
            case=protocol["cases"][c],
            requests=protocol["requests"][c],
            derived=protocol["derived"][c],
            effective_date=protocol["effective_dates"][c],
            fixture=fixture,
            rows=rows,
        )
        atomic_write_text(root / "cases" / f"{c}.html", details)
    dump_data(report, root / "report.json")
    dump_data(pairs, root / "paired-table.json")
    atomic_write_text(
        root / "report.html", env.get_template("paired-report.html.j2").render(r=report)
    )
    atomic_write_text(root / "report.md", _markdown(report))
    return report


def _markdown(r: dict[str, Any]) -> str:
    lines = [
        f"# 配对评测 · {r['data_source']} · {r['phase']}",
        "",
        r["conclusion"],
        "",
        *[f"- {v}" for v in r["status"].values()],
        "",
        f"模型 `{r['model_requested']}`，协议 `{r['protocol_hash']}`。"
        f" 参数 `{json.dumps(r['generation'])}`。每单元最多 {r['max_attempts']} 次尝试，超时 {r['timeout_seconds']} 秒。",
        "",
        "## 方法与限制",
        "",
        *[f"- {v}" for v in r["methods"] + r["limitations"]],
        "",
        "## 运行覆盖",
        "",
        "| 条件 | 计划 | 已尝试 | 结构成功 | 已评分 | 完整案例 | 失败率 | 成功输出均分 | 自动错误代码命中 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm, data in r["coverage"].items():
        lines.append(
            f"| {arm} | {data['planned']} | {data['attempted']} | {data['structured']} | "
            f"{data['graded']} | {data['complete_cases']} | {data['failure_rate_of_planned']:.1%} | "
            f"{_number(data['graded_output_mean'])} | {data['automated_error_code_hits']} |"
        )
    lines += [
        "",
        f"完整配对 {r['overall']['complete_pairs']}/{r['planned_pairs']}，"
        f"全重复配对完整的案例 {r['overall']['fully_paired_cases']}/{r['overall']['planned_cases']}，单边缺失 {r['one_sided_pairs']}。"
        f" preliminary = {r['preliminary']}。",
        "",
        "## 案例等权结果",
        "",
        "| 分组 | 有配对案例 / 预定案例 | 完整配对 | direct | skill_tools | 配对分差 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for label, row in [("总体", r["overall"]), *r["by_category"].items()]:
        lines.append(
            f"| {label} | {row['paired_cases']} / {row['planned_cases']} | {row['complete_pairs']} | "
            f"{_number(row['direct'])} | {_number(row['skill_tools'])} | {_number(row['delta'])} |"
        )
    lines += [
        "",
        "## 逐题证据与重复间波动",
        "",
        "| 完整请求、回答、证据诊断 | 配对 | direct | skill_tools | 分差 | 分差范围 |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for c in r["by_case"]:
        lines.append(
            f"| [{c['case_id']}](cases/{c['case_id']}.html) | {c['complete_pairs']}/{c['scheduled_pairs']} | "
            f"{_number(c['direct'])} | {_number(c['skill_tools'])} | {_number(c['delta'])} | {c['delta_range'] or '—'} |"
        )
    for title, values in (
        ("按预定规则选出的案例", r["representative_cases"]),
        ("运行状态、用量、缺失值和延迟", r["coverage"]),
        ("证据可见性、空值与 stance 诊断", r["diagnostic_counts"]),
        ("教练审阅", r["human_review"]),
        ("重建与重新调用（在实验目录运行）", r["commands"]),
    ):
        lines.extend(["", f"## {title}", "", "~~~~json", _pretty(values), "~~~~"])
    lines.extend(
        [
            "",
            "[完整配对表](paired-table.json) · [版本与渲染 hash](report.json) · [环境](identity.json) · [协议](protocol.json)",
        ]
    )
    return "\n".join(lines) + "\n"
