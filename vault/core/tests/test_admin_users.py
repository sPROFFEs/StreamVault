from urllib.parse import parse_qs, urlsplit

import auth
import database
from routers import admin
from services.user_library_service import UserLibraryService


def sign_in(client, name, password="Baseline123!"):
    return client.post("/login", data={"username": name, "password": password})


def user_id(username):
    with database.SessionLocal() as db:
        return auth.get_user_by_username(db, username).id


def test_password_reset_confirms_password_and_revokes_viewer_session(regression_client):
    client = regression_client
    sign_in(client, "baseline-viewer")
    previous = client.cookies.get("access_token")
    sign_in(client, "baseline-admin")
    data = {"user_id": user_id("baseline-viewer"), "new_password": "Updated123!"}
    response = client.post("/admin/users/reset-password", data={**data, "confirm_password": "Other123!"})
    assert "error" in parse_qs(urlsplit(response.headers["location"]).query)
    response = client.post("/admin/users/reset-password", data={**data, "confirm_password": "Updated123!"})
    assert parse_qs(urlsplit(response.headers["location"]).query)["tab"] == ["users"]
    client.cookies.clear()
    client.cookies.set("access_token", previous)
    assert client.get("/api/library/favorites").status_code == 401
    client.cookies.clear()
    response = sign_in(client, "baseline-viewer", "Updated123!")
    assert response.status_code == 303 and urlsplit(response.headers["location"]).path == "/portal"


def test_delete_user_removes_personal_data_without_deleting_shared_legacy_folder(regression_client, monkeypatch, tmp_path):
    monkeypatch.setattr(admin.settings, "DATA_ROOT", str(tmp_path))
    users = tmp_path / "users"
    for username in ("viewer.one", "viewerone"):
        folder = users / username
        folder.mkdir(parents=True)
        (folder / "library.db").write_text(username)
        with database.SessionLocal() as db:
            auth.create_user_in_db(db, username, "Baseline123!")
    try:
        client = regression_client
        sign_in(client, "baseline-admin")
        response = client.post("/admin/users/delete", data={"user_id": user_id("viewer.one")})
        assert "error" in parse_qs(urlsplit(response.headers["location"]).query)
        response = client.post("/admin/users/delete", data={"user_id": user_id("viewer.one"), "confirm_delete": "true"})
        assert "msg" in parse_qs(urlsplit(response.headers["location"]).query)
        assert not (users / "viewer.one").exists()
        assert (users / "viewerone" / "library.db").read_text() == "viewerone"
        with database.SessionLocal() as db:
            assert auth.get_user_by_username(db, "viewer.one") is None
            assert auth.get_user_by_username(db, "viewerone") is not None
    finally:
        with database.SessionLocal() as db:
            for username in ("viewer.one", "viewerone"):
                account = auth.get_user_by_username(db, username)
                if account:
                    db.delete(account)
            db.commit()


def test_admin_cannot_remove_or_disable_current_account_and_viewer_cannot_edit(regression_client):
    client = regression_client
    current = {"user_id": user_id("baseline-admin"), "confirm_delete": "true"}
    sign_in(client, "baseline-admin")
    for action in ("delete", "update-state"):
        response = client.post(f"/admin/users/{action}", data=current)
        assert "error" in parse_qs(urlsplit(response.headers["location"]).query)
    client.cookies.clear()
    sign_in(client, "baseline-viewer")
    assert client.post("/admin/users/update-state", data=current).status_code == 403


def test_admin_can_disable_and_restore_access_with_download_permission(regression_client):
    client = regression_client
    sign_in(client, "baseline-admin")
    viewer = {"user_id": user_id("baseline-viewer"), "can_download": True}
    disabled = client.post("/admin/users/update-state", data=viewer)
    assert "msg" in parse_qs(urlsplit(disabled.headers["location"]).query)
    with database.SessionLocal() as db:
        account = db.get(database.User, viewer["user_id"])
        assert not account.is_active and not account.is_admin and account.can_download
    client.post("/admin/users/update-state", data={**viewer, "is_active": True})
    with database.SessionLocal() as db:
        assert db.get(database.User, viewer["user_id"]).is_active


def test_recreated_account_gets_a_fresh_library(regression_client, monkeypatch, tmp_path):
    monkeypatch.setattr(admin.settings, "DATA_ROOT", str(tmp_path))
    library = UserLibraryService()
    library.upsert_favorite("baseline-viewer", {"tmdb_id": 7, "media_type": "movie", "title": "Old favorite"})
    client = regression_client
    sign_in(client, "baseline-admin")
    response = client.post("/admin/users/delete", data={"user_id": user_id("baseline-viewer"), "confirm_delete": "true"})
    assert "msg" in parse_qs(urlsplit(response.headers["location"]).query)
    client.post("/admin/users/create", data={"username": "baseline-viewer", "password": "Baseline123!"})
    assert library.list_favorites("baseline-viewer") == []
