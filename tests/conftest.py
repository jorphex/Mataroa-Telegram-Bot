import asyncio

import pytest

import storage


@pytest.fixture(autouse=True)
def isolate_users_data(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(storage, "USERS_JSON_PATH", str(tmp_path / "users.json"))
    storage.users_data.clear()
    yield
    storage.users_data.clear()


@pytest.fixture
def due_delete_job():
    def make_due(job):
        job.data["ready_at"] = asyncio.get_running_loop().time()
        return job

    return make_due
