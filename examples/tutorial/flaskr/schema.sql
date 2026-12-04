-- Initialize the database.
-- Drop any existing data and create empty tables.

DROP TABLE IF EXISTS comment_audit;
DROP TABLE IF EXISTS comment;
DROP TABLE IF EXISTS post;
DROP TABLE IF EXISTS user;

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
  body TEXT NOT NULL,
  comment_count INTEGER NOT NULL DEFAULT 0,
  FOREIGN KEY (author_id) REFERENCES user (id)
);

CREATE TABLE comment (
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
);

CREATE TABLE comment_audit (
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
);

CREATE INDEX idx_comment_post_parent ON comment (post_id, parent_id);
CREATE INDEX idx_comment_post_status ON comment (post_id, status);
CREATE INDEX idx_comment_audit_comment ON comment_audit (comment_id);
CREATE INDEX idx_comment_audit_post ON comment_audit (post_id);
