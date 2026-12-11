"""Merge the admin mailings and signup failure branches into one head.

Both 20261211 migrations were written on top of 20261210_reader_phrase_srs in
parallel, leaving two heads; ``flask db upgrade head`` refuses to run until they
are joined. No schema changes.
"""

revision = '20261211_merge_mailings_signup'
down_revision = ('20261211_admin_mailings', '20261211_signup_failures')
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
