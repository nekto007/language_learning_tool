"""Keep v1 and v2 published side by side and record each learner's edition.

D40/D41: a learner with v1 progress started before the first v2 A0
publication stays on v1; everyone else follows v2. Publication becomes
unique per (curriculum_version, level, number), so a v2 level can be
published without unpublishing v1.

Rolling deploy: the old code keeps working with both indexes in place of
each other — it never publishes a second module on a position by itself.
Old code may still create users with curriculum_version=1 (ORM default);
the route resolver ignores a stored 1 for accounts created after the launch,
and ``flask recompute-course-version`` corrects the stored value after the release.

D42 adds the assignment reason 'inactive_v1' (a long-idle v1 learner
restarted on v2).

Notes:
- the new partial index duplicates the unconditional unique
  idx_modules_curriculum_version_level_number on the same columns; it is kept
  because the publication rule (D40) is stated on it, and dropping either is
  a separate cleanup;
- downgrade resets every learner to 1 and clears 'inactive_v1', so manual
  admin assignments and D42 restarts are lost: before this revision the
  column was not read at all.
"""

import sqlalchemy as sa
from alembic import op

revision = '20261215_course_side_by_side'
down_revision = '20261214_course_audio_by_file'
branch_labels = None
depends_on = None

OLD_INDEX = 'idx_modules_published_level_number'
NEW_INDEX = 'idx_modules_published_version_level_number'

CLASSIFY = """
    WITH cutoff AS (
        SELECT COALESCE(
            (SELECT MIN(log.created_at)
               FROM admin_audit_log log
               JOIN admin_course_publication_audit pub ON pub.audit_id = log.id
               JOIN cefr_levels lvl ON lvl.id = log.target_id
              WHERE log.target_type = 'level' AND lvl.code = 'A0'
                AND cardinality(pub.published_after) > 0),
            TIMESTAMP '2026-12-14 00:00:00'
        ) AS at
    )
    UPDATE users SET curriculum_version = CASE WHEN EXISTS (
        SELECT 1 FROM lesson_progress lp
          JOIN lessons l ON l.id = lp.lesson_id
          JOIN modules m ON m.id = l.module_id
         WHERE lp.user_id = users.id AND m.curriculum_version = 1
           AND COALESCE(lp.started_at, lp.last_activity, lp.completed_at) < (SELECT at FROM cutoff)
    ) THEN 1 ELSE 2 END
"""


REASON_CHECK = 'ck_users_curriculum_assignment_reason'
OLD_REASONS = "('signup', 'zero_lessons_batch', 'admin')"
NEW_REASONS = "('signup', 'zero_lessons_batch', 'admin', 'inactive_v1')"


def upgrade() -> None:
    op.drop_constraint(REASON_CHECK, 'users', type_='check')
    op.create_check_constraint(
        REASON_CHECK, 'users', f'curriculum_assignment_reason IS NULL OR curriculum_assignment_reason IN {NEW_REASONS}',
    )
    op.alter_column('users', 'curriculum_version', server_default='2')
    op.execute(CLASSIFY)
    op.create_index(
        NEW_INDEX, 'modules', ['curriculum_version', 'level_id', 'number'], unique=True,
        postgresql_where=sa.text("publication_status = 'published'"),
    )
    op.drop_index(OLD_INDEX, table_name='modules')


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM modules WHERE publication_status = 'published'
                GROUP BY level_id, number HAVING COUNT(*) > 1
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade: v1 and v2 are published on the same level positions';
            END IF;
        END
        $$;
    """)
    op.create_index(
        OLD_INDEX, 'modules', ['level_id', 'number'], unique=True,
        postgresql_where=sa.text("publication_status = 'published'"),
    )
    op.drop_index(NEW_INDEX, table_name='modules')
    # Before this revision the flag was never read for routing and every row held the default 1.
    op.execute("UPDATE users SET curriculum_version = 1, curriculum_assignment_reason = NULL "
               "WHERE curriculum_assignment_reason = 'inactive_v1'")
    op.execute('UPDATE users SET curriculum_version = 1')
    op.alter_column('users', 'curriculum_version', server_default='1')
    op.drop_constraint(REASON_CHECK, 'users', type_='check')
    op.create_check_constraint(
        REASON_CHECK, 'users', f'curriculum_assignment_reason IS NULL OR curriculum_assignment_reason IN {OLD_REASONS}',
    )
