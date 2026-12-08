import json

import pytest

import storage
from constants import DEFAULT_PREVIEW_LENGTH, DRAFTS_MAX


@pytest.mark.asyncio
async def test_load_users_data_sanitizes_malformed_user_fields(tmp_path):
    users_path = tmp_path / "users.json"
    users_path.write_text(
        json.dumps(
            {
                "users": {
                    "42": {
                        "api_key": "key",
                        "published_at": 123,
                        "draft_parts": "not-a-list",
                        "undo_stack": {"bad": "shape"},
                        "last_action": ["bad"],
                        "settings": {
                            "default_publish_mode": ["bad"],
                            "preview_length": 999,
                            "preview_format": "html",
                            "confirm_before_delete": True,
                        },
                    }
                }
            }
        )
    )
    await storage.load_users_data()

    user = storage.users_data[42]
    assert user.published_at is None
    assert user.draft_parts == []
    assert user.undo_stack == []
    assert user.last_action == {}
    assert user.settings == {
        "default_publish_mode": "draft",
        "preview_length": DEFAULT_PREVIEW_LENGTH,
        "preview_format": "markdown",
        "confirm_before_delete": True,
    }


@pytest.mark.asyncio
async def test_load_users_data_handles_malformed_envelope(tmp_path):
    (tmp_path / "users.json").write_text('{"users": null}')
    storage.users_data[42] = storage.UserData(api_key="key")

    await storage.load_users_data()

    assert storage.users_data == {}


@pytest.mark.asyncio
async def test_load_and_resave_legacy_users_and_newest_drafts(tmp_path):
    users_path = tmp_path / "users.json"
    drafts = {str(i): {"parts": ["  body\n"], "updated_ts": i} for i in range(DRAFTS_MAX + 2)}
    users_path.write_text(json.dumps({"42": "key", "43": {"api_key": "key", "drafts": drafts}}))

    await storage.load_users_data()
    await storage.save_users_data()
    await storage.load_users_data()

    assert storage.users_data[42].api_key == "key"
    saved_drafts = storage.users_data[43].drafts
    assert list(saved_drafts.keys()) == sorted(str(i) for i in range(2, DRAFTS_MAX + 2))
    assert all(draft["parts"] == ["  body\n"] for draft in saved_drafts.values())


@pytest.mark.asyncio
async def test_save_users_data_writes_compact_json_without_dead_or_duplicate_fields(tmp_path):
    storage.users_data[1] = storage.UserData(
        api_key="key",
        title="dead",
        body="dead",
        published_at="2026-01-01",
        draft_title="Title",
        draft_parts=["chunk1"],
        undo_stack=["chunk1"],
    )

    await storage.save_users_data()

    raw = (tmp_path / "users.json").read_text()
    assert "\n" not in raw
    user_payload = json.loads(raw)["users"]["1"]
    assert user_payload["draft_parts"] == ["chunk1"]
    for omitted in ("title", "body", "published_at", "undo_stack"):
        assert omitted not in user_payload
