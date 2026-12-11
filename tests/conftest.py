import importlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@pytest.fixture()
def appmod(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCINTEL_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("DOCINTEL_OBJECTS", str(tmp_path / "objects"))
    monkeypatch.setenv("DOCINTEL_AUTH", "dev")
    monkeypatch.setenv("DOCINTEL_STORAGE", "local")
    monkeypatch.delenv("DOCINTEL_ENV", raising=False)
    import app
    mod = importlib.reload(app)
    mod.TMP = tmp_path
    return mod


@pytest.fixture()
def client(appmod):
    return TestClient(appmod.app)


class As:
    """A signed-in fictional user acting in one organisation."""

    def __init__(self, client, user_id, org):
        self.c, self.org = client, org
        r = client.post("/api/dev/login", json={"user_id": user_id})
        assert r.status_code == 200, r.text
        self.h = {"Authorization": "Bearer " + r.json()["token"], "X-Org-Id": org}

    def get(self, url, **kw):
        return self.c.get(url, headers=self.h, **kw)

    def post(self, url, **kw):
        return self.c.post(url, headers=self.h, **kw)

    def put(self, url, **kw):
        return self.c.put(url, headers=self.h, **kw)

    def delete(self, url, **kw):
        return self.c.delete(url, headers=self.h, **kw)

    def upload(self, name, data, content_type="", declared_size=None):
        """The three-step browser flow. Returns (status_code, json) of the step that ended it."""
        r = self.post("/api/uploads", json={"filename": name, "size": len(data) if declared_size is None else declared_size,
                                            "content_type": content_type})
        if r.status_code != 200:
            return r.status_code, self._unwrap(r.json())
        up = r.json()
        put = self.c.put(up["upload"]["url"], content=data)
        if put.status_code != 204:
            return put.status_code, self._unwrap(put.json())
        done = self.post(f"/api/uploads/{up['doc_id']}/complete")
        return done.status_code, self._unwrap(done.json())

    @staticmethod
    def _unwrap(body):
        return body["detail"] if isinstance(body.get("detail"), dict) else body


@pytest.fixture()
def login(client):
    return lambda user_id, org="org-a": As(client, user_id, org)
