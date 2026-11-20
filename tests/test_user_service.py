from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_hex
from sqlite3 import connect
from uuid import UUID, uuid4

import jwt
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    service_path = Path(__file__).resolve().parents[1] / "services" / "user-service"
    monkeypatch.syspath_prepend(str(service_path))
    monkeypatch.setenv("USER_DB_PATH", str(tmp_path / "users.db"))
    monkeypatch.setenv("JWT_SECRET", token_hex(32))
    monkeypatch.setenv("INTERNAL_SERVICE_SECRET", token_hex(32))

    from main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def registration():
    return {
        "email": "student@example.com",
        "password": token_hex(16),
        "display_name": "SpendWise Student",
    }


def test_register(client, registration, tmp_path):
    response = client.post(
        "/auth/register",
        json={**registration, "email": " Student@EXAMPLE.com ", "display_name": " Student "},
    )

    assert response.status_code == 201
    profile = response.json()
    assert set(profile) == {"id", "email", "display_name", "created_at"}
    assert UUID(profile["id"]).version == 4
    assert profile["email"] == "student@example.com"
    assert profile["display_name"] == "Student"
    assert datetime.fromisoformat(profile["created_at"]).utcoffset() == timedelta(0)

    with closing(connect(tmp_path / "users.db")) as db:
        (password_hash,) = db.execute(
            "SELECT password_hash FROM users WHERE id = ?", (profile["id"],)
        ).fetchone()
    assert password_hash.startswith("$argon2id$")
    assert PasswordHasher().verify(password_hash, registration["password"])


def test_duplicate_email(client, registration):
    assert client.post("/auth/register", json=registration).status_code == 201

    response = client.post(
        "/auth/register", json={**registration, "email": " STUDENT@example.com "}
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "Email is already registered."}


@pytest.mark.parametrize(
    ("field", "value"),
    [("email", "not-an-email"), ("password", "seven77"), ("display_name", "   ")],
)
def test_invalid_registration(client, registration, field, value):
    response = client.post("/auth/register", json={**registration, field: value})

    assert response.status_code == 422
    (error,) = response.json()["detail"]
    assert error["loc"] == ["body", field]
    assert set(error) == {"loc", "msg", "type"}
    assert registration["password"] not in response.text
    if field == "password":
        assert value not in response.text


def test_login_and_read_own_profile(client, registration):
    profile = client.post("/auth/register", json=registration).json()
    response = client.post(
        "/auth/login", json={"email": " STUDENT@EXAMPLE.COM ", "password": registration["password"]}
    )

    assert response.status_code == 200
    result = response.json()
    assert set(result) == {"access_token", "token_type"}
    assert result["token_type"] == "bearer"
    token = result["access_token"]
    claims = jwt.decode(token, client.app.state.jwt_secret, algorithms=["HS256"])
    assert claims["sub"] == profile["id"]
    assert claims["exp"] - claims["iat"] == 3600

    response = client.get("/users/me", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    assert response.json() == profile


def test_login_rejects_incorrect_password(client, registration):
    assert client.post("/auth/register", json=registration).status_code == 201

    response = client.post(
        "/auth/login", json={"email": registration["email"], "password": token_hex(16)}
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid email or password."}


@pytest.mark.parametrize("authorization", [None, "Bearer invalid-token", "Basic credentials"])
def test_profile_requires_valid_bearer_token(client, authorization):
    headers = {"Authorization": authorization} if authorization else {}

    response = client.get("/users/me", headers=headers)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_profile_rejects_expired_token(client, registration):
    profile = client.post("/auth/register", json=registration).json()
    token = jwt.encode(
        {"sub": profile["id"], "exp": datetime.now(UTC) - timedelta(minutes=1)},
        client.app.state.jwt_secret,
        algorithm="HS256",
    )

    response = client.get("/users/me", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401


def test_internal_user_validation(client, registration):
    profile = client.post("/auth/register", json=registration).json()

    response = client.get(
        f"/internal/users/{profile['id']}",
        headers={"X-Internal-Service-Secret": client.app.state.internal_service_secret},
    )

    assert response.status_code == 200
    assert response.json() == {"id": profile["id"]}


def test_internal_user_validation_rejects_unknown_user(client):
    response = client.get(
        f"/internal/users/{uuid4()}",
        headers={"X-Internal-Service-Secret": client.app.state.internal_service_secret},
    )

    assert response.status_code == 404


@pytest.mark.parametrize("provide_secret", [False, True])
def test_internal_endpoint_requires_secret(client, provide_secret):
    headers = {"X-Internal-Service-Secret": token_hex(32)} if provide_secret else {}

    response = client.get(f"/internal/users/{uuid4()}", headers=headers)

    assert response.status_code == 401


def test_health(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
