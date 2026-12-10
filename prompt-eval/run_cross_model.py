"""跨模型横评：同一套 prompt + 同一套 cases，逐模型跑，出 JSON + MD（47 号工单）。

用法：
  python run_cross_model.py                       # 读 models.json，跑全部模型
  python run_cross_model.py --models other.json   # 指定清单文件
  python run_cross_model.py --only deepseek-v3.2  # 只跑其中一个
  python run_cross_model.py --self-check          # 管道自检（离线模拟，⛔ 不是模型成绩）
  python run_cross_model.py --date 2026-11-28     # 指定输出文件名日期

models.json 格式（⛔ 不含任何 key）：
{
  "prompt": "prompts/v3.md",
  "models": [
    {"id": "deepseek-v3.2", "label": "DeepSeek-V3.2",
     "base_url": "http://127.0.0.1:20128/v1", "model": "deepseek-ai/DeepSeek-V3.2",
     "note": "基线：2026-10-29 实测 12/25"}
  ]
}
密钥只从环境变量读（AGENT_API_KEY / OPENAI_API_KEY），⛔ 绝不写进 models.json 或代码。

🔴 判据局限（本产出的第一性质，写进 JSON 与 MD）：打分是关键词子串命中，
   真模型的同义改写会被判"未通过"（如「索引变大」对「词表扩充」）。
   因此本横评只能说明「同一判据在不同模型上的通过率」，**不是模型能力排名**。

零第三方依赖：只用 Python 标准库。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from backend import BackendError, OfflineSimModel, OpenAICompatModel
from run import (DEFAULT_PROMPT, OUT_DIR, ROOT, _CATEGORY_NAMES, evaluate,
                 load_cases, load_prompt)
from scorer import score_all

MODELS_FILE = ROOT / "models.json"
CASES_PATH = ROOT / "cases" / "cases.json"

LIMITATION = (
    "判据是关键词子串命中，会被同义改写误判（如「词表扩充」≠「索引变大」）。"
    "本结果只说明同一判据在不同模型上的通过率，不是模型能力排名。"
)

# 密钥只从这两个环境变量读；models.json 只能覆盖 base_url / model，不许出现 key
_ENV_KEYS = ("AGENT_API_KEY", "OPENAI_API_KEY")


def load_models(path: Path) -> dict:
    """读模型清单。缺 fields / 条目不是对象 → 明确报错。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    models = data.get("models")
    if not isinstance(models, list) or not models:
        raise ValueError(f"models.json 里没有 models 数组: {path}")
    for i, m in enumerate(models):
        if not isinstance(m, dict) or not m.get("id"):
            raise ValueError(f"models[{i}] 不是对象或缺少 id")
        if _looks_like_secret(m):
            raise ValueError(
                f"models[{i}] 疑似写了密钥——密钥只许走环境变量，不许落进 models.json")
    return data


def _looks_like_secret(entry: dict) -> bool:
    """粗检：字段名含 key/token/secret，或值像 sk-xxx 这类密钥。"""
    for k, v in entry.items():
        if isinstance(v, str) and any(t in k.lower() for t in ("api_key", "apikey", "token", "secret")):
            return True
        if isinstance(v, str) and v.startswith("sk-"):
            return True
    return False


@contextmanager
def temp_env(overrides: dict[str, str]):
    """临时设置环境变量，退出时原样恢复（不污染进程）。"""
    old = {k: os.environ.get(k) for k in overrides}
    try:
        for k, v in overrides.items():
            os.environ[k] = v
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def run_one(entry: dict, system: str, cases: list[dict]) -> dict:
    """跑一个模型，返回结果条目。任何后端错误都降级为 failed + 原因，不中断整轮。"""
    base = {
        "id": entry["id"],
        "label": entry.get("label") or entry["id"],
        "base_url": entry.get("base_url") or os.environ.get("AGENT_BASE_URL") or "(未设置)",
        "model": entry.get("model") or os.environ.get("AGENT_MODEL") or "(未设置)",
        "note": entry.get("note") or "",
    }
    if not entry.get("model") and not os.environ.get("AGENT_MODEL"):
        return {**base, "status": "skipped",
                "reason": "未配置模型名（models.json 的 model 或环境变量 AGENT_MODEL 为空）"}
    if not any(os.environ.get(k) for k in _ENV_KEYS):
        return {**base, "status": "skipped",
                "reason": "无密钥（AGENT_API_KEY / OPENAI_API_KEY 均未设置）"}

    overrides = {}
    if entry.get("base_url"):
        overrides["AGENT_BASE_URL"] = entry["base_url"]
    if entry.get("model"):
        overrides["AGENT_MODEL"] = entry["model"]

    t0 = time.perf_counter()
    try:
        with temp_env(overrides):
            model = OpenAICompatModel()
            summary = evaluate(system, cases, model)
    except BackendError as exc:
        return {**base, "status": "failed", "reason": str(exc),
                "elapsed_s": round(time.perf_counter() - t0, 2)}
    except Exception as exc:  # 兜底：编码/未知异常也不许吞成"跑通"
        return {**base, "status": "failed", "reason": f"{type(exc).__name__}: {exc}",
                "elapsed_s": round(time.perf_counter() - t0, 2)}

    return {
        **base, "status": "ok",
        "passed": summary["passed"], "total": summary["total"],
        "rate": round(summary["rate"], 4),
        "per_case": summary["per_case"],
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }


def render_md(payload: dict) -> str:
    """汇总表 + 逐用例矩阵。失败的模型在矩阵里显示 —。"""
    lines = [
        f"# 跨模型横评 · {payload['date']}",
        "",
        f"- prompt：`{payload['prompt']}`",
        f"- 用例：{payload['cases_total']} 条（"
        + " / ".join(f"{v} {payload['category_counts'][k]}"
                     for k, v in _CATEGORY_NAMES.items()) + "）",
        "- 判据：关键词子串命中（`scorer.check_assertions`），与既有基线同一套",
        f"- 🔴 **局限**：{payload['limitation']}",
        "",
        "## 汇总",
        "",
        "| 模型 | 状态 | 通过 | 通过率 | 耗时 | 说明 |",
        "|---|---|---|---|---|---|",
    ]
    for m in payload["models"]:
        if m["status"] == "ok":
            lines.append(f"| {m['label']} | ✅ 已跑 | {m['passed']}/{m['total']} "
                         f"| {m['rate']:.0%} | {m['elapsed_s']}s | {m['note']} |")
        else:
            lines.append(f"| {m['label']} | {'⏭️ 未跑' if m['status'] == 'skipped' else '❌ 失败'} "
                         f"| — | — | — | {m['reason']} |")

    ran = [m for m in payload["models"] if m["status"] == "ok"]
    if ran:
        lines += ["", "## 逐用例通过矩阵", "",
                  "| 用例 | " + " | ".join(m["label"] for m in ran) + " |",
                  "|---" * (len(ran) + 1) + "|"]
        ids = [pc["id"] for pc in ran[0]["per_case"]]
        for i, cid in enumerate(ids):
            marks = ["✔" if m["per_case"][i]["passed"] else "✗" for m in ran]
            lines.append(f"| {cid} | " + " | ".join(marks) + " |")
    else:
        lines += ["", "## 逐用例通过矩阵", "",
                  "（本轮没有模型跑通，无矩阵可出。未跑原因见上表，⛔ 不编造分数。）"]
    lines.append("")
    return "\n".join(lines)


def render_selfcheck_md(payload: dict, summary: dict, cases: list[dict]) -> str:
    """管道自检报告：明确标注「离线模拟、不是模型成绩」。"""
    lines = [
        f"# 跨模型横评 · 管道自检 · {payload['date']}",
        "",
        "> ⛔ **这不是模型横评成绩。** 这是用离线确定性模拟（OfflineSimModel）"
        "验证「读清单 → 跑用例 → 打分 → 出 JSON/MD」的管道可用，不代表任何真实 LLM。",
        "",
        f"- prompt：`{payload['prompt']}`",
        f"- 用例：{summary['total']} 条",
        f"- 通过：{summary['passed']}/{summary['total']} = {summary['rate']:.0%}（离线模拟）",
        f"- 🔴 局限：{LIMITATION}",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="跨模型横评：同一 prompt + 同一 cases，逐模型跑")
    ap.add_argument("--models", type=Path, default=MODELS_FILE, help="模型清单（默认 models.json）")
    ap.add_argument("--only", help="只跑指定 id 的模型")
    ap.add_argument("--self-check", action="store_true",
                    help="管道自检：离线模拟跑一遍（不是模型成绩，单独出文件）")
    ap.add_argument("--date", help="输出文件名日期（默认今天，YYYY-MM-DD）")
    args = ap.parse_args(argv)

    date = args.date or datetime.now().strftime("%Y-%m-%d")
    prompt_rel = "prompts/v3.md"
    system = load_prompt(DEFAULT_PROMPT)
    cases = load_cases(CASES_PATH)
    OUT_DIR.mkdir(exist_ok=True)

    if args.self_check:
        summary = score_all(cases, [OfflineSimModel().chat(system, c["input"]) for c in cases])
        payload = {"date": date, "prompt": prompt_rel, "cases_total": len(cases),
                   "limitation": LIMITATION, "mode": "self-check",
                   "summary": {k: summary[k] for k in ("passed", "total", "rate")}}
        (OUT_DIR / f"cross_model_{date}_selfcheck.json").write_text(
            json.dumps({**payload, "per_case": summary["per_case"]}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        md = render_selfcheck_md(payload, summary, cases)
        (OUT_DIR / f"cross_model_{date}_selfcheck.md").write_text(md, encoding="utf-8")
        print(md)
        print(f"自检报告已写入: {OUT_DIR / f'cross_model_{date}_selfcheck.md'}")
        return 0

    cfg = load_models(args.models)
    if cfg.get("prompt"):
        prompt_rel = cfg["prompt"]
        system = load_prompt(ROOT / cfg["prompt"])
    entries = cfg["models"]
    if args.only:
        entries = [m for m in entries if m["id"] == args.only]
        if not entries:
            raise ValueError(f"models.json 里没有 id={args.only}")

    results = []
    for entry in entries:
        print(f"→ {entry['id']} ...", flush=True)
        r = run_one(entry, system, cases)
        print(f"  {r['status']}: "
              + (f"{r.get('passed')}/{r.get('total')}" if r["status"] == "ok" else r.get("reason", "")))
        results.append(r)

    cat_counts = {c: sum(1 for x in cases if x["category"] == c) for c in _CATEGORY_NAMES}
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "date": date, "prompt": prompt_rel, "cases_total": len(cases),
        "category_counts": cat_counts, "limitation": LIMITATION,
        "models": results,
        "scorer": "scorer.check_assertions（关键词子串命中；本轮不改判据）",
    }
    json_path = OUT_DIR / f"cross_model_{date}.json"
    md_path = OUT_DIR / f"cross_model_{date}.md"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    md = render_md(payload)
    md_path.write_text(md, encoding="utf-8")
    print()
    print(md)
    print(f"原始结果: {json_path}")
    print(f"对比报告: {md_path}")
    ran = sum(1 for r in results if r["status"] == "ok")
    print(f"跑通 {ran}/{len(results)} 个模型；未跑/失败的都写了原因，无编造分数。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, FileNotFoundError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        sys.exit(2)
