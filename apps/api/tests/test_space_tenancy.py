from __future__ import annotations

from datetime import timedelta

from fastapi.testclient import TestClient

from app.core.security import hash_token
from app.models import Invite, Space, SpaceMembership, User, utcnow
from tests.conftest import auth_headers, bootstrap_owner


def test_existing_user_can_accept_second_space_invite_and_persist_switch(
    client: TestClient,
) -> None:
    auth = bootstrap_owner(client)
    first_space_id = auth["space"]["space_id"]
    owner_id = auth["user"]["id"]
    invite_token = "ahi-existing-user-second-space"
    with client.app.state.SessionLocal() as db:
        inviter = User(
            id="usr-second-owner",
            email="second-owner@example.com",
            password_hash="not-used",
            role="owner",
        )
        second_space = Space(
            space_id="spc-second",
            name="Second Space",
            slug="second-space",
            created_by=inviter.id,
        )
        db.add(inviter)
        db.flush()
        db.add(second_space)
        db.flush()
        db.add(
            SpaceMembership(
                space_id=second_space.space_id,
                user_id=inviter.id,
                role="owner",
            )
        )
        db.add(
            Invite(
                space_id=second_space.space_id,
                email="owner@example.com",
                role="operator",
                token_hash=hash_token(invite_token),
                expires_at=utcnow() + timedelta(hours=1),
                created_by=inviter.id,
            )
        )
        db.commit()

    accepted = client.post(
        "/api/invites/accept",
        json={
            "invite_token": invite_token,
            "email": "owner@example.com",
            "password": "Correct Horse Battery Staple 42",
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["user"]["id"] == owner_id

    spaces = client.get("/api/spaces")
    assert spaces.status_code == 200, spaces.text
    assert [(item["space_id"], item["role"]) for item in spaces.json()["items"]] == [
        (first_space_id, "owner"),
        ("spc-second", "operator"),
    ]

    switched = client.post(
        "/api/spaces/spc-second/activate",
        headers={"X-CSRF-Token": accepted.json()["csrf_token"]},
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["space"]["space_id"] == "spc-second"
    assert switched.json()["space"]["role"] == "operator"

    current = client.get("/api/auth/me")
    assert current.status_code == 200
    assert current.json()["space"]["space_id"] == "spc-second"

    compatibility_override = client.get(
        "/api/auth/me", headers={"X-AgentHub-Space": first_space_id}
    )
    assert compatibility_override.status_code == 200
    assert compatibility_override.json()["space"]["space_id"] == first_space_id


def test_space_switch_does_not_disclose_foreign_space(client: TestClient) -> None:
    auth = bootstrap_owner(client)
    with client.app.state.SessionLocal() as db:
        db.add(Space(space_id="spc-foreign", name="Foreign", slug="foreign"))
        db.commit()

    response = client.post(
        "/api/spaces/spc-foreign/activate", headers=auth_headers(auth)
    )
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "SPACE_NOT_FOUND"
