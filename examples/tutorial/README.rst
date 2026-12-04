Flaskr
======

The basic blog app built in the Flask `tutorial`_.

.. _tutorial: https://flask.palletsprojects.com/tutorial/


Install
-------

**Be sure to use the same version of the code as the version of the docs
you're reading.** You probably want the latest tagged version, but the
default Git version is the main branch. ::

    # clone the repository
    $ git clone https://github.com/pallets/flask
    $ cd flask
    # checkout the correct version
    $ git tag  # shows the tagged versions
    $ git checkout latest-tag-found-above
    $ cd examples/tutorial

Create a virtualenv and activate it::

    $ python3 -m venv .venv
    $ . .venv/bin/activate

Or on Windows cmd::

    $ py -3 -m venv .venv
    $ .venv\Scripts\activate.bat

Install Flaskr::

    $ pip install -e .

Or if you are using the main branch, install Flask from source before
installing Flaskr::

    $ pip install -e ../..
    $ pip install -e .


Run
---

.. code-block:: text

    $ flask --app flaskr init-db
    $ flask --app flaskr run --debug

Open http://127.0.0.1:5000 in a browser.


Comment moderation
------------------

Readers can reply on an article page. New comments are stored as
``pending`` and are not shown until the article author approves them. A
reply is visible only when its own status is approved and every ancestor
comment in the reply tree is approved. The article's ``comment_count``
column stores the number of comments in that visible tree.

The article author can open ``/<post-id>/moderation`` from the article
list or detail page to approve, reject, or delete comments. Comment
authors can delete their own comments; article authors can delete any
comment on their articles. Every moderation and deletion action is
recorded in ``comment_audit``.

An existing database without the comment tables or count column can be
upgraded with::

    $ flask --app flaskr migrate-db

If ``comment_count`` is ever changed manually or becomes inconsistent,
rebuild it from the visible comment tree with::

    $ flask --app flaskr repair-comment-counts


Test
----

::

    $ pip install '.[test]'
    $ pytest

Run with coverage report::

    $ coverage run -m pytest
    $ coverage report
    $ coverage html  # open htmlcov/index.html in a browser
