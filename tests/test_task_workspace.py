"""Structured task compatibility, identity, conflicts and shared operations."""

import asyncio
import io
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ai_pm_agent import config, git_repo, task_cli, task_model, task_service, todos_repo
from ai_pm_agent.bot.task_edits import edit_task


def seed(root, text="- [ ] first\n- [ ] second\n- [x] old\n"):
    path = root / "projects" / "app" / "todo.md"
    path.parent.mkdir(parents=True)
    path.write_text("# Notes\n\n" + text + "\nUnrelated paragraph\n")
    return task_model.load(root, "app")


def test_legacy_identity_survives_completion_and_deletion(tmp_path):
    state = seed(tmp_path)
    ids = [item["id"] for item in state["items"]]
    after = task_model.mutate(
        tmp_path,
        "app",
        "update",
        {
            "id": ids[0],
            "revision": state["revision"],
            "status": "done",
            "priority": "high",
        },
    )
    assert [item["id"] for item in after["items"]] == ids
    after = task_model.mutate(
        tmp_path, "app", "delete", {"id": ids[1], "revision": after["revision"]}
    )
    assert [item["id"] for item in after["items"]] == [ids[0], ids[2]]
    assert "Unrelated paragraph" in (tmp_path / "projects/app/todo.md").read_text()
    assert after["items"][0]["priority"] == "high"


def test_duplicate_text_has_distinct_ids(tmp_path):
    state = seed(tmp_path, "- [ ] same\n- [ ] same\n")
    assert len({i["id"] for i in state["items"]}) == 2


def test_stale_revision_cannot_change_another_task(tmp_path):
    before = seed(tmp_path)
    task_model.mutate(
        tmp_path,
        "app",
        "delete",
        {"id": before["items"][0]["id"], "revision": before["revision"]},
    )
    with pytest.raises(task_model.TaskConflictError):
        task_model.mutate(
            tmp_path,
            "app",
            "update",
            {
                "id": before["items"][1]["id"],
                "revision": before["revision"],
                "status": "done",
            },
        )
    assert task_model.load(tmp_path, "app")["items"][0]["status"] == "open"


def test_add_retries_do_not_duplicate_items(tmp_path):
    payload = {
        "id": uuid.uuid4().hex,
        "text": "new",
        "revision": task_model.revision(""),
    }
    task_model.mutate(tmp_path, "app", "add", payload)
    task_model.mutate(tmp_path, "app", "add", payload)
    assert len(task_model.load(tmp_path, "app")["items"]) == 1


@pytest.mark.parametrize("project", ["../escape", "/tmp/a", ".", "a/b", "", "a\\b"])
def test_rejects_unsafe_projects(tmp_path, project):
    with pytest.raises(ValueError):
        task_model.project_path(tmp_path, project)


def test_rejects_project_symlink_outside_repo(tmp_path):
    root = tmp_path / "repo"
    (root / "projects").mkdir(parents=True)
    (root / "projects" / "app").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        task_model.project_path(root, "app")


@pytest.mark.parametrize(
    "fields",
    [
        {"text": "\n- [ ] injected"},
        {"priority": "urgent"},
        {"status": "running"},
        {"text": "<!-- pm-task:{} -->"},
    ],
)
def test_invalid_edit_leaves_file_untouched(tmp_path, fields):
    before = seed(tmp_path)
    with pytest.raises(ValueError):
        task_model.mutate(
            tmp_path,
            "app",
            "update",
            {"id": before["items"][0]["id"], "revision": before["revision"], **fields},
        )
    assert task_model.load(tmp_path, "app") == before


def _separated_text(separator, placement):
    if placement == "leading":
        return f"{separator}first"
    if placement == "trailing":
        return f"first{separator}"
    if placement == "embedded":
        return f"first{separator}second"
    return f"first{separator}- [ ] injected"


@pytest.mark.parametrize("action", ["add", "update"])
@pytest.mark.parametrize("separator", task_model.SPLITLINES_SEPARATORS + ("\r\n",))
@pytest.mark.parametrize("placement", ["leading", "trailing", "embedded", "injection"])
def test_rejects_splitlines_separators_in_task_text(
    tmp_path, action, separator, placement
):
    before = seed(tmp_path)
    path = tmp_path / "projects/app/todo.md"
    original = path.read_bytes()
    text = _separated_text(separator, placement)
    if action == "add":
        payload = {
            "id": uuid.uuid4().hex,
            "text": text,
            "revision": before["revision"],
        }
    else:
        payload = {
            "id": before["items"][0]["id"],
            "text": text,
            "revision": before["revision"],
        }
    with pytest.raises(ValueError, match="one non-empty line"):
        task_model.mutate(tmp_path, "app", action, payload)
    assert path.read_bytes() == original


@pytest.mark.parametrize("action", ["add", "update"])
def test_valid_single_line_text_is_accepted(tmp_path, action):
    before = seed(tmp_path)
    if action == "add":
        payload = {
            "id": uuid.uuid4().hex,
            "text": "  a valid single line  ",
            "revision": before["revision"],
        }
        state = task_model.mutate(tmp_path, "app", "add", payload)
        assert state["items"][-1]["text"] == "a valid single line"
    else:
        state = task_model.mutate(
            tmp_path,
            "app",
            "update",
            {
                "id": before["items"][0]["id"],
                "revision": before["revision"],
                "text": "  a valid single line  ",
            },
        )
        assert state["items"][0]["text"] == "a valid single line"


def test_bot_completion_preserves_priority_and_hides_metadata(monkeypatch):
    root = Path(config.TODOS_REPO_PATH)
    state = seed(root)
    task_model.mutate(
        root,
        "app",
        "update",
        {
            "id": state["items"][0]["id"],
            "revision": state["revision"],
            "priority": "high",
            "status": "blocked",
        },
    )
    todos_repo.complete_todo("app", 1)
    assert task_model.load(root, "app")["items"][0]["priority"] == "high"
    assert "pm-task" not in todos_repo.numbered_todos("app")[1]
    assert todos_repo.todo_summary("app") == {"open": ["second"], "done": 2}


def test_failed_sync_never_mutates(monkeypatch):
    before = seed(Path(config.TODOS_REPO_PATH))
    monkeypatch.setattr(todos_repo, "ensure_repo", lambda: (False, "pull failed"))
    result = task_service.execute(
        {
            "action": "delete",
            "project": "app",
            "id": before["items"][0]["id"],
            "revision": before["revision"],
        }
    )
    assert result["ok"] is False
    assert task_model.load(Path(config.TODOS_REPO_PATH), "app") == before


def test_failed_push_reports_saved_workspace(monkeypatch):
    before = seed(Path(config.TODOS_REPO_PATH))
    monkeypatch.setattr(todos_repo, "ensure_repo", lambda: (True, ""))
    monkeypatch.setattr(todos_repo, "commit_and_push", lambda _: (False, "push failed"))
    result = task_service.execute(
        {
            "action": "update",
            "project": "app",
            "id": before["items"][0]["id"],
            "revision": before["revision"],
            "status": "in_progress",
        }
    )
    assert result["ok"] and not result["published"]
    assert "Saved locally" in result["warning"]
    assert result["workspace"]["items"][0]["status"] == "in_progress"


@pytest.mark.parametrize("pushed", [True, False])
def test_bridge_noop_status_retries_failed_publication(monkeypatch, capsys, pushed):
    root = Path(config.TODOS_REPO_PATH)
    before = seed(root)
    monkeypatch.setattr(todos_repo, "ensure_repo", lambda: (True, ""))
    command = Mock(
        side_effect=[(True, "refs/heads/main")]
        + [(True, "")] * 4
        + [(False, "offline")]
        + [(True, "refs/heads/main")]
        + [(True, "")] * 3
        + [(False, "nothing to commit, working tree clean"), (pushed, "retry outcome")]
        + [(True, "")]
    )
    monkeypatch.setattr(git_repo, "run", command)
    payload = {
        "action": "update",
        "project": "app",
        "id": before["items"][0]["id"],
        "revision": before["revision"],
        "status": "in_progress",
    }
    monkeypatch.setattr(task_cli.sys, "stdin", io.StringIO(json.dumps(payload)))
    assert task_cli.main() == 0
    first = json.loads(capsys.readouterr().out)
    assert first["ok"] and first["published"] is False
    assert "Saved locally" in first["warning"]
    content = (root / "projects/app/todo.md").read_bytes()

    payload["revision"] = first["workspace"]["revision"]
    monkeypatch.setattr(task_cli.sys, "stdin", io.StringIO(json.dumps(payload)))
    assert task_cli.main() == 0
    retry = json.loads(capsys.readouterr().out)
    assert retry["ok"] and retry["published"] is pushed
    assert retry["warning"] == (None if pushed else first["warning"])
    assert retry["message"] == ("Pushed to ai-todos." if pushed else "retry outcome")
    assert retry["workspace"] == first["workspace"]
    assert (root / "projects/app/todo.md").read_bytes() == content
    assert command.call_count == (13 if pushed else 12)
    assert (
        sum(
            args.args[0] == ["git", "push", "origin", "main"]
            for args in command.call_args_list
        )
        == 2
    )


def test_project_selection_is_independent_state():
    result = task_service.execute({"action": "select", "project": "new-project"})
    assert todos_repo.active_project() == "new-project"
    assert result["workspace"]["items"] == []


@pytest.fixture
def bridge(monkeypatch, capsys):
    def request(payload):
        monkeypatch.setattr(task_cli.sys, "stdin", io.StringIO(json.dumps(payload)))
        assert task_cli.main() == 0
        return json.loads(capsys.readouterr().out)

    return request


@pytest.mark.parametrize("action", ["add", "update"])
@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        " \t ",
        0,
        False,
        [],
        {},
        "line\nbreak",
        "line\rbreak",
        "<!-- pm-task:{} -->",
        "x" * 10001,
    ],
    ids=[
        "null",
        "empty",
        "whitespace",
        "number",
        "boolean",
        "list",
        "object",
        "newline",
        "carriage-return",
        "metadata",
        "too-long",
    ],
)
def test_bridge_invalid_text_never_mutates(monkeypatch, bridge, action, text):
    root = Path(config.TODOS_REPO_PATH)
    before = seed(root)
    path = root / "projects/app/todo.md"
    original = path.read_bytes()
    sync = Mock(return_value=(True, ""))
    publish = Mock()
    monkeypatch.setattr(todos_repo, "ensure_repo", sync)
    monkeypatch.setattr(todos_repo, "commit_and_push", publish)

    result = bridge(
        {
            "action": action,
            "project": "app",
            "id": uuid.uuid4().hex if action == "add" else before["items"][0]["id"],
            "revision": before["revision"],
            "text": text,
        }
    )

    assert result == {
        "ok": False,
        "error": "Todo text must be one non-empty line, at most 10,000 characters",
    }
    assert path.read_bytes() == original
    assert task_model.load(root, "app") == before
    sync.assert_called_once_with()
    publish.assert_not_called()


@pytest.mark.parametrize("action", ["add", "update"])
def test_bridge_omitted_text_only_valid_for_update(monkeypatch, bridge, action):
    root = Path(config.TODOS_REPO_PATH)
    before = seed(root)
    path = root / "projects/app/todo.md"
    original = path.read_bytes()
    monkeypatch.setattr(todos_repo, "ensure_repo", lambda: (True, ""))
    publish = Mock(return_value=(True, ""))
    monkeypatch.setattr(todos_repo, "commit_and_push", publish)

    result = bridge(
        {
            "action": action,
            "project": "app",
            "id": uuid.uuid4().hex if action == "add" else before["items"][0]["id"],
            "revision": before["revision"],
            "status": "done",
        }
    )

    if action == "add":
        assert result == {"ok": False, "error": "Todo text is required"}
        assert path.read_bytes() == original
        assert task_model.load(root, "app") == before
        publish.assert_not_called()
    else:
        assert result["ok"] is True
        assert result["published"] is True
        after = task_model.load(root, "app")
        assert after["items"][0]["status"] == "done"
        assert [item["text"] for item in after["items"]] == [
            item["text"] for item in before["items"]
        ]
        publish.assert_called_once_with("todos: update in app")


@pytest.fixture(params=["duplicate", "invalid"])
def malformed_project(request):
    path = Path(config.TODOS_REPO_PATH) / "projects/a/todo.md"
    path.parent.mkdir(parents=True)
    first_id = "a" * 32
    second_id = first_id if request.param == "duplicate" else "invalid"
    path.write_text(
        f'- [ ] first <!-- pm-task:{{"id":"{first_id}"}} -->\n'
        f'- [X] second <!-- pm-task:{{"id":"{second_id}"}} -->\n'
        "- [ ] legacy open\n- [x] legacy done\n"
    )
    return path


def test_bridge_valid_project_ignores_malformed_summary(
    malformed_project, bridge, monkeypatch
):
    original = malformed_project.read_bytes()
    root = Path(config.TODOS_REPO_PATH)
    path = root / "projects/b/todo.md"
    path.parent.mkdir(parents=True)
    path.write_text("- [ ] legacy open\n- [X] legacy done\n")
    empty = root / "projects/empty/todo.md"
    empty.parent.mkdir(parents=True)
    empty.write_text("")
    todos_repo.set_active_project("a")
    monkeypatch.setattr(todos_repo, "ensure_repo", lambda: (True, ""))
    publish = Mock(return_value=(True, ""))
    monkeypatch.setattr(todos_repo, "commit_and_push", publish)

    result = bridge({"action": "read", "project": "b"})
    assert result["ok"] is True
    state = result["workspace"]
    assert state["active_project"] == "a"
    assert state["projects"] == [
        {"name": "a", "open": 2, "done": 2},
        {"name": "b", "open": 1, "done": 1},
        {"name": "empty", "open": 0, "done": 0},
    ]
    assert [item["status"] for item in state["items"]] == ["open", "done"]
    stale_revision = state["revision"]
    item_id = "b" * 32
    for action, fields, counts in [
        ("add", {"text": "new"}, (2, 1)),
        ("update", {"text": "updated", "status": "done"}, (1, 2)),
        ("delete", {}, (1, 1)),
    ]:
        result = bridge(
            {
                "action": action,
                "project": "b",
                "id": item_id,
                "revision": state["revision"],
                **fields,
            }
        )
        assert result["ok"] is True
        assert result["published"] is True
        state = result["workspace"]
        assert state["active_project"] == "a"
        assert state["project"] == "b"
        assert state["projects"][1] == {
            "name": "b",
            "open": counts[0],
            "done": counts[1],
        }
        matching = [item for item in state["items"] if item["id"] == item_id]
        if action == "delete":
            assert matching == []
        else:
            assert matching[0]["text"] == fields["text"]

    before = path.read_bytes()
    result = bridge(
        {
            "action": "update",
            "project": "b",
            "id": state["items"][0]["id"],
            "revision": stale_revision,
            "status": "done",
        }
    )
    assert result["ok"] is False
    assert result["conflict"] is True
    assert path.read_bytes() == before
    assert publish.call_count == 3
    assert malformed_project.read_bytes() == original
    assert todos_repo.active_project() == "a"

    selected = bridge({"action": "select", "project": "b"})
    assert selected["ok"] is True
    assert selected["workspace"]["active_project"] == "b"
    assert bridge({"action": "read"})["workspace"]["project"] == "b"
    empty_result = bridge({"action": "read", "project": "empty"})
    assert empty_result["ok"] is True
    assert empty_result["workspace"]["items"] == []
    assert todos_repo.active_project() == "b"


@pytest.mark.parametrize("action", ["read", "select", "add", "update", "delete"])
def test_bridge_malformed_selected_project_fails_without_editing(
    malformed_project, bridge, monkeypatch, action
):
    original = malformed_project.read_bytes()
    monkeypatch.setattr(todos_repo, "ensure_repo", lambda: (True, ""))
    publish = Mock()
    monkeypatch.setattr(todos_repo, "commit_and_push", publish)
    result = bridge(
        {
            "action": action,
            "project": "a",
            "id": "b" * 32,
            "text": "new",
            "revision": task_model.revision(original.decode()),
        }
    )
    assert result == {"ok": False, "error": "Invalid or duplicate task ID"}
    assert malformed_project.read_bytes() == original
    publish.assert_not_called()


def test_telegram_priority_uses_shared_operations(chat, monkeypatch):
    seed(Path(config.TODOS_REPO_PATH))
    todos_repo.set_active_project("app")
    monkeypatch.setattr(todos_repo, "ensure_repo", lambda: (True, ""))
    monkeypatch.setattr(todos_repo, "commit_and_push", lambda _: (True, ""))
    chat.message.text = "/todo_priority 2 high"
    asyncio.run(edit_task(chat, SimpleNamespace(args=["2", "high"])))
    assert (
        task_model.load(Path(config.TODOS_REPO_PATH), "app")["items"][1]["priority"]
        == "high"
    )


def test_unauthorized_edit_does_not_acquire_lock(chat, monkeypatch):
    from ai_pm_agent import task_lock

    chat.message.chat_id += 1
    acquire = Mock(side_effect=AssertionError("must not lock"))
    monkeypatch.setattr(task_lock.Path, "open", acquire)
    asyncio.run(edit_task(chat, SimpleNamespace(args=[])))
    acquire.assert_not_called()


def test_cli_reports_conflict_without_traceback(monkeypatch, capsys):
    import io

    from ai_pm_agent import task_cli

    seed(Path(config.TODOS_REPO_PATH))
    monkeypatch.setattr(todos_repo, "ensure_repo", lambda: (True, ""))
    monkeypatch.setattr(
        task_cli.sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "action": "delete",
                    "project": "app",
                    "revision": "old",
                    "id": "a" * 32,
                }
            )
        ),
    )
    assert task_cli.main() == 0
    assert json.loads(capsys.readouterr().out)["conflict"] is True


def test_transaction_lock_refuses_a_second_process_handle():
    from ai_pm_agent import task_lock

    with task_lock.acquire():
        with pytest.raises(ValueError, match="Another PM operation"):
            task_lock.acquire(timeout=0.01)


def test_sync_retries_pending_publication(monkeypatch):
    monkeypatch.setattr(todos_repo, "ensure_repo", lambda: (True, ""))
    retry = Mock(return_value=(False, "offline"))
    monkeypatch.setattr(todos_repo, "retry_publish", retry)
    result = task_service.execute({"action": "sync"})
    retry.assert_called_once()
    assert not result["published"]
    assert "still saved" in result["warning"]


def test_sync_recovers_edit_left_uncommitted_by_failed_commit(monkeypatch):
    root = Path(config.TODOS_REPO_PATH)
    before = seed(root)
    monkeypatch.setattr(todos_repo, "ensure_repo", lambda: (True, ""))
    command = Mock(
        side_effect=[
            (True, "refs/heads/main"),  # failed commit_and_push: main guard
            (True, ""),  # config user.name
            (True, ""),  # config user.email
            (True, ""),  # add -A
            (False, "commit failed"),  # commit fails, edit stays uncommitted
            (True, "refs/heads/main"),  # retry_publish: main guard
            (True, ""),  # config user.name
            (True, ""),  # config user.email
            (True, ""),  # add -A stages the pending edit
            (True, ""),  # commit
            (True, ""),  # push
            (True, ""),  # status is clean
        ]
    )
    monkeypatch.setattr(git_repo, "run", command)
    result = task_service.execute(
        {
            "action": "update",
            "project": "app",
            "id": before["items"][0]["id"],
            "revision": before["revision"],
            "status": "in_progress",
        }
    )
    assert result["ok"] and not result["published"]
    assert "Saved locally" in result["warning"]
    path = root / "projects/app/todo.md"
    assert '"status":"in_progress"' in path.read_text()

    retry = task_service.execute({"action": "sync"})
    assert retry["ok"] and retry["published"] is True
    assert retry["message"] == "Pushed to ai-todos."
    assert command.call_count == 12
    assert '"status":"in_progress"' in path.read_text()


@pytest.mark.parametrize("task_type", ["feature", "bug", "notice"])
def test_type_round_trip_updates_and_retry_preserve_identity(tmp_path, task_type):
    before = seed(tmp_path)
    assert {item["type"] for item in before["items"]} == {"feature"}
    payload = {
        "id": uuid.uuid4().hex,
        "text": "typed",
        "type": task_type,
        "revision": before["revision"],
    }
    state = task_model.mutate(tmp_path, "app", "add", payload)
    path = tmp_path / "projects/app/todo.md"
    stored = path.read_bytes()
    # An older caller retrying without a type must retain the stored value.
    retry = {key: value for key, value in payload.items() if key != "type"}
    assert task_model.mutate(tmp_path, "app", "add", retry) == state
    assert path.read_bytes() == stored
    state = task_model.mutate(
        tmp_path,
        "app",
        "update",
        {"id": payload["id"], "revision": state["revision"], "status": "done"},
    )
    item = state["items"][-1]
    assert (item["id"], item["type"], item["status"]) == (
        payload["id"],
        task_type,
        "done",
    )
    assert task_model.load(tmp_path, "app") == state
    assert f'"type":"{task_type}"' in path.read_text()


@pytest.mark.parametrize("task_type", ["", "Feature", "other", None, 1, [], {}])
@pytest.mark.parametrize("action", ["add", "update"])
def test_bridge_invalid_type_never_writes(bridge, monkeypatch, task_type, action):
    root = Path(config.TODOS_REPO_PATH)
    before = seed(root)
    path = root / "projects/app/todo.md"
    original = path.read_bytes()
    monkeypatch.setattr(todos_repo, "ensure_repo", lambda: (True, ""))
    publish = Mock()
    monkeypatch.setattr(todos_repo, "commit_and_push", publish)
    result = bridge(
        {
            "action": action,
            "project": "app",
            "id": before["items"][0]["id"],
            "revision": before["revision"],
            "text": "first",
            "type": task_type,
        }
    )
    assert result == {"ok": False, "error": "Unknown task type"}
    assert path.read_bytes() == original
    publish.assert_not_called()


@pytest.mark.parametrize("task_type", ["", "Feature", "other", None, 1, [], {}])
def test_invalid_stored_type_uses_bridge_error_handling(bridge, task_type):
    root = Path(config.TODOS_REPO_PATH)
    path = root / "projects/app/todo.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        "- [ ] bad <!-- pm-task:" + json.dumps({"type": task_type}) + " -->\n"
    )
    original = path.read_bytes()
    assert bridge({"project": "app"}) == {"ok": False, "error": "Invalid task type"}
    assert path.read_bytes() == original


def test_bridge_type_changes_defaults_and_stale_revisions(bridge, monkeypatch):
    monkeypatch.setattr(todos_repo, "ensure_repo", lambda: (True, ""))
    monkeypatch.setattr(todos_repo, "commit_and_push", lambda _: (True, ""))
    state = bridge(
        {
            "action": "add",
            "project": "app",
            "text": "new",
            "revision": task_model.revision(""),
        }
    )["workspace"]
    item_id = state["items"][0]["id"]
    assert state["items"][0]["type"] == "feature"
    stale = state["revision"]
    for task_type in ("bug", "notice", "feature"):
        state = bridge(
            {
                "action": "update",
                "project": "app",
                "id": item_id,
                "revision": state["revision"],
                "type": task_type,
            }
        )["workspace"]
        assert state["items"][0]["type"] == task_type
        state = bridge(
            {
                "action": "update",
                "project": "app",
                "id": item_id,
                "revision": state["revision"],
                "priority": "high",
            }
        )["workspace"]
        assert state["items"][0]["type"] == task_type
    path = Path(config.TODOS_REPO_PATH) / "projects/app/todo.md"
    original = path.read_bytes()
    result = bridge(
        {
            "action": "update",
            "project": "app",
            "id": item_id,
            "revision": stale,
            "type": "notice",
        }
    )
    assert result["conflict"] is True
    assert path.read_bytes() == original


def test_telegram_type_labels_and_completion_preserve_file_order():
    root = Path(config.TODOS_REPO_PATH)
    state = seed(root, "- [ ] legacy\n- [x] completed\n")
    for task_type in ("feature", "bug", "notice"):
        state = task_model.mutate(
            root,
            "app",
            "add",
            {
                "revision": state["revision"],
                "text": task_type,
                "type": task_type,
                "priority": "high",
                "status": "in_progress",
            },
        )
    assert todos_repo.numbered_todos("app")[1] == (
        "1. legacy [Feature]\n2. feature [Feature · high · in progress]\n"
        "3. bug [Bug · high · in progress]\n4. notice [Notice · high · in progress]"
        "\n\n✅ 1 done"
    )
    todos_repo.complete_todo("app", 3)
    done = task_model.load(root, "app")["items"][3]
    assert done["type"] == "bug" and done["status"] == "done"
    assert [item["type"] for item in todos_repo.open_items("app")] == [
        "feature",
        "feature",
        "notice",
    ]


@pytest.mark.parametrize("task_type", ["feature", "bug", "notice"])
def test_bridge_typed_add_and_retry(bridge, monkeypatch, task_type):
    monkeypatch.setattr(todos_repo, "ensure_repo", lambda: (True, ""))
    monkeypatch.setattr(todos_repo, "commit_and_push", lambda _: (True, ""))
    payload = {
        "action": "add",
        "project": "app",
        "id": uuid.uuid4().hex,
        "revision": task_model.revision(""),
        "text": "typed",
        "type": task_type,
    }
    state = bridge(payload)["workspace"]
    assert state["items"][0]["type"] == task_type
    payload["type"] = "notice" if task_type != "notice" else "bug"
    assert bridge(payload)["workspace"] == state
    assert bridge({"project": "app"})["workspace"] == state


def test_older_metadata_defaults_to_feature_and_persists(tmp_path):
    item_id = "a" * 32
    state = seed(tmp_path, f'- [ ] old <!-- pm-task:{{"id":"{item_id}"}} -->\n')
    assert state["items"][0]["type"] == "feature"
    after = task_model.mutate(
        tmp_path,
        "app",
        "update",
        {
            "id": item_id,
            "revision": state["revision"],
            "text": "edited",
        },
    )
    assert after["items"][0]["type"] == "feature"
    assert after["items"][0]["id"] == item_id
    assert '"type":"feature"' in (tmp_path / "projects/app/todo.md").read_text()


def test_feature_handoff_survives_predecessor_deletion(tmp_path):
    state = seed(
        tmp_path,
        "Project brief: Repo constraints\nFeature brief [Routing]: One engine\nFeature handoff [Routing]: PR 12 merged\n- [x] old [Feature: Routing]\n- [ ] next [Feature: Routing]\n- [ ] other",
    )
    old, following, other = state["items"]
    assert other["planning_context"] == "Project brief: Repo constraints"
    state = task_model.mutate(
        tmp_path, "app", "delete", {"revision": state["revision"], "id": old["id"]}
    )
    assert state["items"][0] == following
    assert "PR 12 merged" in following["planning_context"]
