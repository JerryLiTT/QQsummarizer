from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security import LoginThrottle, SessionSigner, hash_password
from app.database.models import User
from app.web.routes import auth as auth_routes


def test_login_remember_extends_cookie(db, tmp_path):
    settings = Settings(data_dir=tmp_path / "d", log_dir=tmp_path / "l")
    with db.session() as s:
        u = User(username="a", password_hash=hash_password("secret"), role="admin", session_version=1)
        s.add(u)
        s.commit()
    app = FastAPI()
    signer = SessionSigner(b"k" * 32, settings.session_ttl_hours)
    app.state.services = SimpleNamespace(
        settings=settings,
        db=db,
        sessions=signer,
        throttle=LoginThrottle(),
        bootstrap_password_file=lambda: tmp_path / "nope.txt",
    )
    app.include_router(auth_routes.router)
    client = TestClient(app, follow_redirects=False)
    resp = client.post("/login", data={"username": "a", "password": "secret", "remember": "1"})
    assert resp.status_code == 303, resp.text
    cookie = resp.headers["set-cookie"]
    print(cookie)
    assert "Max-Age=2592000" in cookie, cookie
    # without remember
    resp2 = client.post("/login", data={"username": "a", "password": "secret"})
    print(resp2.headers["set-cookie"])
    assert "Max-Age=43200" in resp2.headers["set-cookie"]
