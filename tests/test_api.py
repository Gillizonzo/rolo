"""SPEC §6 HTTP API. Step 2 acceptance: 401 without a token, 409 on a full Today, and the
/capture confirmation matches the database row."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import core, db
from app.api import create_app
from app.config import Settings
from tests.conftest import NOW

TOKEN = "test-token-" + "x" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(token=TOKEN, db_path=tmp_path / "api.db")


@pytest.fixture
def anon(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings, clock=lambda: NOW)) as client:
        yield client


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings, clock=lambda: NOW), headers=AUTH) as client:
        yield client


def make_task(client: TestClient, title: str = "Buy milk", **fields: Any) -> dict[str, Any]:
    response = client.post("/tasks", json={"title": title, "source": "board", **fields})
    assert response.status_code == 201, response.text
    return response.json()


def stored_task(settings: Settings, task_id: int) -> dict[str, Any]:
    """Read straight from the database, bypassing the API."""
    conn = db.connect(settings.db_path)
    try:
        return core.get_task(conn, task_id).to_dict()
    finally:
        conn.close()


def event_count(settings: Settings) -> int:
    conn = db.connect(settings.db_path)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
    finally:
        conn.close()


# --- auth --------------------------------------------------------------------------------

PROTECTED = [
    ("post", "/capture", {"text": "x", "source": "voice"}),
    ("get", "/tasks", None),
    ("post", "/tasks", {"title": "x", "source": "board"}),
    ("patch", "/tasks/1", {"title": "x"}),
    ("post", "/tasks/1/complete", None),
    ("post", "/tasks/1/reopen", None),
    ("post", "/tasks/1/dismiss", None),
    ("get", "/events", None),
    ("post", "/events/1/undo", None),
    ("get", "/export", None),
]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": TOKEN},
        {"Authorization": f"Bearer {TOKEN}x"},
        {"Authorization": "Bearer "},
    ],
)
@pytest.mark.parametrize(("method", "path", "body"), PROTECTED)
def test_protected_routes_reject_missing_or_bad_token(
    anon: TestClient,
    settings: Settings,
    method: str,
    path: str,
    body: dict[str, Any] | None,
    headers: dict[str, str],
) -> None:
    response = anon.request(method, path, json=body, headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert event_count(settings) == 0


def test_auth_is_checked_before_the_body(anon: TestClient) -> None:
    response = anon.post("/capture", json={"nonsense": True})
    assert response.status_code == 401


def test_healthz_needs_no_token_and_says_only_ok(anon: TestClient) -> None:
    response = anon.get("/healthz")
    assert response.status_code == 200
    assert response.text == "ok"


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_docs_routes_are_disabled(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404


def test_module_level_app_imports_without_env() -> None:
    import app.api

    assert app.api.app is not None  # settings load at startup, not on import


# --- /capture ----------------------------------------------------------------------------


def test_capture_confirmation_matches_the_database_row(
    client: TestClient, settings: Settings
) -> None:
    response = client.post("/capture", json={"text": "  call the dentist  ", "source": "voice"})
    assert response.status_code == 200
    body = response.json()
    row = stored_task(settings, body["task"]["id"])
    assert body["task"] == row
    # Built from the stored (trimmed) title, not the raw input.
    assert body["confirmation"] == f"Added to Later: {row['title']}."
    assert body["confirmation"] == "Added to Later: call the dentist."
    assert row["raw_text"] == "  call the dentist  "
    assert (row["bucket"], row["status"], row["source"]) == ("later", "open", "voice")
    assert row["due_date"] is None


def test_capture_does_not_double_punctuate(client: TestClient) -> None:
    response = client.post("/capture", json={"text": "Call the dentist.", "source": "voice"})
    assert response.json()["confirmation"] == "Added to Later: Call the dentist."


def test_capture_logs_one_user_event(client: TestClient, settings: Settings) -> None:
    client.post("/capture", json={"text": "call the dentist", "source": "voice"})
    events = client.get("/events").json()
    assert [(e["actor"], e["action"]) for e in events] == [("user", "create")]


@pytest.mark.parametrize(
    "body",
    [
        {"text": "", "source": "voice"},
        {"text": "   ", "source": "voice"},
        {"text": "x"},
        {"text": "x", "source": "email"},
        {"text": "x", "source": "imessage"},
        {"text": "x", "source": "reminders_inbox"},
        {"text": "x", "source": "voice", "actor": "model"},
        {"text": "x", "source": "voice", "due_text": "Friday"},
    ],
)
def test_capture_rejects_bad_input(
    client: TestClient, settings: Settings, body: dict[str, Any]
) -> None:
    assert client.post("/capture", json=body).status_code == 422
    assert event_count(settings) == 0


# --- 409 when Today is full --------------------------------------------------------------


def fill_today(client: TestClient) -> list[dict[str, Any]]:
    return [make_task(client, f"Today {i}", bucket="today") for i in range(core.TODAY_LIMIT)]


def test_eleventh_today_task_returns_409_with_todays_tasks(
    client: TestClient, settings: Settings
) -> None:
    today = fill_today(client)
    before = event_count(settings)
    response = client.post(
        "/tasks", json={"title": "Too many", "source": "board", "bucket": "today"}
    )
    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "today_full"
    assert body["limit"] == 10
    assert [t["id"] for t in body["today_tasks"]] == [t["id"] for t in today]
    assert event_count(settings) == before


def test_moving_into_full_today_returns_409(client: TestClient) -> None:
    fill_today(client)
    later = make_task(client, "Later")
    response = client.patch(f"/tasks/{later['id']}", json={"bucket": "today"})
    assert response.status_code == 409
    assert len(response.json()["today_tasks"]) == 10


# --- /tasks ------------------------------------------------------------------------------


def test_create_task_with_due_text(client: TestClient) -> None:
    task = make_task(client, "Dentist", bucket="week", due_text="Friday")  # NOW is Wed Jan 6
    assert (task["bucket"], task["due_text"], task["due_date"]) == ("week", "Friday", "2027-01-08")
    assert task["raw_text"] == "Dentist"


def test_create_task_keeps_separate_raw_text(client: TestClient) -> None:
    task = make_task(client, "Call Sam", raw_text="uh call sam about the thing")
    assert task["raw_text"] == "uh call sam about the thing"


def test_unparseable_date_returns_422_and_writes_nothing(
    client: TestClient, settings: Settings
) -> None:
    response = client.post(
        "/tasks", json={"title": "x", "source": "board", "due_text": "blorp flarg"}
    )
    assert response.status_code == 422
    assert response.json() == {
        "error": "unparseable_date",
        "message": "Couldn't understand the date 'blorp flarg'",
        "due_text": "blorp flarg",
    }
    assert event_count(settings) == 0


@pytest.mark.parametrize(
    "body",
    [
        {"title": "x"},
        {"title": "", "source": "board"},
        {"title": "x", "source": "board", "bucket": "someday"},
        {"title": "x", "source": "board", "status": "done"},
        {"title": "x", "source": "board", "actor": "model"},
        {"title": "x", "source": "board", "due_date": "2027-01-08"},
    ],
)
def test_create_task_rejects_bad_input(client: TestClient, body: dict[str, Any]) -> None:
    assert client.post("/tasks", json=body).status_code == 422


def test_list_tasks_filters(client: TestClient) -> None:
    milk = make_task(client, "Milk", bucket="today")
    bread = make_task(client, "Bread", bucket="week")
    client.post(f"/tasks/{bread['id']}/complete")

    def ids(params: dict[str, Any]) -> list[int]:
        response = client.get("/tasks", params=params)
        assert response.status_code == 200
        return [t["id"] for t in response.json()]

    assert ids({}) == [milk["id"]]
    assert ids({"include_done": "true"}) == [milk["id"], bread["id"]]
    assert ids({"status": "done"}) == [bread["id"]]
    assert ids({"bucket": "today"}) == [milk["id"]]
    assert client.get("/tasks", params={"bucket": "someday"}).status_code == 422


def test_patch_task(client: TestClient, settings: Settings) -> None:
    task = make_task(client, "Milk")
    response = client.patch(
        f"/tasks/{task['id']}", json={"title": "Oat milk", "bucket": "week", "due_text": "tomorrow"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body == stored_task(settings, task["id"])
    assert (body["title"], body["bucket"], body["due_date"]) == ("Oat milk", "week", "2027-01-07")
    assert body["raw_text"] == "Milk"

    cleared = client.patch(f"/tasks/{task['id']}", json={"clear_due": True}).json()
    assert (cleared["due_text"], cleared["due_date"]) == (None, None)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"clear_due": False},
        {"raw_text": "rewritten"},
        {"title": "   "},
        {"due_text": "Friday", "clear_due": True},
        {"status": "done"},
        {"due_date": "2027-01-08"},
    ],
)
def test_patch_rejects_bad_input(
    client: TestClient, settings: Settings, body: dict[str, Any]
) -> None:
    task = make_task(client, "Milk")
    before = stored_task(settings, task["id"])
    assert client.patch(f"/tasks/{task['id']}", json=body).status_code == 422
    assert stored_task(settings, task["id"]) == before


def test_complete_reopen_dismiss(client: TestClient) -> None:
    task = make_task(client)
    done = client.post(f"/tasks/{task['id']}/complete").json()
    assert done["status"] == "done"
    assert client.post(f"/tasks/{task['id']}/complete").status_code == 409
    reopened = client.post(f"/tasks/{task['id']}/reopen").json()
    assert reopened["status"] == "open"
    dismissed = client.post(f"/tasks/{task['id']}/dismiss").json()
    assert dismissed["status"] == "dismissed"
    response = client.post(f"/tasks/{task['id']}/reopen")
    assert response.status_code == 409
    assert response.json()["error"] == "invalid_transition"


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("patch", "/tasks/999", {"title": "x"}),
        ("post", "/tasks/999/complete", None),
        ("post", "/tasks/999/reopen", None),
        ("post", "/tasks/999/dismiss", None),
        ("post", "/events/999/undo", None),
    ],
)
def test_unknown_ids_return_404(
    client: TestClient, method: str, path: str, body: dict[str, Any] | None
) -> None:
    response = client.request(method, path, json=body)
    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_there_is_no_delete_route(client: TestClient) -> None:
    task = make_task(client)
    assert client.delete(f"/tasks/{task['id']}").status_code == 405
    assert client.get("/tasks").json()[0]["id"] == task["id"]


# --- /events and undo --------------------------------------------------------------------


def test_events_and_undo(client: TestClient, settings: Settings) -> None:
    task = make_task(client, "Milk")
    client.patch(f"/tasks/{task['id']}", json={"title": "Oat milk"})
    events = client.get("/events").json()
    assert [e["action"] for e in events] == ["update", "create"]

    restored = client.post(f"/events/{events[0]['id']}/undo")
    assert restored.status_code == 200
    assert restored.json()["title"] == "Milk"
    assert restored.json() == stored_task(settings, task["id"])

    again = client.post(f"/events/{events[0]['id']}/undo")
    assert again.status_code == 409


def test_events_limit(client: TestClient) -> None:
    for i in range(3):
        make_task(client, f"Task {i}")
    assert len(client.get("/events", params={"limit": 2}).json()) == 2
    assert client.get("/events", params={"limit": 0}).status_code == 422
    assert client.get("/events", params={"limit": 501}).status_code == 422


def test_undo_create_dismisses(client: TestClient) -> None:
    task = make_task(client)
    create_event = client.get("/events").json()[0]
    assert client.post(f"/events/{create_event['id']}/undo").json()["status"] == "dismissed"
    assert client.get("/tasks", params={"status": "dismissed"}).json()[0]["id"] == task["id"]


# --- /export -----------------------------------------------------------------------------


def test_export(client: TestClient) -> None:
    task = make_task(client)
    client.post(f"/tasks/{task['id']}/dismiss")
    exported = client.get("/export").json()
    assert exported["schema_version"] == 1
    assert [t["id"] for t in exported["tasks"]] == [task["id"]]
    assert [e["action"] for e in exported["events"]] == ["create", "dismiss"]


def test_api_contains_no_sql_writes() -> None:
    source = (Path(__file__).resolve().parent.parent / "app" / "api.py").read_text()
    for keyword in ("INSERT", "UPDATE", "DELETE", "execute("):
        assert keyword not in source
