import sqlite3
from datetime import datetime
from datetime import timedelta
from datetime import UTC

from flask import Blueprint
from flask import current_app
from flask import flash
from flask import g
from flask import jsonify
from flask import redirect
from flask import render_template
from flask import request
from flask import url_for

from .auth import login_required
from .db import get_db

bp = Blueprint("merch", __name__, url_prefix="/merch")

# reservation statuses: pending -> confirmed | cancelled | expired


def utcnow():
    """Naive UTC timestamp, matching SQLite's CURRENT_TIMESTAMP."""
    return datetime.now(UTC).replace(tzinfo=None)


def _bind(value):
    """Format a datetime for a SQL parameter, lexicographically
    comparable to SQLite's CURRENT_TIMESTAMP."""
    return value.isoformat(sep=" ")


def _event(db, merch_id, reservation_id, type):
    db.execute(
        "INSERT INTO merch_event (merch_id, reservation_id, type) VALUES (?, ?, ?)",
        (merch_id, reservation_id, type),
    )


def _transition(db, reservation_id, to_status):
    """Move a pending reservation to another status exactly once.

    Returns True if this call performed the transition. Any further
    call for a reservation that already left "pending" is a no-op, so
    confirming or cancelling twice only takes effect once.
    """
    row = db.execute(
        "UPDATE reservation SET status = ? WHERE id = ? AND status = 'pending'",
        (to_status, reservation_id),
    )

    if row.rowcount == 0:
        return False

    merch_id = db.execute(
        "SELECT merch_id FROM reservation WHERE id = ?", (reservation_id,)
    ).fetchone()["merch_id"]

    if to_status in ("cancelled", "expired"):
        db.execute("UPDATE merch SET reserved = reserved - 1 WHERE id = ?", (merch_id,))

    _event(db, merch_id, reservation_id, to_status)
    return True


def release_expired(db, now=None):
    """Release pending reservations whose deadline has passed."""
    if now is None:
        now = utcnow()

    expired = db.execute(
        "SELECT id FROM reservation WHERE status = 'pending' AND expires_at <= ?",
        (_bind(now),),
    ).fetchall()

    for row in expired:
        _transition(db, row["id"], "expired")

    return len(expired)


def reserve(db, merch_id, user_id, ttl=None, now=None):
    """Try to reserve one unit, returning the new reservation id or
    None if the item is sold out.

    The availability check and the reservation insert run inside a
    single immediate transaction, so two concurrent buyers cannot both
    take the last unit.
    """
    if ttl is None:
        ttl = current_app.config["RESERVATION_TTL"]

    if now is None:
        now = utcnow()

    db.execute("BEGIN IMMEDIATE")
    release_expired(db, now)
    row = db.execute(
        "INSERT INTO reservation (merch_id, user_id, expires_at)"
        " SELECT ?, ?, ? FROM merch WHERE id = ? AND stock > reserved",
        (merch_id, user_id, _bind(now + timedelta(seconds=ttl)), merch_id),
    )

    if row.rowcount == 0:
        # commit the expiry sweep even though nothing was reserved
        db.commit()
        return None

    reservation_id = row.lastrowid
    db.execute("UPDATE merch SET reserved = reserved + 1 WHERE id = ?", (merch_id,))
    _event(db, merch_id, reservation_id, "reserved")
    db.commit()
    return reservation_id


def confirm(db, reservation_id):
    """Confirm a pending reservation. Only the first call counts."""
    db.execute("BEGIN IMMEDIATE")
    changed = _transition(db, reservation_id, "confirmed")
    db.commit()
    return changed


def cancel(db, reservation_id):
    """Cancel a pending reservation. Only the first call counts."""
    db.execute("BEGIN IMMEDIATE")
    changed = _transition(db, reservation_id, "cancelled")
    db.commit()
    return changed


def recover(db):
    """Repair derived state after a crash or restart.

    Releases expired holds and rebuilds the cached reserved counter
    from the reservation rows, which are the source of truth.
    """
    db.execute("BEGIN IMMEDIATE")
    release_expired(db)
    db.execute(
        "UPDATE merch SET reserved = ("
        " SELECT COUNT(*) FROM reservation"
        " WHERE merch_id = merch.id AND status IN ('pending', 'confirmed'))"
    )
    db.commit()


@bp.get("/")
def index():
    """Show all merch with the currently available count."""
    db = get_db()
    release_expired(db)
    db.commit()
    items = db.execute(
        "SELECT id, name, stock, reserved, stock - reserved AS available"
        " FROM merch ORDER BY id"
    ).fetchall()
    return render_template("merch/index.html", items=items)


@bp.post("/<int:merch_id>/reserve")
@login_required
def reserve_view(merch_id):
    db = get_db()

    if reserve(db, merch_id, g.user["id"]) is None:
        flash("Sorry, that item is sold out.")

    return redirect(url_for("merch.index"))


@bp.post("/reservation/<int:reservation_id>/confirm")
@login_required
def confirm_view(reservation_id):
    confirm(get_db(), reservation_id)
    return redirect(url_for("merch.index"))


@bp.post("/reservation/<int:reservation_id>/cancel")
@login_required
def cancel_view(reservation_id):
    cancel(get_db(), reservation_id)
    return redirect(url_for("merch.index"))


@bp.get("/events")
def events():
    """Reservation state changes, so pages can poll for updates."""
    since = request.args.get("since", 0, type=int)
    rows = (
        get_db()
        .execute(
            "SELECT id, merch_id, reservation_id, type, created"
            " FROM merch_event WHERE id > ? ORDER BY id",
            (since,),
        )
        .fetchall()
    )
    return jsonify([dict(row) for row in rows])


def init_app(app):
    """Recover reservation state when the process starts."""
    app.config.setdefault("RESERVATION_TTL", 300)

    with app.app_context():
        db = get_db()
        exists = db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'merch'"
        ).fetchone()

        if exists is not None:
            try:
                recover(db)
            except sqlite3.OperationalError:
                # another process is recovering right now, it will
                # leave the data in a consistent state
                db.rollback()
