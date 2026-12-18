"""The additive dispute comment migration keeps existing report rows."""


def test_dispute_comment_schema_roundtrip_on_postgresql(db_session, test_user, test_module) -> None:
    from importlib import import_module
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect, text
    from app.curriculum.answer_disputes import AnswerDispute, AnswerDisputeReport
    from app.curriculum.models import Lessons

    lesson = Lessons(module_id=test_module.id, number=1, type='quiz', title='Migration check', content={})
    db_session.add(lesson)
    db_session.flush()
    case = AnswerDispute(lesson_id=lesson.id, question_id='0', question_revision='a' * 64,
                         grader_version=1, normalized_answer_hash='b' * 64, evidence={})
    db_session.add(case)
    db_session.flush()
    report = AnswerDisputeReport(dispute_id=case.id, user_id=test_user.id, comment='test',
                                 displayed_answer='own answer')
    db_session.add(report)
    db_session.flush()
    identity = report.id
    migration = import_module('migrations.versions.20261221_dispute_comments')
    conn = db_session.connection()
    with Operations.context(MigrationContext.configure(conn)):
        migration.downgrade()
        assert 'final_exam_dispute_retries' not in inspect(conn).get_table_names()
        assert {'comment', 'displayed_answer'}.isdisjoint(
            column['name'] for column in inspect(conn).get_columns('answer_dispute_reports'))
        assert conn.scalar(text('SELECT id FROM answer_dispute_reports WHERE id=:id'), {'id': identity}) == identity
        migration.upgrade()
        assert tuple(conn.execute(text('SELECT comment, displayed_answer FROM answer_dispute_reports WHERE id=:id'), {'id': identity}).one()) == (None, None)
        assert 'final_exam_dispute_retries' in inspect(conn).get_table_names()
