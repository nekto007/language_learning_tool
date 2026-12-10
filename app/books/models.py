# app/books/models.py

from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import BigInteger, CheckConstraint, Column, Date, DateTime, FetchedValue
from sqlalchemy import Enum as SQLAEnum
from sqlalchemy import Float, ForeignKey, Index, Integer, SmallInteger, String, Text, UniqueConstraint, text
from sqlalchemy.orm import deferred, relationship

from app.utils.db import db
from app.utils.types import JSONBCompat, TSVectorCompat


class TaskType(Enum):
    reading_mcq = 'reading_mcq'
    match_headings = 'match_headings'
    open_cloze = 'open_cloze'
    word_formation = 'word_formation'
    keyword_transform = 'keyword_transform'
    grammar_sheet = 'grammar_sheet'
    vocabulary = 'vocabulary'
    reading_passage = 'reading_passage'
    final_test = 'final_test'


class Book(db.Model):
    __tablename__ = 'book'

    id = Column(Integer, primary_key=True, autoincrement=True)
    slug = Column(String(100), unique=True, nullable=True)  # Used for both book and course identification
    title = Column(String(255), nullable=False)
    author = Column(String(255), nullable=False)
    chapters_cnt = Column(Integer, nullable=False)
    lang = Column(String(10), default='en')
    level = Column(String(2), nullable=True)
    summary = Column(Text)  # Book annotation/description
    words_total = Column(Integer, default=0)
    unique_words = Column(Integer, default=0)
    # Publisher-granted free access is independent of copyright status.
    is_free_access = Column(db.Boolean, nullable=False, default=False, server_default='false')
    reading = Column(JSONBCompat, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    cover_image = Column(String(255))
    
    # Visibility: False means draft, not shown to regular users
    is_published = Column(db.Boolean, default=True, nullable=False, server_default='true')

    # Course generation fields
    create_course = Column(db.Boolean, default=False, nullable=False)

    # Rights / licensing metadata. ``rights_status='public_domain'`` exposes the
    # book to every registered user without the optional ``books`` module;
    # ``licensed`` / ``companion_only`` require admin to grant the module.
    rights_status = Column(
        String(20), nullable=False, default='companion_only',
        server_default='companion_only',
    )
    machine_translation_allowed = Column(db.Boolean, nullable=False, default=False, server_default='false')
    source_url = Column(Text, nullable=True)
    source_edition_id = Column(String(255), nullable=True)
    source_format = Column(String(12), nullable=True)
    license_type = Column(String(100), nullable=True)
    permission_document = Column(Text, nullable=True)
    allowed_text_percent = Column(
        Integer, nullable=False, default=100, server_default='100',
    )
    audio_rights_status = Column(
        String(20), nullable=False, default='companion_only',
        server_default='companion_only',
    )
    commercial_use_allowed = Column(
        db.Boolean, nullable=False, default=False, server_default='false',
    )
    territory = Column(
        String(100), nullable=False, default='worldwide',
        server_default='worldwide',
    )
    expiration_date = Column(Date, nullable=True)
    # The PostgreSQL trigger advances this together with the fields that govern text access.
    text_policy_revision = Column(BigInteger, nullable=False, server_default='1', server_onupdate=FetchedValue())

    words = relationship("CollectionWords", secondary="word_book_link", back_populates="books")
    chapters = relationship("Chapter", back_populates="book", cascade="all, delete-orphan")
    blocks = relationship("Block", back_populates="book", cascade="all, delete-orphan")

    __table_args__ = (
        CheckConstraint(
            "rights_status IN ('public_domain', 'licensed', 'companion_only')",
            name='ck_book_rights_status',
        ),
        CheckConstraint(
            "audio_rights_status IN ('public_domain', 'licensed', 'companion_only', 'none')",
            name='ck_book_audio_rights_status',
        ),
        CheckConstraint(
            'allowed_text_percent >= 0 AND allowed_text_percent <= 100',
            name='ck_book_allowed_text_percent',
        ),
        Index('idx_book_rights_status', 'rights_status'),
    )

    def __repr__(self):
        return f"<Book {self.id}: {self.title}>"

    @property
    def is_public_domain(self) -> bool:
        return self.rights_status == 'public_domain'

    @property
    def is_short_reading(self) -> bool:
        return isinstance(self.reading, dict) and self.reading.get('format') in {'short_text', 'dialogue', 'story'}

    @property
    def reading_label(self) -> str:
        if not self.is_short_reading:
            return 'Книга'
        return {'short_text': 'Короткий текст', 'dialogue': 'Диалог', 'story': 'История'}[self.reading['format']]

    @property
    def license_is_expired(self) -> bool:
        # public_domain has no expiration concept — copyright term is over.
        if self.rights_status == 'public_domain':
            return False
        if self.expiration_date is None:
            return False
        # Compare against the UTC date — the same basis used by
        # accessible_books_filter (datetime.now(timezone.utc).date()). Using
        # the server-local date here would let a non-UTC server show a book in
        # the catalog (UTC filter) while open returned 403 (local model check),
        # or vice versa, near midnight.
        from datetime import datetime, timezone
        return self.expiration_date < datetime.now(timezone.utc).date()


class SentenceTranslation(db.Model):
    __tablename__ = 'sentence_translations'

    id = Column(Integer, primary_key=True)
    source_hash = Column(String(64), nullable=False, unique=True)
    source_text = Column(Text, nullable=False)
    translation = Column(Text, nullable=False)
    origin = Column(String(8), nullable=False)
    model = Column(String(128))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=db.func.now())
    last_used_at = Column(DateTime(timezone=True))
    hits = Column(Integer, nullable=False, server_default='0')

    __table_args__ = (
        CheckConstraint("origin IN ('manual', 'openai')", name='ck_sentence_translation_origin'),
    )


class SentenceTranslationUsage(db.Model):
    __tablename__ = 'sentence_translation_usage'

    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    study_day = Column(Date, primary_key=True)
    misses = Column(Integer, nullable=False)


class Chapter(db.Model):
    """One chapter of a book"""
    __tablename__ = 'chapter'

    id = Column(Integer, primary_key=True, autoincrement=True)
    book_id = Column(Integer, ForeignKey('book.id', ondelete='CASCADE'), nullable=False)
    chap_num = Column(Integer, nullable=False)  # 1...17
    title = Column(String(255), nullable=False)
    words = Column(Integer, nullable=False)
    text_raw = Column(Text, nullable=False)  # Full chapter text
    # PostgreSQL advances this on committed text changes. Ordinary readers do not select it.
    text_generation = deferred(Column(BigInteger, nullable=False, server_default='1'))
    audio_url = Column(Text)  # Optional S3 URL for audio
    ts_idx = Column(TSVectorCompat)  # Full-text search index
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    # Relationships
    book = relationship("Book", back_populates="chapters")
    blocks = relationship("Block", secondary="block_chapter", back_populates="chapters")
    progress = relationship("UserChapterProgress", back_populates="chapter", cascade="all, delete-orphan")

    __table_args__ = (
        UniqueConstraint('book_id', 'chap_num', name='uix_book_chapter'),
        Index('idx_chapter_fts', 'ts_idx', postgresql_using='gin'),
    )

    def __repr__(self):
        return f"<Chapter {self.chap_num} of Book {self.book_id}>"


class BookChapterIndexJob(db.Model):
    """Durable state of the latest vocabulary indexing request for a book."""

    __tablename__ = 'book_chapter_index_jobs'

    book_id = Column(Integer, ForeignKey('book.id', ondelete='CASCADE'), primary_key=True)
    chapters = Column(JSONBCompat, nullable=False)
    status = Column(String(16), nullable=False)
    attempts = Column(SmallInteger, nullable=False, default=0, server_default='0')
    available_at = Column(DateTime(timezone=True), nullable=False)
    lease_until = Column(DateTime(timezone=True))
    token = Column(String(32))
    finished_at = Column(DateTime(timezone=True))
    error_code = Column(String(32))

    __table_args__ = (
        CheckConstraint("status IN ('queued', 'running', 'retry', 'done', 'failed')",
                        name='ck_book_chapter_index_status'),
        Index('ix_book_chapter_index_available', 'status', 'available_at', 'book_id'),
        Index('ix_book_chapter_index_lease', 'status', 'lease_until', 'book_id'),
    )


chapter_text_revision_cache = db.Table(
    'chapter_text_revision_cache',
    Column('chapter_id', Integer, ForeignKey('chapter.id', ondelete='CASCADE'), primary_key=True),
    Column('effective_percent', SmallInteger, primary_key=True),
    Column('projection', String(6), primary_key=True),
    Column('generation', BigInteger, nullable=False),
    Column('revision', String(67), nullable=False),
    CheckConstraint('effective_percent BETWEEN 1 AND 100', name='ck_chapter_revision_percent'),
    CheckConstraint("projection IN ('reader', 'admin')", name='ck_chapter_revision_projection'),
)


# Модель для отслеживания прогресса чтения

class Bookmark(db.Model):
    """
    Bookmarks for reading positions in books
    """
    __tablename__ = 'bookmarks'

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    book_id = Column(Integer, ForeignKey('book.id', ondelete='CASCADE'), nullable=False)

    name = Column(String(255), nullable=False)
    position = Column(Integer, default=0)  # Position in pixels for scrolling
    context = Column(Text)  # Short text snippet for context
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    # Relationships
    user = relationship('User', backref=db.backref('bookmarks', lazy='dynamic'))
    book = relationship('Book', backref=db.backref('bookmarks', lazy='dynamic'))

    __table_args__ = (
        Index('idx_bookmarks_user', 'user_id'),
        Index('idx_bookmarks_book', 'book_id'),
        Index('idx_bookmarks_user_book', 'user_id', 'book_id'),
    )

    def __repr__(self):
        return f"<Bookmark {self.id}: {self.name}>"


class Block(db.Model):
    """Examination block = 2-3 chapters"""
    __tablename__ = 'block'

    id = Column(Integer, primary_key=True, autoincrement=True)
    book_id = Column(Integer, ForeignKey('book.id', ondelete='CASCADE'), nullable=False)
    block_num = Column(Integer, nullable=False)
    grammar_key = Column(String(100), nullable=False)  # 'Present_Perfect_vs_Past_Simple'
    focus_vocab = Column(String(100))  # Topic tag
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    
    # Relationships
    book = relationship("Book", back_populates="blocks")
    chapters = relationship("Chapter", secondary="block_chapter", back_populates="blocks")
    tasks = relationship("Task", back_populates="block", cascade="all, delete-orphan")
    vocabulary = relationship("BlockVocab", back_populates="block", cascade="all, delete-orphan")
    progress = relationship("UserBlockProgress", back_populates="block", cascade="all, delete-orphan")
    
    __table_args__ = (
        UniqueConstraint('book_id', 'block_num', name='uix_book_block'),
    )

    def __repr__(self):
        return f"<Block {self.block_num} of Book {self.book_id}>"


class BlockChapter(db.Model):
    """N:M relationship between blocks and chapters"""
    __tablename__ = 'block_chapter'

    block_id = Column(Integer, ForeignKey('block.id', ondelete='CASCADE'), primary_key=True)
    chapter_id = Column(Integer, ForeignKey('chapter.id', ondelete='CASCADE'), primary_key=True)

    def __repr__(self):
        return f"<BlockChapter block={self.block_id} chapter={self.chapter_id}>"


class Task(db.Model):
    """Any exercise, stored as nested JSONB"""
    __tablename__ = 'task'

    id = Column(Integer, primary_key=True, autoincrement=True)
    block_id = Column(Integer, ForeignKey('block.id', ondelete='CASCADE'), nullable=True)  # Nullable for daily lesson tasks
    task_type = Column(SQLAEnum(TaskType, name='task_enum'), nullable=False)  # TaskType enum values
    payload = Column(JSONBCompat, nullable=False)  # Structure depends on task_type
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    # Relationships
    block = relationship("Block", back_populates="tasks")
    daily_lesson = relationship("DailyLesson", back_populates="task", uselist=False)
    answers = relationship("UserTaskAnswer", back_populates="task", cascade="all, delete-orphan")

    __table_args__ = (
        # Partial unique index: (block_id, task_type) unique only when block_id is NOT NULL
        Index('uix_block_task_type_partial', 'block_id', 'task_type',
              unique=True, postgresql_where=text('block_id IS NOT NULL')),
        Index('idx_task_type', 'task_type'),
    )

    def __repr__(self):
        return f"<Task {self.id}: {self.task_type}>"


class BlockVocab(db.Model):
    """15-20 'new' words for a block"""
    __tablename__ = 'block_vocab'

    block_id = Column(Integer, ForeignKey('block.id', ondelete='CASCADE'), primary_key=True)
    word_id = Column(Integer, ForeignKey('collection_words.id', ondelete='CASCADE'), primary_key=True)
    freq = Column(Integer, nullable=False)
    
    # Relationships
    block = relationship("Block", back_populates="vocabulary")
    word = relationship("CollectionWords", backref="block_vocab_entries")

    def __repr__(self):
        return f"<BlockVocab block={self.block_id} word={self.word_id}>"


class ReaderPosition(db.Model):
    """Last actual reading position, separate from earned chapter progress."""

    __tablename__ = 'reader_positions'

    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    book_id = Column(Integer, ForeignKey('book.id', ondelete='CASCADE'), primary_key=True)
    chapter_id = Column(Integer, ForeignKey('chapter.id', ondelete='CASCADE'), nullable=False, index=True)
    revision = Column(String(64), nullable=True)
    paragraph = Column(Integer, nullable=True)
    fraction = Column(Float, nullable=True)
    offset_pct = Column(Float, nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)
    version = Column(Integer, nullable=False)
    chapter = relationship('Chapter')

    __table_args__ = (
        CheckConstraint('offset_pct BETWEEN 0 AND 1', name='ck_reader_position_offset'),
        CheckConstraint(
            '(revision IS NULL AND paragraph IS NULL AND fraction IS NULL) OR '
            '(revision IS NOT NULL AND paragraph IS NOT NULL AND paragraph >= 0 '
            'AND fraction IS NOT NULL AND fraction BETWEEN 0 AND 1)',
            name='ck_reader_position_anchor',
        ),
    )


class UserChapterProgress(db.Model):
    """Reading position within a chapter"""
    __tablename__ = 'user_chapter_progress'

    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    chapter_id = Column(Integer, ForeignKey('chapter.id', ondelete='CASCADE'), primary_key=True)
    offset_pct = Column(Float, nullable=False)  # 0.0 to 1.0
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    
    # Relationships
    user = relationship("User", backref="chapter_progress")
    chapter = relationship("Chapter", back_populates="progress")
    
    __table_args__ = (
        CheckConstraint('offset_pct >= 0 AND offset_pct <= 1', name='check_offset_pct'),
        Index('idx_progress_user', 'user_id'),
    )

    def __repr__(self):
        return f"<UserChapterProgress user={self.user_id} chapter={self.chapter_id} {self.offset_pct:.0%}>"


class UserBlockProgress(db.Model):
    """Block test results"""
    __tablename__ = 'user_block_progress'

    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    block_id = Column(Integer, ForeignKey('block.id', ondelete='CASCADE'), primary_key=True)
    score_pct = Column(Float, nullable=False)
    attempts = Column(Integer, default=1)
    passed_at = Column(DateTime)
    
    # Relationships
    user = relationship("User", backref="block_progress")
    block = relationship("Block", back_populates="progress")

    def __repr__(self):
        return f"<UserBlockProgress user={self.user_id} block={self.block_id} score={self.score_pct}>"


class UserTaskAnswer(db.Model):
    """Individual task answers"""
    __tablename__ = 'user_task_answer'

    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    task_id = Column(Integer, ForeignKey('task.id', ondelete='CASCADE'), primary_key=True)
    answer = Column(JSONBCompat)  # Arbitrary format
    score = Column(Float)  # 0-100
    answered_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    
    # Relationships
    user = relationship("User", backref="task_answers")
    task = relationship("Task", back_populates="answers")
    
    __table_args__ = (
        Index('idx_task_answer_user', 'user_id'),
    )

    def __repr__(self):
        return f"<UserTaskAnswer user={self.user_id} task={self.task_id}>"
