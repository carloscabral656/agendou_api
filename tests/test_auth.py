from uuid import uuid4

import psycopg
import pytest

PASSWORD = "senha-de-teste"


@pytest.fixture
def company(client):
    email = f"Ana.{uuid4().hex[:8]}@example.com"
    response = client.post(
        "/companies/onboarding",
        json={
            "legal_name": "Barbearia",
            "admin_full_name": "Ana",
            "admin_email": email,
            "admin_password": PASSWORD,
        },
    )
    assert response.status_code == 201
    return {"id": response.json()["company"]["id"], "email": email, **response.json()}


def login(client, email):
    return client.post("/auth/login", json={"email": email, "password": PASSWORD})


def test_login_ignores_email_case(client, company):
    for email in (company["email"], company["email"].lower(), company["email"].upper()):
        assert login(client, email).status_code == 200


def test_register_rejects_same_email_with_other_case(client, company):
    body = {"company_id": company["id"], "full_name": "Bia", "password": PASSWORD}
    email = f"Bia.{uuid4().hex[:8]}@example.com"
    assert client.post("/auth/register", json={**body, "email": email}).status_code == 201
    assert client.post("/auth/register", json={**body, "email": email.lower()}).status_code == 409
    assert login(client, email).status_code == 200


def test_blocked_company_cannot_log_in_or_use_old_token(client, company, database):
    headers = {"Authorization": f"Bearer {company['access_token']}"}
    assert client.get("/users/me", headers=headers).status_code == 200

    with psycopg.connect(database) as conn:
        conn.execute("UPDATE companies SET status = 'blocked' WHERE id = %s", [company["id"]])

    assert login(client, company["email"]).status_code == 403
    assert client.get("/users/me", headers=headers).status_code == 403
    wrong = client.post("/auth/login", json={"email": company["email"], "password": "errada"})
    assert wrong.status_code == 401
