"""The Hugging Face export of the eval cases (scripts/build_hf_dataset.py).

Loaded by path like its siblings here. Nothing reaches the Hub: the upload tests replace `HfApi`.
Most tests build a small fake repo in `tmp_path`; one reads the real `tasks/` tree so that a new
field or a renamed file in the eval data fails here instead of being dropped from the Hub copy.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("build_hf_dataset", REPO_ROOT / "scripts" / "build_hf_dataset.py")
mod = importlib.util.module_from_spec(_spec)
sys.modules["build_hf_dataset"] = mod
_spec.loader.exec_module(mod)


def _task(root: pathlib.Path, task: str, turn_type: str, samples: dict[str, dict], files: dict[str, bytes] | None = None) -> None:
    tdir = root / "tasks" / task
    (tdir / "eval_data").mkdir(parents=True)
    (tdir / "spec.yaml").write_text(
        f"evaluation_data:\n  dataset: tasks/{task}/eval_data\n  type: {turn_type}\n", encoding="utf-8"
    )
    for case, sample in samples.items():
        cdir = tdir / "eval_data" / case
        cdir.mkdir()
        (cdir / "sample.json").write_text(json.dumps(sample), encoding="utf-8")
    for rel, data in (files or {}).items():
        (tdir / "eval_data" / rel).write_bytes(data)


@pytest.fixture
def fake_repo(tmp_path, monkeypatch):
    monkeypatch.setitem(mod.TASK_INFO, "t_single", {"title": "S", "summary": "s", "source": "x"})
    monkeypatch.setitem(mod.TASK_INFO, "t_multi", {"title": "M", "summary": "m", "source": "x"})
    monkeypatch.setattr(mod, "DEFAULT_CONFIG", "t_single")
    _task(
        tmp_path,
        "t_single",
        "single_turn",
        {
            "c1": {
                "data_point_id": "c1",
                "single_turn_input": {
                    "text": "read it",
                    "files": [
                        {"file_type": "txt", "file_name": "a.txt", "file_path": "a.txt"},
                        {"file_type": "pdf", "file_name": "b.pdf", "file_path": "b.pdf"},
                    ],
                },
                "expected_output": {"json": "{\"ok\": true}"},
                "_internal": {"dropped": True},
            }
        },
        files={"c1/a.txt": "héllo".encode(), "c1/b.pdf": b"%PDF-1.7\x00\xff"},
    )
    _task(
        tmp_path,
        "t_multi",
        "multi_turn",
        {
            "m1": {
                "data_point_id": "m1",
                "multi_turn_input": {"user_task": "do", "user_persona": "me", "user_tools": [{"name": "x"}]},
                "expected_output": {"json": "{}"},
                "eval_rubric": "be nice",
            }
        },
    )
    (tmp_path / "tasks" / "_TEMPLATE").mkdir()
    (tmp_path / "tasks" / "_TEMPLATE" / "spec.yaml").write_text("evaluation_data: {}\n", encoding="utf-8")
    return tmp_path


def test_reads_rows_and_inlines_only_text_files(fake_repo):
    tables = {t.task: t for t in mod.read_all(fake_repo)}
    assert sorted(tables) == ["t_multi", "t_single"]  # _TEMPLATE skipped

    row = tables["t_single"].rows[0]
    assert row["input_text"] == "read it"
    txt, pdf = row["input_files"]
    assert txt == {"file_name": "a.txt", "file_type": "txt", "content": "héllo", "repo_path": "tasks/t_single/eval_data/c1/a.txt"}
    assert pdf["content"] is None and pdf["repo_path"] == "tasks/t_single/eval_data/c1/b.pdf"
    assert "_internal" not in row

    mrow = tables["t_multi"].rows[0]
    assert mrow["turn_type"] == "multi_turn"
    assert json.loads(mrow["user_tools"]) == [{"name": "x"}]
    assert mrow["eval_rubric"] == "be nice"
    assert mrow["input_text"] is None and mrow["input_files"] == []


def _edit_sample(repo: pathlib.Path, task: str, case: str, **changes) -> None:
    path = repo / "tasks" / task / "eval_data" / case / "sample.json"
    sample = json.loads(path.read_text(encoding="utf-8"))
    sample.update(changes)
    path.write_text(json.dumps(sample), encoding="utf-8")


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"new_field": 1}, "unknown keys"),
        ({"data_point_id": "other"}, "does not match its directory"),
        ({"single_turn_input": {"text": "x", "files": [{"file_type": "txt", "file_name": "p", "file_path": "../../../spec.yaml"}]}}, "points outside"),
        ({"single_turn_input": {"text": "x", "files": [{"file_type": "txt", "file_name": "p", "file_path": "/etc/hosts"}]}}, "points outside"),
        ({"single_turn_input": {"text": "x", "files": [{"file_type": "txt", "file_name": "p", "file_path": "missing.txt"}]}}, "does not exist"),
        ({"multi_turn_input": {"user_task": "a", "user_persona": "b"}}, "single_turn task needs"),
    ],
)
def test_rejects_unexpected_samples(fake_repo, changes, message):
    _edit_sample(fake_repo, "t_single", "c1", **changes)
    with pytest.raises(mod.BuildError, match=message):
        mod.read_all(fake_repo)


def test_rejects_lfs_pointer_and_non_utf8_text(fake_repo):
    case = fake_repo / "tasks" / "t_single" / "eval_data" / "c1"
    (case / "a.txt").write_bytes(b"version https://git-lfs.github.com/spec/v1\noid sha256:abc\n")
    with pytest.raises(mod.BuildError, match="LFS pointer"):
        mod.read_all(fake_repo)
    (case / "a.txt").write_bytes(b"\xff\xfe")
    with pytest.raises(mod.BuildError, match="not valid UTF-8"):
        mod.read_all(fake_repo)


def test_rejects_task_with_no_cases(fake_repo):
    for case in (fake_repo / "tasks" / "t_multi" / "eval_data").iterdir():
        for f in case.iterdir():
            f.unlink()
        case.rmdir()
    with pytest.raises(mod.BuildError, match="has no cases"):
        mod.read_all(fake_repo)


def test_build_writes_tables_and_card(fake_repo, tmp_path):
    pq = pytest.importorskip("pyarrow.parquet")
    out = tmp_path / "out"
    stale = out / "data" / "gone_task" / "test.parquet"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"old")

    mod.build(fake_repo, out)

    assert not stale.exists()
    table = pq.read_table(out / "data" / "t_single" / "test.parquet")
    assert table.num_rows == 1
    assert table.schema == mod._arrow_schema()
    card = (out / "README.md").read_text(encoding="utf-8")
    assert card.startswith("---\nlicense: cc-by-nc-4.0\n")
    assert "config_name: t_multi" in card and "path: data/t_multi/test.parquet" in card
    assert f"arxiv.org/abs/{mod.PAPER_ARXIV_ID}" in card
    assert f"huggingface.co/papers/{mod.PAPER_ARXIV_ID}" in card
    assert mod.GITHUB_URL in card
    assert "International Conference on Learning Representations (ICLR 2027)" in card


def test_card_marks_only_the_default_config(fake_repo, tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    yaml = pytest.importorskip("yaml")
    monkeypatch.setattr(mod, "DEFAULT_CONFIG", "t_multi")
    mod.build(fake_repo, tmp_path / "out")
    front = (tmp_path / "out" / "README.md").read_text(encoding="utf-8").split("---\n")[1]
    configs = yaml.safe_load(front)["configs"]
    assert [c["config_name"] for c in configs if c.get("default")] == ["t_multi"]
    assert "all" in [c["config_name"] for c in configs]


def test_build_rejects_unknown_default_config(fake_repo, tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    monkeypatch.setattr(mod, "DEFAULT_CONFIG", "no_such_task")
    with pytest.raises(mod.BuildError, match="DEFAULT_CONFIG"):
        mod.build(fake_repo, tmp_path / "out")


def test_real_repo_eval_data_exports_cleanly():
    """Every task in the repo exports, with the case counts the README reports."""
    counts = {t.task: len(t.rows) for t in mod.read_all(REPO_ROOT)}
    assert counts == {
        "airline_rebooking": 50,
        "banking_support": 97,
        "compliance_review": 50,
        "crm_insights": 50,
        "customer_call_insights": 50,
        "order_to_cash": 60,
        "slides_generator": 10,
    }


class _FakeApi:
    def __init__(self, existing_private: bool | None):
        self.existing_private = existing_private
        self.created = None
        self.uploaded = None

    def repo_info(self, repo_id, repo_type):
        from huggingface_hub.utils import RepositoryNotFoundError

        if self.existing_private is None:
            # Its constructor wants a real HTTP response; the code under test only checks the type.
            raise RepositoryNotFoundError.__new__(RepositoryNotFoundError)
        return type("Info", (), {"private": self.existing_private})()

    def create_repo(self, repo_id, repo_type, private):
        self.created = (repo_id, repo_type, private)

    def upload_folder(self, **kwargs):
        self.uploaded = kwargs
        return "commit-url"


@pytest.fixture
def built(fake_repo, tmp_path):
    pytest.importorskip("pyarrow")
    out = tmp_path / "out"
    mod.build(fake_repo, out)
    return out


def test_upload_creates_private_repo(built, monkeypatch):
    hub = pytest.importorskip("huggingface_hub")
    api = _FakeApi(existing_private=None)
    monkeypatch.setattr(hub, "HfApi", lambda: api)
    assert mod.upload(built, "Org/name", private=True) == "commit-url"
    assert api.created == ("Org/name", "dataset", True)
    assert api.uploaded["repo_type"] == "dataset"


def test_upload_refuses_private_upload_into_public_repo(built, monkeypatch):
    hub = pytest.importorskip("huggingface_hub")
    api = _FakeApi(existing_private=False)
    monkeypatch.setattr(hub, "HfApi", lambda: api)
    with pytest.raises(mod.BuildError, match="already exists and is public"):
        mod.upload(built, "Org/name", private=True)
    assert api.uploaded is None


def test_upload_requires_a_build(tmp_path):
    pytest.importorskip("huggingface_hub")
    with pytest.raises(mod.BuildError, match="run `build` first"):
        mod.upload(tmp_path, "Org/name", private=True)
