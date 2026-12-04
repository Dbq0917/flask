from dataclasses import dataclass

import click
from flask import Blueprint
from flask import flash
from flask import g
from flask import redirect
from flask import render_template
from flask import request
from flask import url_for
from flask.cli import with_appcontext
from werkzeug.exceptions import abort

from .auth import login_required
from .db import get_db

bp = Blueprint("comments", __name__)

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
DELETED = "deleted"

ACTION_SUBMIT = "submit"
ACTION_APPROVE = "approve"
ACTION_REJECT = "reject"
ACTION_DELETE_SELF = "delete_self"
ACTION_DELETE_BY_POST_AUTHOR = "delete_by_post_author"

COMMENT_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS comment (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    parent_id INTEGER,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'rejected', 'deleted')),
    created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    reviewed_at TIMESTAMP,
    reviewer_id INTEGER,
    FOREIGN KEY (post_id) REFERENCES post (id) ON DELETE CASCADE,
    FOREIGN KEY (author_id) REFERENCES user (id),
    FOREIGN KEY (parent_id) REFERENCES comment (id) ON DELETE CASCADE,
    FOREIGN KEY (reviewer_id) REFERENCES user (id)
)
"""

AUDIT_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS comment_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    comment_id INTEGER NOT NULL,
    post_id INTEGER NOT NULL,
    actor_id INTEGER,
    action TEXT NOT NULL CHECK (
        action IN (
            'submit', 'approve', 'reject',
            'delete_self', 'delete_by_post_author'
        )
    ),
    from_status TEXT,
    to_status TEXT NOT NULL,
    detail TEXT,
    created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (comment_id) REFERENCES comment (id) ON DELETE CASCADE,
    FOREIGN KEY (post_id) REFERENCES post (id) ON DELETE CASCADE,
    FOREIGN KEY (actor_id) REFERENCES user (id)
)
"""

COMMENT_INDEXES_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_comment_post_parent "
    "ON comment (post_id, parent_id)",
    "CREATE INDEX IF NOT EXISTS idx_comment_post_status ON comment (post_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_comment_audit_comment "
    "ON comment_audit (comment_id)",
    "CREATE INDEX IF NOT EXISTS idx_comment_audit_post ON comment_audit (post_id)",
)

VISIBLE_TREE_CTE = """
WITH RECURSIVE visible_comment (id) AS (
    SELECT id
    FROM comment
    WHERE post_id = ?
      AND parent_id IS NULL
      AND status = 'approved'
    UNION ALL
    SELECT child.id
    FROM comment AS child
    JOIN visible_comment AS parent
      ON child.parent_id = parent.id
    WHERE child.post_id = ?
      AND child.status = 'approved'
)
"""


class CommentNotFound(LookupError):
    """The comment or its article does not exist."""


class CommentPermissionError(PermissionError):
    """The current user may not moderate or delete the comment."""


@dataclass(frozen=True)
class CommentMutationResult:
    changed: bool
    comment_id: int
    post_id: int
    action: str
    from_status: str | None
    to_status: str | None
    visible_count: int | None = None


def _comment_with_post(db, comment_id):
    return db.execute(
        """
        SELECT c.*, p.author_id AS post_author_id, p.title AS post_title
        FROM comment AS c
        JOIN post AS p ON p.id = c.post_id
        WHERE c.id = ?
        """,
        (comment_id,),
    ).fetchone()


def visible_comment_count(db, post_id):
    """Count comments whose complete ancestor chain is approved."""
    return db.execute(
        VISIBLE_TREE_CTE + "SELECT COUNT(*) FROM visible_comment",
        (post_id, post_id),
    ).fetchone()[0]


def rebuild_comment_counts(db, post_id=None):
    """Rebuild ``post.comment_count`` from the visible comment tree."""
    post_table_exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'post'"
    ).fetchone()
    if post_table_exists is None:
        return {}

    if post_id is None:
        post_ids = [row[0] for row in db.execute("SELECT id FROM post ORDER BY id")]
    else:
        post_ids = [post_id]

    counts = {}
    for current_post_id in post_ids:
        count = visible_comment_count(db, current_post_id)
        db.execute(
            "UPDATE post SET comment_count = ? WHERE id = ?",
            (count, current_post_id),
        )
        counts[current_post_id] = count

    return counts


def migrate_database(db):
    """Add comment tables and the count column to an existing database."""
    post_exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'post'"
    ).fetchone()
    user_exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'user'"
    ).fetchone()
    if post_exists is None or user_exists is None:
        return

    db.execute(COMMENT_TABLE_SQL)
    db.execute(AUDIT_TABLE_SQL)
    for statement in COMMENT_INDEXES_SQL:
        db.execute(statement)
    db.commit()

    columns = {row["name"] for row in db.execute("PRAGMA table_info(post)")}
    if "comment_count" not in columns:
        db.execute(
            "ALTER TABLE post ADD COLUMN comment_count INTEGER NOT NULL DEFAULT 0"
        )
    db.commit()

    rebuild_comment_counts(db)
    db.commit()


def list_visible_comments(db, post_id):
    """Return visible comment rows in creation order."""
    return db.execute(
        VISIBLE_TREE_CTE
        + """
        SELECT c.id, c.post_id, c.author_id, c.parent_id, c.body,
               c.status, c.created, c.reviewed_at, c.reviewer_id,
               u.username AS author_username
        FROM comment AS c
        JOIN visible_comment AS visible ON visible.id = c.id
        JOIN user AS u ON u.id = c.author_id
        ORDER BY c.created ASC, c.id ASC
        """,
        (post_id, post_id),
    ).fetchall()


def build_comment_tree(rows):
    """Build nested dictionaries from ordered visible comment rows."""
    nodes = {}
    for row in rows:
        node = dict(row)
        node["children"] = []
        nodes[node["id"]] = node

    roots = []
    for node in nodes.values():
        parent = nodes.get(node["parent_id"]) if node["parent_id"] else None
        if parent is None:
            roots.append(node)
        else:
            parent["children"].append(node)

    return roots


def list_moderation_comments(db, post_id):
    """Return non-deleted comments for the article author's queue."""
    return db.execute(
        VISIBLE_TREE_CTE
        + """
        SELECT c.*, u.username AS author_username,
               reviewer.username AS reviewer_username,
               CASE WHEN visible.id IS NULL THEN 0 ELSE 1 END AS is_visible
        FROM comment AS c
        JOIN user AS u ON u.id = c.author_id
        LEFT JOIN user AS reviewer ON reviewer.id = c.reviewer_id
        LEFT JOIN visible_comment AS visible ON visible.id = c.id
        WHERE c.post_id = ?
          AND c.status != 'deleted'
        ORDER BY
            CASE c.status
                WHEN 'pending' THEN 0
                WHEN 'approved' THEN 1
                ELSE 2
            END,
            c.created ASC,
            c.id ASC
        """,
        (post_id, post_id, post_id),
    ).fetchall()


def create_comment(db, *, post_id, author_id, body, parent_id=None):
    body = (body or "").strip()
    if not body:
        raise ValueError("Comment body is required.")

    post = db.execute("SELECT id FROM post WHERE id = ?", (post_id,)).fetchone()
    if post is None:
        raise CommentNotFound

    if parent_id is not None:
        parent = db.execute(
            "SELECT post_id FROM comment WHERE id = ?", (parent_id,)
        ).fetchone()
        if parent is None or parent["post_id"] != post_id:
            raise ValueError("Parent comment does not belong to this article.")

    db.execute("BEGIN IMMEDIATE")
    try:
        cursor = db.execute(
            """
            INSERT INTO comment (post_id, author_id, parent_id, body, status)
            VALUES (?, ?, ?, ?, ?)
            """,
            (post_id, author_id, parent_id, body, PENDING),
        )
        comment_id = cursor.lastrowid
        db.execute(
            """
            INSERT INTO comment_audit (
                comment_id, post_id, actor_id, action,
                from_status, to_status
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                comment_id,
                post_id,
                author_id,
                ACTION_SUBMIT,
                None,
                PENDING,
            ),
        )
        counts = rebuild_comment_counts(db, post_id)
        db.commit()
    except Exception:
        db.rollback()
        raise

    return CommentMutationResult(
        changed=True,
        comment_id=comment_id,
        post_id=post_id,
        action=ACTION_SUBMIT,
        from_status=None,
        to_status=PENDING,
        visible_count=counts[post_id],
    )


def moderate_comment(db, comment_id, action, actor_id):
    if action not in (ACTION_APPROVE, ACTION_REJECT):
        raise ValueError("Unknown moderation action.")

    comment = _comment_with_post(db, comment_id)
    if comment is None:
        raise CommentNotFound
    if comment["post_author_id"] != actor_id:
        raise CommentPermissionError

    new_status = APPROVED if action == ACTION_APPROVE else REJECTED
    db.execute("BEGIN IMMEDIATE")
    try:
        current = db.execute(
            "SELECT status FROM comment WHERE id = ?", (comment_id,)
        ).fetchone()
        if current is None:
            db.rollback()
            raise CommentNotFound

        from_status = current["status"]
        if from_status != PENDING:
            db.rollback()
            return CommentMutationResult(
                changed=False,
                comment_id=comment_id,
                post_id=comment["post_id"],
                action=action,
                from_status=from_status,
                to_status=from_status,
            )

        cursor = db.execute(
            """
            UPDATE comment
            SET status = ?, reviewed_at = CURRENT_TIMESTAMP, reviewer_id = ?
            WHERE id = ? AND status = ?
            """,
            (new_status, actor_id, comment_id, PENDING),
        )
        if cursor.rowcount != 1:
            db.rollback()
            return CommentMutationResult(
                changed=False,
                comment_id=comment_id,
                post_id=comment["post_id"],
                action=action,
                from_status=PENDING,
                to_status=PENDING,
            )

        db.execute(
            """
            INSERT INTO comment_audit (
                comment_id, post_id, actor_id, action,
                from_status, to_status
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                comment_id,
                comment["post_id"],
                actor_id,
                action,
                PENDING,
                new_status,
            ),
        )
        counts = rebuild_comment_counts(db, comment["post_id"])
        db.commit()
    except Exception:
        db.rollback()
        raise

    return CommentMutationResult(
        changed=True,
        comment_id=comment_id,
        post_id=comment["post_id"],
        action=action,
        from_status=PENDING,
        to_status=new_status,
        visible_count=counts[comment["post_id"]],
    )


def moderate_comments(db, comment_ids, action, actor_id):
    if action not in (ACTION_APPROVE, ACTION_REJECT):
        raise ValueError("Unknown moderation action.")

    ordered_ids = list(dict.fromkeys(comment_ids))
    changed_results = []
    affected_post_ids = set()

    db.execute("BEGIN IMMEDIATE")
    try:
        for comment_id in ordered_ids:
            comment = _comment_with_post(db, comment_id)
            if comment is None:
                raise CommentNotFound
            if comment["post_author_id"] != actor_id:
                raise CommentPermissionError

            current = db.execute(
                "SELECT status FROM comment WHERE id = ?", (comment_id,)
            ).fetchone()
            if current is None or current["status"] != PENDING:
                continue

            new_status = APPROVED if action == ACTION_APPROVE else REJECTED
            cursor = db.execute(
                """
                UPDATE comment
                SET status = ?, reviewed_at = CURRENT_TIMESTAMP,
                    reviewer_id = ?
                WHERE id = ? AND status = ?
                """,
                (new_status, actor_id, comment_id, PENDING),
            )
            if cursor.rowcount != 1:
                continue

            db.execute(
                """
                INSERT INTO comment_audit (
                    comment_id, post_id, actor_id, action,
                    from_status, to_status
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    comment_id,
                    comment["post_id"],
                    actor_id,
                    action,
                    PENDING,
                    new_status,
                ),
            )
            changed_results.append(comment_id)
            affected_post_ids.add(comment["post_id"])

        for post_id in affected_post_ids:
            rebuild_comment_counts(db, post_id)
        db.commit()
    except Exception:
        db.rollback()
        raise

    return changed_results


def delete_comment(db, comment_id, actor_id):
    comment = _comment_with_post(db, comment_id)
    if comment is None:
        raise CommentNotFound

    is_comment_author = comment["author_id"] == actor_id
    is_post_author = comment["post_author_id"] == actor_id
    if not is_comment_author and not is_post_author:
        raise CommentPermissionError

    action = ACTION_DELETE_SELF if is_comment_author else ACTION_DELETE_BY_POST_AUTHOR

    db.execute("BEGIN IMMEDIATE")
    try:
        current = db.execute(
            "SELECT status FROM comment WHERE id = ?", (comment_id,)
        ).fetchone()
        if current is None:
            db.rollback()
            raise CommentNotFound

        from_status = current["status"]
        if from_status == DELETED:
            db.rollback()
            return CommentMutationResult(
                changed=False,
                comment_id=comment_id,
                post_id=comment["post_id"],
                action=action,
                from_status=DELETED,
                to_status=DELETED,
            )

        cursor = db.execute(
            """
            UPDATE comment
            SET status = 'deleted', reviewed_at = CURRENT_TIMESTAMP,
                reviewer_id = ?
            WHERE id = ? AND status = ?
            """,
            (actor_id, comment_id, from_status),
        )
        if cursor.rowcount != 1:
            db.rollback()
            return CommentMutationResult(
                changed=False,
                comment_id=comment_id,
                post_id=comment["post_id"],
                action=action,
                from_status=from_status,
                to_status=from_status,
            )

        db.execute(
            """
            INSERT INTO comment_audit (
                comment_id, post_id, actor_id, action,
                from_status, to_status
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                comment_id,
                comment["post_id"],
                actor_id,
                action,
                from_status,
                DELETED,
            ),
        )
        counts = rebuild_comment_counts(db, comment["post_id"])
        db.commit()
    except Exception:
        db.rollback()
        raise

    return CommentMutationResult(
        changed=True,
        comment_id=comment_id,
        post_id=comment["post_id"],
        action=action,
        from_status=from_status,
        to_status=DELETED,
        visible_count=counts[comment["post_id"]],
    )


def delete_post_comments(db, post_id):
    db.execute("DELETE FROM comment_audit WHERE post_id = ?", (post_id,))
    db.execute("DELETE FROM comment WHERE post_id = ?", (post_id,))


@bp.post("/<int:post_id>/comments")
@login_required
def create_comment_route(post_id):
    body = request.form.get("body", "")
    parent_raw = request.form.get("parent_id", "")
    parent_id = None

    if parent_raw:
        try:
            parent_id = int(parent_raw)
        except (TypeError, ValueError):
            abort(400)

    try:
        result = create_comment(
            get_db(),
            post_id=post_id,
            author_id=g.user["id"],
            body=body,
            parent_id=parent_id,
        )
    except CommentNotFound:
        abort(404)
    except ValueError as error:
        flash(str(error))
        return redirect(url_for("blog.detail", id=post_id, _anchor="comments"))

    flash("Comment submitted. It will appear after the article author approves it.")
    return redirect(url_for("blog.detail", id=result.post_id, _anchor="comments"))


@bp.get("/<int:post_id>/moderation")
@login_required
def moderation_queue(post_id):
    from .blog import get_post

    post = get_post(post_id)
    comments = list_moderation_comments(get_db(), post_id)
    return render_template("blog/moderation.html", post=post, comments=comments)


@bp.post("/<int:post_id>/comments/moderate")
@login_required
def moderate_selected(post_id):
    from .blog import get_post

    get_post(post_id)
    action = request.form.get("action", "")
    try:
        comment_ids = [int(value) for value in request.form.getlist("comment_ids")]
    except (TypeError, ValueError):
        abort(400)

    if action not in (ACTION_APPROVE, ACTION_REJECT):
        abort(400)

    try:
        changed_ids = moderate_comments(get_db(), comment_ids, action, g.user["id"])
    except CommentNotFound:
        abort(404)
    except CommentPermissionError:
        abort(403)

    if changed_ids:
        verb = "approved" if action == ACTION_APPROVE else "rejected"
        flash(f"{len(changed_ids)} comment(s) {verb}.")
    else:
        flash("No pending comments were changed.")
    return redirect(url_for("comments.moderation_queue", post_id=post_id))


def _moderate_one(comment_id, action):
    try:
        result = moderate_comment(get_db(), comment_id, action, g.user["id"])
    except CommentNotFound:
        abort(404)
    except CommentPermissionError:
        abort(403)

    if result.changed:
        verb = "approved" if action == ACTION_APPROVE else "rejected"
        flash(f"Comment {result.comment_id} {verb}.")
    else:
        flash("That comment was already moderated, so no duplicate record was added.")
    return redirect(url_for("comments.moderation_queue", post_id=result.post_id))


@bp.post("/comments/<int:comment_id>/approve")
@login_required
def approve_comment(comment_id):
    return _moderate_one(comment_id, ACTION_APPROVE)


@bp.post("/comments/<int:comment_id>/reject")
@login_required
def reject_comment(comment_id):
    return _moderate_one(comment_id, ACTION_REJECT)


@bp.post("/comments/<int:comment_id>/delete")
@login_required
def delete_comment_route(comment_id):
    try:
        result = delete_comment(get_db(), comment_id, g.user["id"])
    except CommentNotFound:
        abort(404)
    except CommentPermissionError:
        abort(403)

    if result.changed:
        flash("Comment deleted.")
    else:
        flash("That comment was already deleted.")

    if result.action == ACTION_DELETE_BY_POST_AUTHOR:
        return redirect(url_for("comments.moderation_queue", post_id=result.post_id))
    return redirect(url_for("blog.detail", id=result.post_id, _anchor="comments"))


@click.command("migrate-db")
@with_appcontext
def migrate_db_command():
    """Create comment tables and rebuild comment counts."""
    migrate_database(get_db())
    click.echo("Comment schema is ready and comment counts were rebuilt.")


@click.command("repair-comment-counts")
@with_appcontext
def repair_comment_counts_command():
    """Recalculate post comment counts from the visible comment tree."""
    counts = rebuild_comment_counts(get_db())
    get_db().commit()
    click.echo(f"Rebuilt visible comment counts for {len(counts)} post(s).")


def init_app(app):
    app.cli.add_command(migrate_db_command)
    app.cli.add_command(repair_comment_counts_command)
