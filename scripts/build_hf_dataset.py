#!/usr/bin/env python
"""Build and upload the Hugging Face copy of AppSci-Bench's held-out eval cases.

The Hub dataset holds one table per task, built from `tasks/<task>/eval_data/<case>/sample.json`, so
people can browse the cases in the dataset viewer and load them with
`datasets.load_dataset("Uniphore/appsci-bench", "<task>")`. It is a copy of the eval cases only: the
environments, personas, rubrics and graders needed to run the benchmark stay in the GitHub repo.

Two steps, run in order:

    python scripts/build_hf_dataset.py build --out build/hf_dataset
    python scripts/build_hf_dataset.py upload --out build/hf_dataset --repo-id Uniphore/appsci-bench --private

`build` writes `data/<task>/test.parquet` and the dataset card (`README.md`) into `--out`. It reads
only the repo and writes only `--out`, so its output can be checked before anything is published.
`upload` pushes that folder to the Hub with the token from `hf auth login` (or `HF_TOKEN`).

Attached files: an input or expected output may list files by path relative to its case directory.
Text files (txt, md, csv, json, jsonl, yaml) are inlined into the table as `content`. Binary files
(pdf, pptx, docx, xlsx) get `content = null` and keep `repo_path`, their path in the GitHub repo.
Binary files are not uploaded, which also keeps the few files that stay under their source's
license (see THIRD_PARTY_NOTICES.md) out of the Hub copy.

Needs `pyarrow` (build) and `huggingface_hub` (upload): `pip install -e ".[hf]"`.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from dataclasses import dataclass
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
PAPER_ARXIV_ID = "2611.25360"
GITHUB_URL = "https://github.com/sanjari-orb/appsci-bench"
# The config the dataset viewer opens on, and the one `load_dataset` returns when no config is named.
DEFAULT_CONFIG = "slides_generator"

# File types whose bytes are inlined into the table. Everything else is listed by path only.
TEXT_FILE_TYPES = frozenset({"txt", "md", "csv", "json", "jsonl", "yaml", "yml"})
# A single inlined text attachment larger than this is almost certainly a mistake (the largest in
# the repo today is well under 1 MB), and would make the viewer and the parquet files unwieldy.
MAX_INLINE_BYTES = 8 * 1024 * 1024
LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/"

SAMPLE_KEYS = frozenset(
    {"data_point_id", "single_turn_input", "multi_turn_input", "expected_output", "eval_rubric"}
)
SINGLE_TURN_KEYS = frozenset({"text", "files"})
MULTI_TURN_KEYS = frozenset({"user_task", "user_persona", "user_stop_criteria", "user_tools"})
EXPECTED_KEYS = frozenset({"json", "text", "files"})
FILE_KEYS = frozenset({"file_type", "file_name", "file_path", "file_data"})

# Per-task source and license, shown in the dataset card. Kept in step with the README's
# "Data sources and licenses" table; `build` fails if a task is missing here.
TASK_INFO: dict[str, dict[str, str]] = {
    "order_to_cash": {
        "title": "Order to cash",
        "summary": "Review supplier invoices against contracts and company policy, and flag anomalies.",
        "source": "Converted from a synthetic procure-to-pay dataset published on Kaggle (no license stated); our version is CC BY-NC 4.0.",
    },
    "compliance_review": {
        "title": "Compliance",
        "summary": "Surface policy violations in a customer-facing document, with the offending span, the rule and a rationale.",
        "source": "Adapted from [CUAD](https://www.atticusprojectai.org/cuad) (The Atticus Project), CC BY 4.0.",
    },
    "crm_insights": {
        "title": "CRM",
        "summary": "Answer questions from managers and analysts across accounts, cases and sales agents.",
        "source": "Adapted from [CRMArena](https://github.com/SalesforceAIResearch/CRMArena) (Salesforce AI Research), CC BY-NC 4.0.",
    },
    "customer_call_insights": {
        "title": "Calls",
        "summary": "Turn a recorded customer call into a structured record for people and databases to use.",
        "source": "Written for this benchmark, CC BY-NC 4.0.",
    },
    "slides_generator": {
        "title": "Slides",
        "summary": "Turn a rough brief and a set of documents into a deck aligned with a company template.",
        "source": "Written for this benchmark, with public SEC filings and Zenodo documents (CC BY 4.0 / CC BY-SA 4.0). The binary attachments are not in this copy.",
    },
    "airline_rebooking": {
        "title": "τ-Airline",
        "summary": "Handle bookings, changes, cancellations, refunds and compensation without breaking airline policy.",
        "source": "Adapted from [τ³-bench](https://github.com/sierra-research/tau2-bench) (Sierra) v1.0.1, MIT.",
    },
    "banking_support": {
        "title": "τ-Banking",
        "summary": "Help retail-bank customers with accounts, cards, referrals and disputes using a knowledge base.",
        "source": "Adapted from [τ³-bench](https://github.com/sierra-research/tau2-bench) (Sierra) v1.0.1, MIT.",
    },
}


class BuildError(Exception):
    """The repo's eval data is not in the shape this export expects. Nothing is written."""


@dataclass(frozen=True)
class TaskTable:
    task: str
    turn_type: str
    rows: list[dict[str, Any]]


# --------------------------------------------------------------------------------------- reading


def _within(path: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def discover_tasks(repo_root: pathlib.Path) -> list[tuple[str, pathlib.Path, str]]:
    """Return (task_id, dataset_dir, turn_type) for every task whose spec names an eval dataset."""
    tasks_dir = repo_root / "tasks"
    found = []
    for spec_path in sorted(tasks_dir.glob("*/spec.yaml")):
        task = spec_path.parent.name
        if task.startswith("_"):  # _TEMPLATE
            continue
        with spec_path.open(encoding="utf-8") as fh:
            spec = yaml.safe_load(fh)
        if not isinstance(spec, dict):
            raise BuildError(f"{spec_path}: not a YAML mapping")
        ev = spec.get("evaluation_data")
        if not isinstance(ev, dict) or not isinstance(ev.get("dataset"), str):
            raise BuildError(f"{spec_path}: evaluation_data.dataset is missing")
        turn_type = ev.get("type")
        if turn_type not in ("single_turn", "multi_turn"):
            raise BuildError(f"{spec_path}: evaluation_data.type must be single_turn or multi_turn, got {turn_type!r}")
        dataset_dir = repo_root / ev["dataset"]
        if not _within(dataset_dir, tasks_dir / task) or not dataset_dir.is_dir():
            raise BuildError(f"{spec_path}: dataset {ev['dataset']!r} is not a directory inside tasks/{task}/")
        found.append((task, dataset_dir, turn_type))
    if not found:
        raise BuildError(f"no tasks with an eval dataset under {tasks_dir}")
    return found


def _check_keys(where: str, obj: Any, allowed: frozenset[str]) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise BuildError(f"{where}: expected an object, got {type(obj).__name__}")
    unknown = set(obj) - allowed
    if unknown:
        raise BuildError(f"{where}: unknown keys {sorted(unknown)}; update build_hf_dataset.py to export them")
    return obj


def _opt_str(where: str, value: Any) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise BuildError(f"{where}: expected a string, got {type(value).__name__}")


def _read_files(where: str, files: Any, case_dir: pathlib.Path, repo_root: pathlib.Path) -> list[dict[str, Any]]:
    if files is None:
        return []
    if not isinstance(files, list):
        raise BuildError(f"{where}.files: expected a list")
    out = []
    for i, f in enumerate(files):
        fwhere = f"{where}.files[{i}]"
        _check_keys(fwhere, f, FILE_KEYS)
        file_type, file_name = f.get("file_type"), f.get("file_name")
        if not isinstance(file_type, str) or not isinstance(file_name, str) or not file_name:
            raise BuildError(f"{fwhere}: file_type and file_name are required strings")
        has_path, has_data = "file_path" in f, "file_data" in f
        if has_path == has_data:
            raise BuildError(f"{fwhere}: exactly one of file_path / file_data is required")
        is_text = file_type.lower() in TEXT_FILE_TYPES
        content: str | None = None
        repo_path: str | None = None
        if has_data:
            data = f["file_data"]
            if not isinstance(data, str):
                raise BuildError(f"{fwhere}: file_data must be a string")
            # Inline data for a binary type is base64 text; it is not useful in a table.
            content = data if is_text else None
        else:
            rel = f["file_path"]
            if not isinstance(rel, str) or not rel:
                raise BuildError(f"{fwhere}: file_path must be a non-empty string")
            path = case_dir / rel
            # Reject absolute paths and `..` that would read outside the case directory.
            if pathlib.PurePosixPath(rel).is_absolute() or not _within(path, case_dir):
                raise BuildError(f"{fwhere}: file_path {rel!r} points outside {case_dir}")
            if not path.is_file():
                raise BuildError(f"{fwhere}: {path} does not exist")
            repo_path = path.resolve().relative_to(repo_root.resolve()).as_posix()
            if is_text:
                size = path.stat().st_size
                if size > MAX_INLINE_BYTES:
                    raise BuildError(f"{fwhere}: {path} is {size} bytes, over the {MAX_INLINE_BYTES}-byte inline limit")
                raw = path.read_bytes()
                if raw.startswith(LFS_POINTER_PREFIX):
                    raise BuildError(f"{fwhere}: {path} is a Git LFS pointer; run `git lfs pull`")
                try:
                    content = raw.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise BuildError(f"{fwhere}: {path} is not valid UTF-8 ({exc})") from exc
        out.append({"file_name": file_name, "file_type": file_type, "content": content, "repo_path": repo_path})
    return out


def read_sample(sample_path: pathlib.Path, task: str, turn_type: str, repo_root: pathlib.Path) -> dict[str, Any]:
    """Turn one sample.json into one table row. Raises BuildError on anything unexpected."""
    where = str(sample_path.relative_to(repo_root))
    try:
        with sample_path.open(encoding="utf-8") as fh:
            sample = json.load(fh)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise BuildError(f"{where}: not valid JSON ({exc})") from exc
    if not isinstance(sample, dict):
        raise BuildError(f"{where}: expected an object")
    # Keys starting with "_" are internal bookkeeping (e.g. `_source_conversation`), outside
    # schema/dataset.schema.json, and are not exported.
    sample = {k: v for k, v in sample.items() if not k.startswith("_")}
    _check_keys(where, sample, SAMPLE_KEYS)

    case_dir = sample_path.parent
    dp_id = sample.get("data_point_id")
    if not isinstance(dp_id, str) or not dp_id:
        raise BuildError(f"{where}: data_point_id is required")
    if dp_id != case_dir.name:
        raise BuildError(f"{where}: data_point_id {dp_id!r} does not match its directory {case_dir.name!r}")

    row: dict[str, Any] = {
        "data_point_id": dp_id,
        "task": task,
        "turn_type": turn_type,
        "input_text": None,
        "input_files": [],
        "user_task": None,
        "user_persona": None,
        "user_stop_criteria": None,
        "user_tools": None,
        "expected_output": None,
        "expected_output_text": None,
        "expected_output_files": [],
        "eval_rubric": _opt_str(f"{where}.eval_rubric", sample.get("eval_rubric")),
    }

    if turn_type == "single_turn":
        if "multi_turn_input" in sample or "single_turn_input" not in sample:
            raise BuildError(f"{where}: a single_turn task needs single_turn_input and no multi_turn_input")
        inp = _check_keys(f"{where}.single_turn_input", sample["single_turn_input"], SINGLE_TURN_KEYS)
        row["input_text"] = _opt_str(f"{where}.single_turn_input.text", inp.get("text"))
        row["input_files"] = _read_files(f"{where}.single_turn_input", inp.get("files"), case_dir, repo_root)
    else:
        if "single_turn_input" in sample or "multi_turn_input" not in sample:
            raise BuildError(f"{where}: a multi_turn task needs multi_turn_input and no single_turn_input")
        inp = _check_keys(f"{where}.multi_turn_input", sample["multi_turn_input"], MULTI_TURN_KEYS)
        for key in ("user_task", "user_persona", "user_stop_criteria"):
            row[key] = _opt_str(f"{where}.multi_turn_input.{key}", inp.get(key))
        if not row["user_task"] or not row["user_persona"]:
            raise BuildError(f"{where}: multi_turn_input needs user_task and user_persona")
        tools = inp.get("user_tools")
        if tools is not None:
            if not isinstance(tools, list):
                raise BuildError(f"{where}.multi_turn_input.user_tools: expected a list")
            # Tool schemas differ per tool, so one JSON string keeps the column's type fixed.
            row["user_tools"] = json.dumps(tools, ensure_ascii=False)

    if "expected_output" in sample:
        exp = _check_keys(f"{where}.expected_output", sample["expected_output"], EXPECTED_KEYS)
        row["expected_output"] = _opt_str(f"{where}.expected_output.json", exp.get("json"))
        row["expected_output_text"] = _opt_str(f"{where}.expected_output.text", exp.get("text"))
        row["expected_output_files"] = _read_files(f"{where}.expected_output", exp.get("files"), case_dir, repo_root)
    return row


def read_task(task: str, dataset_dir: pathlib.Path, turn_type: str, repo_root: pathlib.Path) -> TaskTable:
    case_dirs = sorted(p for p in dataset_dir.iterdir() if p.is_dir())
    rows = []
    for case_dir in case_dirs:
        sample_path = case_dir / "sample.json"
        if not sample_path.is_file():
            raise BuildError(f"{case_dir.relative_to(repo_root)}: no sample.json")
        rows.append(read_sample(sample_path, task, turn_type, repo_root))
    if not rows:
        raise BuildError(f"tasks/{task}: eval dataset {dataset_dir} has no cases")
    # Directory names are unique, and each id must equal its directory name, so ids are unique too.
    return TaskTable(task=task, turn_type=turn_type, rows=rows)


def read_all(repo_root: pathlib.Path) -> list[TaskTable]:
    tables = [read_task(t, d, tt, repo_root) for t, d, tt in discover_tasks(repo_root)]
    missing = [t.task for t in tables if t.task not in TASK_INFO]
    if missing:
        raise BuildError(f"tasks without a TASK_INFO entry for the dataset card: {missing}")
    return tables


# --------------------------------------------------------------------------------------- writing


def _arrow_schema():
    import pyarrow as pa

    file_struct = pa.struct(
        [
            ("file_name", pa.string()),
            ("file_type", pa.string()),
            ("content", pa.string()),
            ("repo_path", pa.string()),
        ]
    )
    return pa.schema(
        [
            ("data_point_id", pa.string()),
            ("task", pa.string()),
            ("turn_type", pa.string()),
            ("input_text", pa.string()),
            ("input_files", pa.list_(file_struct)),
            ("user_task", pa.string()),
            ("user_persona", pa.string()),
            ("user_stop_criteria", pa.string()),
            ("user_tools", pa.string()),
            ("expected_output", pa.string()),
            ("expected_output_text", pa.string()),
            ("expected_output_files", pa.list_(file_struct)),
            ("eval_rubric", pa.string()),
        ]
    )


def render_card(tables: list[TaskTable]) -> str:
    if DEFAULT_CONFIG not in {t.task for t in tables}:
        raise BuildError(f"DEFAULT_CONFIG {DEFAULT_CONFIG!r} is not one of the exported tasks")
    configs = ["configs:", "  - config_name: all", "    data_files:", "      - split: test", "        path: data/*/test.parquet"]
    for t in tables:
        configs.append(f"  - config_name: {t.task}")
        if t.task == DEFAULT_CONFIG:
            configs.append("    default: true")
        configs += ["    data_files:", "      - split: test", f"        path: data/{t.task}/test.parquet"]
    total = sum(len(t.rows) for t in tables)
    task_rows = "\n".join(
        f"| {TASK_INFO[t.task]['title']} (`{t.task}`) | {TASK_INFO[t.task]['summary']} | {t.turn_type.replace('_', '-')} | {len(t.rows)} |"
        for t in tables
    )
    source_rows = "\n".join(f"| `{t.task}` | {TASK_INFO[t.task]['source']} |" for t in tables)
    return f"""---
license: cc-by-nc-4.0
language:
  - en
pretty_name: AppSci-Bench
size_categories:
  - n<1K
task_categories:
  - text-generation
tags:
  - agents
  - benchmark
  - llm-evaluation
  - tool-use
{chr(10).join(configs)}
---

# AppSci-Bench: Can LLMs Build AI Agents and Make Them Better?

[**Paper**](https://huggingface.co/papers/{PAPER_ARXIV_ID}) |
[**arXiv**](https://arxiv.org/abs/{PAPER_ARXIV_ID}) |
[**Code**]({GITHUB_URL})

The paper has been accepted to the **International Conference on Learning Representations (ICLR 2027)**.

This dataset holds the held-out evaluation cases of **AppSci-Bench**, a benchmark for LLM agents
that act as applied scientists: given a business problem, the agent has to build, deploy and improve
another AI system that solves it.

## Overview

Each task in AppSci-Bench has two phases.

1. **Build.** The agent under test (the *builder*) elicits requirements from a simulated business
   user, explores a sandboxed environment of databases, APIs, tools and documents, and builds an AI
   system, the *artifact*. It may write its own internal evaluation and iterate against it before
   submitting the artifact as a running HTTP service.
2. **Evaluation.** The submitted artifact is scored on held-out cases with new data and scenarios
   the builder never saw. Each task combines several objectives, each a deterministic check or an
   LLM judge with a rubric, into one task score.

This dataset contains those held-out cases: {total} across {len(tables)} tasks. It is the evaluation
data only. Running the full benchmark also needs the task environments, simulated-user personas and
graders, which are in the [GitHub repository]({GITHUB_URL}) along with instructions for evaluating a
new model or agent. Results and analysis are in the
[paper](https://huggingface.co/papers/{PAPER_ARXIV_ID}).

## Loading

```python
from datasets import load_dataset

# Every task in one table
all_cases = load_dataset("Uniphore/appsci-bench", "all", split="test")

# One task (the config name is the task id; see the table below)
one_task = load_dataset("Uniphore/appsci-bench", "airline_rebooking", split="test")
```

## Tasks

| Task (config) | Business requirement | Turns | Cases |
|---|---|---|---|
{task_rows}

Single-turn tasks send one request per case to the artifact. Multi-turn tasks run a conversation
between the artifact and a simulated end user, who is driven by `user_task`, `user_persona` and
`user_stop_criteria`.

## Fields

Every config has the same columns. A field that does not apply to a task is null (or an empty list).

| Field | Meaning |
|---|---|
| `data_point_id` | Case id, unique within its task. |
| `task` | Task id (the config name). |
| `turn_type` | `single_turn` or `multi_turn`. |
| `input_text` | Single-turn request sent to the artifact. |
| `input_files` | Files attached to the request. |
| `user_task`, `user_persona`, `user_stop_criteria` | Instructions for the simulated end user in multi-turn tasks. |
| `user_tools` | JSON list of tools the simulated end user can call (τ-Banking). |
| `expected_output` | Gold answer as a JSON string; its shape is task-specific. |
| `expected_output_text` | Gold answer as plain text, where a task uses one. |
| `expected_output_files` | Gold files (the reference decks for `slides_generator`). |
| `eval_rubric` | Per-case notes for graders. Present in four tasks, and used differently in each; see below. |

Each file entry has `file_name`, `file_type`, `content` and `repo_path`. Text files (transcripts,
contracts, markdown, CSV) are included in `content`. Binary files (PDF, PPTX, DOCX, XLSX) have
`content = null`; `repo_path` is their path in the GitHub repository, which tracks them with Git
LFS. Only `slides_generator` has binary files.

### `eval_rubric`

The rubric is not a shared scoring scale. What it holds, and whether it affects the task score,
depends on the task:

| Task | How the rubric was made | Read by | Effect on the task score |
|---|---|---|---|
| `slides_generator` | Written by hand: a checklist of the content and structure each case was built to test. | The `expectations_satisfaction` LLM judge. | Yes, it is one of the two most heavily weighted objectives. |
| `airline_rebooking` | Generated from τ³-bench's per-case assertions of policy-correct behavior, plus a note on how the case is scored. | The `policy_compliance` LLM judge. | No. That judge is reported but has weight 0; the score comes from the deterministic database and communication checks. |
| `banking_support` | Generated from the case's scoring basis and a fixed note on grounding, identity checks and transfers, shared by all cases. | The groundedness, verification and no-fabrication LLM judges. | No. Those judges have weight 0; the score comes from the deterministic database or action check. |
| `customer_call_insights` | Written by hand: the author's notes on why the case's gold labels read the way they do. | Nothing. | No. It documents the labels only. |

The other three tasks have no rubric.

How each task turns an artifact's answer into a score (the objectives, their weights, and which are
deterministic checks or LLM judges) is defined in each task's `spec.yaml` and `eval.py` under
[`tasks/`]({GITHUB_URL}/tree/main/tasks) in the GitHub repository.

## Intended use

These cases are a held-out test set. Please use them to evaluate systems, not to train them, so that
scores stay comparable.

## Sources and licenses

The dataset is licensed under [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/): it
may be used for non-commercial purposes only, with attribution. Data adapted from third-party sources
keeps its attribution requirements.

| Task | Source |
|---|---|
{source_rows}

All task data is synthetic or comes from public sources. No task contains real customer records.
Full attributions are in
[THIRD_PARTY_NOTICES.md]({GITHUB_URL}/blob/main/THIRD_PARTY_NOTICES.md).

## Citation

```bibtex
@misc{{srivastava2026appscibenchllmsbuildai,
      title={{AppSci-Bench: Can LLMs Build AI Agents and Make Them Better?}},
      author={{Sanjari Srivastava and Manpreet Kaur and Cheng Chang and Sofía Ramós Anton and Oumaima Essamadi and Rishu Garg and Alejandro Lavale Jiménez and Marcos Caballero Yus and Mercedes García Martínez and Peng Qi}},
      year={{2026}},
      eprint={{{PAPER_ARXIV_ID}}},
      archivePrefix={{arXiv}},
      primaryClass={{cs.AI}},
      url={{https://arxiv.org/abs/{PAPER_ARXIV_ID}}},
}}
```
"""


def build(repo_root: pathlib.Path, out_dir: pathlib.Path) -> list[TaskTable]:
    import pyarrow as pa
    import pyarrow.parquet as pq

    # Read and check everything before writing anything, so a bad case leaves no partial output.
    tables = read_all(repo_root)
    schema = _arrow_schema()
    if _within(out_dir, repo_root / "tasks"):
        raise BuildError("--out must not be inside tasks/")
    data_dir = out_dir / "data"
    if data_dir.exists():
        # Remove tables from an earlier build, so a deleted task does not linger.
        for stale in data_dir.glob("*/test.parquet"):
            stale.unlink()
    for t in tables:
        task_dir = data_dir / t.task
        task_dir.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(t.rows, schema=schema), task_dir / "test.parquet")
    (out_dir / "README.md").write_text(render_card(tables), encoding="utf-8")
    return tables


# --------------------------------------------------------------------------------------- upload


def upload(out_dir: pathlib.Path, repo_id: str, private: bool) -> str:
    from huggingface_hub import HfApi
    from huggingface_hub.utils import RepositoryNotFoundError

    if not (out_dir / "README.md").is_file() or not list(out_dir.glob("data/*/test.parquet")):
        raise BuildError(f"{out_dir} has no built dataset; run `build` first")
    api = HfApi()
    try:
        info = api.repo_info(repo_id, repo_type="dataset")
    except RepositoryNotFoundError:
        info = None
    if info is None:
        api.create_repo(repo_id, repo_type="dataset", private=private)
        print(f"created {'private' if private else 'public'} dataset repo {repo_id}")
    elif private and not info.private:
        # Asked for a private upload but the repo is already public: stop rather than publish.
        raise BuildError(f"{repo_id} already exists and is public; refusing a --private upload into it")
    commit = api.upload_folder(
        repo_id=repo_id,
        repo_type="dataset",
        folder_path=str(out_dir),
        allow_patterns=["README.md", "data/*/test.parquet"],
        delete_patterns=["data/**"],
        commit_message="Update AppSci-Bench eval cases",
    )
    return str(commit)


# --------------------------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="write the parquet tables and dataset card")
    b.add_argument("--out", type=pathlib.Path, required=True)
    u = sub.add_parser("upload", help="push a built folder to the Hugging Face Hub")
    u.add_argument("--out", type=pathlib.Path, required=True)
    u.add_argument("--repo-id", required=True, help="for example Uniphore/appsci-bench")
    u.add_argument("--private", action="store_true", help="create the repo as private; refuse if it is already public")
    args = parser.parse_args(argv)

    try:
        if args.command == "build":
            tables = build(REPO_ROOT, args.out)
            for t in tables:
                print(f"{t.task:24} {t.turn_type:12} {len(t.rows):4} cases")
            print(f"wrote {sum(len(t.rows) for t in tables)} cases to {args.out}")
        else:
            if args.repo_id.count("/") != 1 or not all(args.repo_id.split("/")):
                parser.error("--repo-id must look like <namespace>/<name>")
            print(upload(args.out, args.repo_id, args.private))
    except BuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
