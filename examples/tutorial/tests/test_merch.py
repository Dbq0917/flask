import sqlite3
import threading
from datetime import timedelta

from flaskr import create_app
from flaskr.db import get_db
from flaskr.merch import cancel
from flaskr.merch import confirm
from flaskr.merch import recover
from flaskr.merch import release_expired
from flaskr.merch import reserve
from flaskr.merch import utcnow


def connect(app):
    """Open a separate connection, like another process would have."""
    db = sqlite3.connect(
        app.config["DATABASE"], detect_types=sqlite3.PARSE_DECLTYPES, timeout=10
    )
    db.row_factory = sqlite3.Row
    return db


def available(db, merch_id=1):
    row = db.execute(
        "SELECT stock - reserved AS available FROM merch WHERE id = ?", (merch_id,)
    ).fetchone()
    return row["available"]


def test_cannot_oversell_last_item(app):
    """Two buyers race for the last unit, only one gets it."""
    results = []

    def buy():
        db = connect(app)
        try:
            results.append(reserve(db, 1, user_id=1, ttl=300))
        finally:
            db.close()

    threads = [threading.Thread(target=buy) for _ in range(2)]

    for t in threads:
        t.start()

    for t in threads:
        t.join()

    assert sorted(r is not None for r in results) == [False, True]

    with app.app_context():
        assert available(get_db()) == 0


def test_expired_reservation_is_released(app):
    """An unpaid reservation frees its unit once the deadline passes."""
    with app.app_context():
        db = get_db()
        now = utcnow()
        reservation_id = reserve(db, 1, user_id=1, ttl=60, now=now)
        assert available(db) == 0

        # not yet expired, the unit is still held
        assert release_expired(db, now + timedelta(seconds=59)) == 0
        assert available(db) == 0

        # past the deadline, the hold is released
        assert release_expired(db, now + timedelta(seconds=61)) == 1
        db.commit()
        assert available(db) == 1
        status = db.execute(
            "SELECT status FROM reservation WHERE id = ?", (reservation_id,)
        ).fetchone()["status"]
        assert status == "expired"


def test_confirm_and_cancel_only_count_once(app):
    with app.app_context():
        db = get_db()
        first = reserve(db, 2, user_id=1, ttl=300)
        second = reserve(db, 2, user_id=1, ttl=300)
        assert available(db, 2) == 3

        # confirming twice only confirms once
        assert confirm(db, first) is True
        assert confirm(db, first) is False
        assert available(db, 2) == 3

        # cancelling twice only releases one unit
        assert cancel(db, second) is True
        assert cancel(db, second) is False
        assert available(db, 2) == 4

        # a confirmed reservation cannot be cancelled afterwards
        assert cancel(db, first) is False
        assert available(db, 2) == 4


def test_recover_repairs_counter_after_crash(app):
    """A crash left the cached counter out of sync; restart fixes it."""
    with app.app_context():
        db = get_db()
        reserve(db, 1, user_id=1, ttl=300)

        # simulate a crash between writing the reservation and
        # updating the counter: the row exists but the count is off
        db.execute("UPDATE merch SET reserved = 0 WHERE id = 1")
        db.execute(
            "INSERT INTO reservation (merch_id, user_id, status, expires_at)"
            " VALUES (1, 1, 'expired', '2000-01-01 00:00:00')"
        )
        db.commit()
        assert available(db) == 1

        recover(db)

        assert available(db) == 0
        count = db.execute(
            "SELECT COUNT(*) AS c FROM reservation WHERE status = 'pending'"
        ).fetchone()["c"]
        assert count == 1


def test_recover_releases_expired_holds(app):
    with app.app_context():
        db = get_db()
        reserve(db, 1, user_id=1, ttl=-1)
        assert available(db) == 0

        recover(db)

        assert available(db) == 1


def test_restart_repairs_bad_data(app):
    """A new process repairs the database when it starts."""
    with app.app_context():
        db = get_db()
        reserve(db, 1, user_id=1, ttl=300)
        # crash left the counter wrong and an expired hold unreleased
        db.execute("UPDATE merch SET reserved = 5 WHERE id = 1")
        db.execute(
            "INSERT INTO reservation (merch_id, user_id, status, expires_at)"
            " VALUES (1, 1, 'pending', '2000-01-01 00:00:00')"
        )
        db.commit()

    restarted = create_app({"TESTING": True, "DATABASE": app.config["DATABASE"]})

    with restarted.app_context():
        # one pending hold remains, the expired one was released
        assert available(get_db()) == 0
        count = (
            get_db()
            .execute("SELECT COUNT(*) AS c FROM reservation WHERE status = 'expired'")
            .fetchone()["c"]
        )
        assert count == 1


def test_state_changes_emit_events(app, client):
    with app.app_context():
        db = get_db()
        reservation_id = reserve(db, 1, user_id=1, ttl=300)
        confirm(db, reservation_id)

    response = client.get("/merch/events")
    events = response.get_json()
    assert [e["type"] for e in events] == ["reserved", "confirmed"]
    assert all(e["merch_id"] == 1 for e in events)

    # the since parameter only returns newer events
    since = events[0]["id"]
    response = client.get(f"/merch/events?since={since}")
    assert [e["type"] for e in response.get_json()] == ["confirmed"]


def test_two_connections_see_consistent_availability(app):
    """A second process sees the hold made by the first one."""
    first = connect(app)
    second = connect(app)

    try:
        assert reserve(first, 1, user_id=1, ttl=300) is not None
        assert available(second) == 0
        assert reserve(second, 1, user_id=2, ttl=300) is None
    finally:
        first.close()
        second.close()

    with app.app_context():
        assert available(get_db()) == 0


def test_index_lists_available_stock(client, auth):
    auth.login()
    response = client.get("/merch/")
    assert b"sticker pack" in response.data
    assert b"Available: 1 of 1" in response.data


def test_reserve_confirm_cancel_views(client, auth, app):
    auth.login()
    response = client.post("/merch/1/reserve")
    assert response.headers["Location"] == "/merch/"

    with app.app_context():
        assert available(get_db()) == 0

    response = client.post("/merch/reservation/1/confirm")
    assert response.headers["Location"] == "/merch/"

    with app.app_context():
        # confirming keeps the unit sold
        assert available(get_db()) == 0

    response = client.post("/merch/reservation/1/cancel")
    assert response.headers["Location"] == "/merch/"

    with app.app_context():
        # cancelling a confirmed reservation does nothing
        assert available(get_db()) == 0


def test_reserve_requires_login(client):
    response = client.post("/merch/1/reserve")
    assert response.headers["Location"] == "/auth/login"
