import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

from flaskr import create_app
from flaskr.comments import ACTION_APPROVE
from flaskr.comments import ACTION_REJECT
from flaskr.comments import APPROVED
from flaskr.comments import PENDING
from flaskr.comments import REJECTED
from flaskr.comments import create_comment
from flaskr.comments import migrate_database
from flaskr.comments import moderate_comment
from flaskr.comments import moderate_comments
from flaskr.db import get_db


def comment_count(app, post_id=1):
    with app.app_context():
        return (
            get_db()
            .execute("SELECT comment_count FROM post WHERE id = ?", (post_id,))
            .fetchone()[0]
        )


def comment_status(app, comment_id):
    with app.app_context():
        return (
            get_db()
            .execute("SELECT status FROM comment WHERE id = ?", (comment_id,))
            .fetchone()[0]
        )


def audit_actions(app, comment_id):
    with app.app_context():
        rows = (
            get_db()
            .execute(
                "SELECT action FROM comment_audit WHERE comment_id = ? ORDER BY id",
                (comment_id,),
            )
            .fetchall()
        )
        return [row[0] for row in rows]


def assert_redirect(response):
    assert response.status_code in (302, 303)


def add_comment(
    app,
    *,
    post_id=1,
    author_id=2,
    body="reader comment",
    parent_id=None,
    status=None,
    moderator_id=1,
):
    with app.app_context():
        result = create_comment(
            get_db(),
            post_id=post_id,
            author_id=author_id,
            body=body,
            parent_id=parent_id,
        )
        comment_id = result.comment_id
        if status == APPROVED:
            moderate_comment(get_db(), comment_id, ACTION_APPROVE, moderator_id)
        elif status == REJECTED:
            moderate_comment(get_db(), comment_id, ACTION_REJECT, moderator_id)
        return comment_id


def test_new_comment_starts_pending_and_is_not_visible(client, auth, app):
    auth.login("other", "other")
    response = client.post("/1/comments", data={"body": "Awaiting moderation comment"})

    assert_redirect(response)
    assert "/1" in response.headers["Location"]
    assert comment_status(app, 1) == PENDING
    assert comment_count(app) == 0
    assert audit_actions(app, 1) == ["submit"]
    assert b"Awaiting moderation comment" not in client.get("/1").data

    auth.logout()
    auth.login()
    queue = client.get("/1/moderation")
    assert queue.status_code == 200
    assert b"Awaiting moderation comment" in queue.data

    response = client.post("/comments/1/approve")
    assert_redirect(response)
    assert comment_status(app, 1) == APPROVED
    assert comment_count(app) == 1
    assert audit_actions(app, 1) == ["submit", "approve"]

    duplicate_response = client.post("/comments/1/approve")
    assert_redirect(duplicate_response)
    assert comment_status(app, 1) == APPROVED
    assert comment_count(app) == 1
    assert audit_actions(app, 1) == ["submit", "approve"]

    page = client.get("/1")
    assert b"Awaiting moderation comment" in page.data
    assert b"1 visible comment" in page.data


def test_reply_waits_for_entire_ancestor_chain(client, auth, app):
    parent_id = add_comment(app, body="pending parent")
    child_id = add_comment(
        app,
        body="approved reply under pending parent",
        parent_id=parent_id,
        status=APPROVED,
    )

    assert comment_count(app) == 0
    page = client.get("/1")
    assert b"pending parent" not in page.data
    assert b"approved reply under pending parent" not in page.data

    auth.login()
    queue = client.get("/1/moderation")
    assert b"pending parent" in queue.data
    assert b"approved reply under pending parent" in queue.data
    assert b"Hidden by status or ancestor chain" in queue.data

    client.post(f"/comments/{parent_id}/approve")

    assert comment_status(app, parent_id) == APPROVED
    assert comment_status(app, child_id) == APPROVED
    assert comment_count(app) == 2
    page = client.get("/1")
    assert b"pending parent" in page.data
    assert b"approved reply under pending parent" in page.data
    assert b"depth-1" in page.data


def test_reject_pending_parent_hides_approved_descendant(app, client, auth):
    parent_id = add_comment(app, body="parent to reject")
    child_id = add_comment(
        app,
        body="child that must stay hidden",
        parent_id=parent_id,
        status=APPROVED,
    )

    auth.login()
    response = client.post(f"/comments/{parent_id}/reject")
    assert_redirect(response)

    assert comment_status(app, parent_id) == REJECTED
    assert comment_status(app, child_id) == APPROVED
    assert comment_count(app) == 0
    assert audit_actions(app, parent_id) == ["submit", "reject"]

    page = client.get("/1")
    assert b"parent to reject" not in page.data
    assert b"child that must stay hidden" not in page.data


def test_comment_author_can_delete_own_tree_node_without_extra_audit(app, client, auth):
    parent_id = add_comment(app, author_id=2, body="my parent comment")
    child_id = add_comment(
        app,
        author_id=2,
        body="my reply",
        parent_id=parent_id,
        status=APPROVED,
    )
    with app.app_context():
        moderate_comment(get_db(), parent_id, ACTION_APPROVE, 1)
    assert comment_count(app) == 2

    auth.login("other", "other")
    response = client.post(f"/comments/{parent_id}/delete")
    assert_redirect(response)
    assert "/1#comments" in response.headers["Location"]

    assert comment_status(app, parent_id) == "deleted"
    assert comment_status(app, child_id) == APPROVED
    assert comment_count(app) == 0
    assert audit_actions(app, parent_id) == [
        "submit",
        "approve",
        "delete_self",
    ]

    duplicate = client.post(f"/comments/{parent_id}/delete")
    assert_redirect(duplicate)
    assert audit_actions(app, parent_id) == [
        "submit",
        "approve",
        "delete_self",
    ]
    assert comment_count(app) == 0

    page = client.get("/1")
    assert b"my parent comment" not in page.data
    assert b"my reply" not in page.data


def test_post_author_can_delete_another_users_comment(app, client, auth):
    comment_id = add_comment(app, author_id=2, body="reader comment by other")
    with app.app_context():
        moderate_comment(get_db(), comment_id, ACTION_APPROVE, 1)
    assert comment_count(app) == 1

    auth.login()
    response = client.post(f"/comments/{comment_id}/delete")
    assert_redirect(response)
    assert "/1/moderation" in response.headers["Location"]

    assert comment_status(app, comment_id) == "deleted"
    assert comment_count(app) == 0
    assert audit_actions(app, comment_id) == [
        "submit",
        "approve",
        "delete_by_post_author",
    ]


def test_unrelated_user_cannot_moderate_or_delete(app, client, auth):
    comment_id = add_comment(app, author_id=1, body="post authors own comment")

    auth.login("other", "other")
    assert client.get("/1/moderation").status_code == 403
    assert client.post(f"/comments/{comment_id}/approve").status_code == 403
    assert client.post(f"/comments/{comment_id}/reject").status_code == 403
    assert client.post(f"/comments/{comment_id}/delete").status_code == 403

    assert comment_status(app, comment_id) == PENDING
    assert audit_actions(app, comment_id) == ["submit"]


def test_anonymous_comment_post_requires_login(client):
    response = client.post("/1/comments", data={"body": "anonymous"})
    assert_redirect(response)
    assert response.headers["Location"] == "/auth/login"


def test_batch_approve_two_comments_updates_both_audits_and_count(app, client, auth):
    first_id = add_comment(app, body="batch one")
    second_id = add_comment(app, body="batch two")

    auth.login()
    response = client.post(
        "/1/comments/moderate",
        data={
            "action": "approve",
            "comment_ids": [str(first_id), str(second_id)],
        },
    )

    assert_redirect(response)
    assert comment_status(app, first_id) == APPROVED
    assert comment_status(app, second_id) == APPROVED
    assert comment_count(app) == 2
    assert audit_actions(app, first_id) == ["submit", "approve"]
    assert audit_actions(app, second_id) == ["submit", "approve"]

    page = client.get("/1")
    assert b"batch one" in page.data
    assert b"batch two" in page.data


def test_batch_moderation_ignores_already_processed_rows(app):
    first_id = add_comment(app, body="duplicate batch id")
    second_id = add_comment(app, body="still pending")

    with app.app_context():
        changed = moderate_comments(
            get_db(), [first_id, first_id, second_id], ACTION_APPROVE, 1
        )
        assert changed == [first_id, second_id]
        assert (
            moderate_comments(get_db(), [first_id, second_id], ACTION_APPROVE, 1) == []
        )

    assert audit_actions(app, first_id) == ["submit", "approve"]
    assert audit_actions(app, second_id) == ["submit", "approve"]
    assert comment_count(app) == 2


def test_concurrent_approval_of_same_row_records_once(app):
    comment_id = add_comment(app, body="concurrent click target")
    barrier = threading.Barrier(2)

    def approve_from_thread():
        barrier.wait()
        with app.app_context():
            result = moderate_comment(get_db(), comment_id, ACTION_APPROVE, 1)
            return result.changed

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda _: approve_from_thread(), range(2)))

    assert sorted(outcomes) == [False, True]
    assert comment_status(app, comment_id) == APPROVED
    assert comment_count(app) == 1
    assert audit_actions(app, comment_id) == ["submit", "approve"]


def test_repair_command_rebuilds_corrupted_count(app, runner):
    parent_id = add_comment(app, body="repair parent")
    add_comment(
        app,
        body="repair child",
        parent_id=parent_id,
        status=APPROVED,
    )
    with app.app_context():
        db = get_db()
        moderate_comment(db, parent_id, ACTION_APPROVE, 1)
        db.execute("UPDATE post SET comment_count = 999 WHERE id = 1")
        db.commit()

    result = runner.invoke(args=["repair-comment-counts"])
    assert result.exit_code == 0, result.output
    assert "Rebuilt visible comment counts for 1 post(s)." in result.output
    assert comment_count(app) == 2


def test_legacy_database_migration_adds_tables_columns_and_rebuilds(tmp_path):
    legacy_path = tmp_path / "legacy-flaskr.sqlite"
    legacy = sqlite3.connect(legacy_path)
    legacy.executescript(
        """
        CREATE TABLE user (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          username TEXT UNIQUE NOT NULL,
          password TEXT NOT NULL
        );
        CREATE TABLE post (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          author_id INTEGER NOT NULL,
          created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
          title TEXT NOT NULL,
          body TEXT NOT NULL
        );
        INSERT INTO user (id, username, password)
        VALUES (1, 'old-author', 'hashed-password');
        INSERT INTO post (id, author_id, title, body)
        VALUES (1, 1, 'Old post', 'Old body');
        """
    )
    legacy.commit()
    legacy.close()

    app = create_app({"TESTING": True, "DATABASE": str(legacy_path)})
    with app.app_context():
        db = get_db()
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        columns = {row["name"] for row in db.execute("PRAGMA table_info(post)")}
        assert "comment" in tables
        assert "comment_audit" in tables
        assert "comment_count" in columns

        parent_id = create_comment(
            db, post_id=1, author_id=1, body="legacy visible parent"
        ).comment_id
        child_id = create_comment(
            db,
            post_id=1,
            author_id=1,
            body="legacy visible child",
            parent_id=parent_id,
        ).comment_id
        moderate_comment(db, parent_id, ACTION_APPROVE, 1)
        moderate_comment(db, child_id, ACTION_APPROVE, 1)
        db.execute("UPDATE post SET comment_count = 123 WHERE id = 1")
        db.commit()

        migrate_database(db)
        assert (
            db.execute("SELECT comment_count FROM post WHERE id = 1").fetchone()[0] == 2
        )

    restarted_app = create_app({"TESTING": True, "DATABASE": str(legacy_path)})
    with restarted_app.app_context():
        count = (
            get_db()
            .execute("SELECT comment_count FROM post WHERE id = 1")
            .fetchone()[0]
        )
        assert count == 2


def test_migration_command_is_idempotent_and_reports_success(app, runner):
    result = runner.invoke(args=["migrate-db"])
    assert result.exit_code == 0, result.output
    assert "Comment schema is ready" in result.output

    result = runner.invoke(args=["migrate-db"])
    assert result.exit_code == 0, result.output
