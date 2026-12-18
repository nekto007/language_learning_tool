# app/admin/__init__.py

"""
Admin module initialization
Handles blueprint registration and avoids circular imports
"""


def register_admin_routes(flask_app):
    """Register all admin routes with the Flask app"""

    # Import the main admin blueprint (this creates the blueprint object)
    # Note: Renamed from routes.py to main_routes.py to avoid conflict with routes/ package
    # Import and register book course routes BEFORE registering the blueprint
    from app.admin.book_courses import register_book_course_routes
    from app.admin.main_routes import admin
    register_book_course_routes(admin)

    # Import and register module management routes
    from app.admin.modules import register_module_admin_routes
    register_module_admin_routes(admin)

    # Import quiz decks routes (they are already added via @admin.route decorators)
    # Import curriculum routes (cultural notes and other @admin.route decorators)
    import app.admin.curriculum  # noqa: F401
    import app.admin.quiz_decks  # noqa: F401

    # Import and register book routes blueprint
    from app.admin.routes.book_routes import book_bp
    flask_app.register_blueprint(book_bp, url_prefix='/admin')
    from app.admin.routes.short_reading_routes import short_reading_bp
    flask_app.register_blueprint(short_reading_bp, url_prefix='/admin')
    from app.admin.routes.sentence_translation_routes import sentence_translation_bp
    flask_app.register_blueprint(sentence_translation_bp, url_prefix='/admin/sentence-translations')
    from app.admin.routes.placement_bank_routes import placement_bank_bp
    flask_app.register_blueprint(placement_bank_bp, url_prefix='/admin')
    from app.admin.routes.public_copy_routes import public_copy_bp
    flask_app.register_blueprint(public_copy_bp, url_prefix='/admin')

    # Import and register curriculum routes blueprint
    from app.admin.routes.curriculum_routes import curriculum_bp
    flask_app.register_blueprint(curriculum_bp, url_prefix='/admin')

    from app.admin.routes.course_v2 import course_v2_bp
    flask_app.register_blueprint(course_v2_bp)

    from app.admin.routes.content_packages import content_packages_bp
    flask_app.register_blueprint(content_packages_bp, url_prefix='/admin')

    from app.admin.routes.answer_disputes import answer_disputes_bp
    flask_app.register_blueprint(answer_disputes_bp, url_prefix='/admin')
    from app.admin.routes.writing_reviews import writing_reviews_admin
    flask_app.register_blueprint(writing_reviews_admin, url_prefix='/admin')

    from app.admin.routes.materials import materials_bp
    flask_app.register_blueprint(materials_bp, url_prefix='/admin')

    # Import and register word routes blueprint
    from app.admin.routes.word_routes import word_bp
    flask_app.register_blueprint(word_bp, url_prefix='/admin')

    # Import and register audio routes blueprint
    from app.admin.routes.audio_routes import audio_bp
    flask_app.register_blueprint(audio_bp, url_prefix='/admin')

    # Import and register topic routes blueprint
    from app.admin.routes.topic_routes import topic_bp
    flask_app.register_blueprint(topic_bp, url_prefix='/admin')

    # Curated themed word sets (learner-facing catalogue)
    from app.admin.routes.word_set_routes import word_set_bp
    flask_app.register_blueprint(word_set_bp, url_prefix='/admin')

    # Import and register collection routes blueprint
    from app.admin.routes.collection_routes import collection_bp
    flask_app.register_blueprint(collection_bp, url_prefix='/admin')

    # Import and register user routes blueprint
    from app.admin.routes.user_routes import user_bp
    flask_app.register_blueprint(user_bp, url_prefix='/admin')

    from app.admin.routes.account_deletion_routes import account_deletion_bp
    flask_app.register_blueprint(account_deletion_bp, url_prefix='/admin')

    # Import and register system routes blueprint
    from app.admin.routes.system_routes import system_bp
    flask_app.register_blueprint(system_bp, url_prefix='/admin')

    # Import and register Grammar Lab admin routes blueprint
    from app.admin.routes.grammar_lab_routes import grammar_lab_bp
    flask_app.register_blueprint(grammar_lab_bp, url_prefix='/admin')
    from app.admin.routes.guided_topics import guided_topics_bp
    flask_app.register_blueprint(guided_topics_bp, url_prefix='/admin')

    # Import and register settings routes blueprint
    from app.admin.routes.settings_routes import settings_bp
    flask_app.register_blueprint(settings_bp, url_prefix='/admin')

    from app.admin.routes.premium_routes import premium_admin_bp
    flask_app.register_blueprint(premium_admin_bp, url_prefix='/admin')

    # Import and register SEO analytics routes blueprint
    from app.admin.routes.seo_routes import seo_bp
    flask_app.register_blueprint(seo_bp, url_prefix='/admin')

    # Import and register user activity feed routes blueprint
    from app.admin.routes.activity_routes import activity_bp
    flask_app.register_blueprint(activity_bp, url_prefix='/admin')

    from app.admin.routes.mailings import mailings_bp
    flask_app.register_blueprint(mailings_bp, url_prefix='/admin/mailings')

    from app.admin.routes.growth_routes import growth_bp
    flask_app.register_blueprint(growth_bp, url_prefix='/admin')

    # Import and register admin audit log routes blueprint
    from app.admin.routes.audit_routes import audit_bp
    flask_app.register_blueprint(audit_bp, url_prefix='/admin')

    # Import and register admin dashboard / content-quality routes blueprint
    from app.admin.routes.dashboard_routes import dashboard_bp
    flask_app.register_blueprint(dashboard_bp, url_prefix='/admin')

    from app.admin.routes.inbox_routes import inbox_bp
    flask_app.register_blueprint(inbox_bp, url_prefix='/admin')

    # Import and register admin feedback inbox blueprint
    from app.admin.routes.feedback_routes import feedback_admin_bp
    flask_app.register_blueprint(feedback_admin_bp, url_prefix='/admin')

    from app.admin.routes.learner_failure_routes import learner_failure_admin_bp
    flask_app.register_blueprint(learner_failure_admin_bp, url_prefix='/admin')

    # Import and register acquisition attribution blueprint
    from app.admin.routes.acquisition_routes import acquisition_bp
    flask_app.register_blueprint(acquisition_bp, url_prefix='/admin')

    # Import and register Telegram channel publisher admin blueprint
    from app.admin.routes.telegram_channel_routes import telegram_channel_bp
    flask_app.register_blueprint(telegram_channel_bp, url_prefix='/admin')

    # Import and register word-contrast pairs admin blueprint
    from app.admin.routes.word_contrast_routes import word_contrast_bp
    flask_app.register_blueprint(word_contrast_bp, url_prefix='/admin')

    # Now register the complete blueprint with all routes
    flask_app.register_blueprint(admin)
