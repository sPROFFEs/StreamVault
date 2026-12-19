from services.user_library_service import UserLibraryService


def _movie_progress(seconds: float, duration: float = 6500) -> dict:
    return {
        "tmdb_id": 123,
        "media_type": "movie",
        "title": "Obsession",
        "progress_seconds": seconds,
        "duration_seconds": duration,
        "completed": False,
    }


def test_movie_progress_updates_one_continue_watching_row(tmp_path):
    service = UserLibraryService(str(tmp_path))

    service.upsert_progress("viewer", _movie_progress(10))
    service.upsert_progress("viewer", _movie_progress(20))

    items = service.list_continue_watching("viewer")
    assert len(items) == 1
    assert items[0]["progress_seconds"] == 20
    assert items[0]["season_number"] is None


def test_existing_duplicate_movie_progress_is_deduplicated(tmp_path):
    service = UserLibraryService(str(tmp_path))
    with service._connection("viewer") as connection:
        for progress in (10, 30, 20):
            connection.execute(
                """INSERT INTO history
                   (tmdb_id, media_type, title, season_number, episode_number, progress_seconds)
                   VALUES (123, 'movie', 'Obsession', NULL, NULL, ?)""",
                (progress,),
            )

    service.upsert_progress("viewer", _movie_progress(40))

    items = service.list_continue_watching("viewer")
    assert len(items) == 1
    assert items[0]["progress_seconds"] == 40


def test_history_busy_returns_retryable_response_and_recovers(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace
    import pytest
    from fastapi import HTTPException
    from routers import library

    service = UserLibraryService(str(tmp_path))
    monkeypatch.setattr(library, "user_library_service", service)
    user = SimpleNamespace(username="viewer")
    payload = library.HistoryPayload(**_movie_progress(45))
    with service._connection("viewer") as writer:
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(HTTPException) as error:
            library.upsert_history(payload, user)
        assert error.value.status_code == 503
        assert error.value.headers["Retry-After"] == "1"
    assert library.upsert_history(payload, user)["success"]
    assert service.get_progress("viewer", 123, "movie")["progress_seconds"] == 45

    def disk_failure(*args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(service, "upsert_progress", disk_failure)
    with pytest.raises(sqlite3.OperationalError):
        library.upsert_history(payload, user)


def test_progress_retries_transient_lock_before_writing(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from services import user_library_service as library

    service = UserLibraryService(str(tmp_path))
    service.upsert_progress("viewer", _movie_progress(10))
    with service._connection("viewer") as writer:
        writer.execute("BEGIN IMMEDIATE")
        waits = []

        def release_lock(delay):
            waits.append(delay)
            writer.commit()

        monkeypatch.setattr(library, "time", SimpleNamespace(sleep=release_lock))
        service.upsert_progress("viewer", _movie_progress(25))
    assert len(waits) == 1
    assert service.get_progress("viewer", 123, "movie")["progress_seconds"] == 25
