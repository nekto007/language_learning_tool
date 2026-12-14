# app/words/models.py

from datetime import datetime, timezone

from sqlalchemy import JSON, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, SmallInteger, String, Text, func, select
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import relationship

from app.utils.db import db


class CollectionWords(db.Model):
    __tablename__ = 'collection_words'

    id = Column(Integer, primary_key=True, autoincrement=True)
    english_word = Column(String(255), unique=True, nullable=False)
    russian_word = Column(String(255))
    listening = Column(Text)
    sentences = Column(Text)
    level = Column(String(10))  # A1, A2, B1, B2, C1
    brown = Column(Integer, default=0)
    get_download = Column(Integer, default=0)
    frequency_rank = Column(Integer, default=0)

    # New fields for phrasal verbs integration
    item_type = Column(String(20), default='word')  # 'word' | 'phrasal_verb' | 'idiom'
    base_word_id = Column(Integer, ForeignKey('collection_words.id', ondelete='SET NULL'), nullable=True)
    usage_context = Column(Text, nullable=True)  # "using" field from PhrasalVerb

    ipa_transcription = Column(Text, nullable=True)  # IPA phonetic transcription, e.g. /wɜːrd/
    synonyms = Column(JSON, nullable=True)   # list of synonym strings
    antonyms = Column(JSON, nullable=True)   # list of antonym strings
    frequency_band = Column(SmallInteger, nullable=True)  # 1=top 1000, 2=top 3000, 3=top 10000, NULL=unknown
    etymology = Column(Text, nullable=True)  # word origin note, e.g. "From Latin 'verbum'"

    books = relationship("Book", secondary="word_book_link", back_populates="words")
    # Self-referential relationship for phrasal verbs -> base word
    base_word = relationship(
        "CollectionWords",
        remote_side=[id],
        foreign_keys=[base_word_id],
        backref="phrasal_verbs"  # base_word.phrasal_verbs returns derived phrasal verbs
    )

    topics = relationship("Topic", secondary="topic_words", back_populates="words")
    collections = relationship("Collection", secondary="collection_words_link", back_populates="words")

    __table_args__ = (
        Index('idx_collection_words_english_word', 'english_word'),
        Index('idx_collection_words_frequency_rank', 'frequency_rank'),
        Index('idx_collection_words_item_type', 'item_type'),
    )

    def __repr__(self):
        return f"<CollectionWords {self.id}: {self.english_word}>"


class WordTranslation(db.Model):
    __tablename__ = 'word_translations'

    word_id = Column(Integer, ForeignKey('collection_words.id', ondelete='CASCADE'), primary_key=True)
    locale = Column(String(24), ForeignKey('explanation_locales.code'), primary_key=True)
    translation = Column(Text, nullable=False)
    example_translation = Column(Text)
    note = Column(Text)
    status = Column(String(16), nullable=False, server_default='draft')
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    updated_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))

    __table_args__ = (
        CheckConstraint("locale <> 'ru'", name='ck_word_translations_non_russian'),
        CheckConstraint("status IN ('draft', 'published')", name='ck_word_translations_status'),
    )


class Topic(db.Model):
    __tablename__ = 'topics'

    id = Column(Integer, primary_key=True)
    name = Column(String(100), unique=True, nullable=False)
    description = Column(Text)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    words = relationship('CollectionWords', secondary='topic_words', back_populates='topics')
    creator = relationship('User', backref='created_topics')

    def __repr__(self):
        return f"<Topic {self.name}>"


class TopicWord(db.Model):
    __tablename__ = 'topic_words'

    id = Column(Integer, primary_key=True)
    topic_id = Column(Integer, ForeignKey('topics.id', ondelete='CASCADE'))
    word_id = Column(Integer, ForeignKey('collection_words.id', ondelete='CASCADE'))

    __table_args__ = (
        Index('idx_topic_words_topic_id', 'topic_id'),
        Index('idx_topic_words_word_id', 'word_id'),
    )

    def __repr__(self):
        return f"<TopicWord topic={self.topic_id} word={self.word_id}>"


class Collection(db.Model):
    __tablename__ = 'collections'

    id = Column(Integer, primary_key=True)
    name = Column(String(150), nullable=False)
    description = Column(Text)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    words = relationship('CollectionWords', secondary='collection_words_link', back_populates='collections')
    creator = relationship('User', backref='created_collections')

    def __repr__(self):
        return f"<Collection {self.name}>"

    @hybrid_property
    def word_count(self) -> int:
        """Возвращает количество слов в коллекции"""
        return len(self.words)

    @word_count.expression
    def word_count(cls):
        """Позволяет сортировать/фильтровать напрямую в SQL.

        Считает по таблице связи `collection_words_link`, а не по
        `collection_words` (это сами слова, у неё нет `collection_id`) —
        имени `collection_words` в модуле вообще нет, так что любое
        использование выражения в запросе падало с NameError.
        """
        return (
            select(func.count(CollectionWordLink.word_id))
            .where(CollectionWordLink.collection_id == cls.id)
            .correlate(cls)
            .scalar_subquery()
            .label("word_count")
        )

    @property
    def topics(self):
        """Возвращает список уникальных тем из слов коллекции (single query)"""
        return Topic.query.join(
            TopicWord, Topic.id == TopicWord.topic_id
        ).join(
            CollectionWordLink, TopicWord.word_id == CollectionWordLink.word_id
        ).filter(
            CollectionWordLink.collection_id == self.id
        ).distinct().all()


class CollectionWordLink(db.Model):
    __tablename__ = 'collection_words_link'

    id = Column(Integer, primary_key=True)
    collection_id = Column(Integer, ForeignKey('collections.id', ondelete='CASCADE'))
    word_id = Column(Integer, ForeignKey('collection_words.id', ondelete='CASCADE'))

    __table_args__ = (
        Index('idx_collection_words_link_collection_id', 'collection_id'),
        Index('idx_collection_words_link_word_id', 'word_id'),
    )

    def __repr__(self):
        return f"<CollectionWordLink collection={self.collection_id} word={self.word_id}>"


# PhrasalVerb model has been deprecated.
# Phrasal verbs are now stored in CollectionWords with item_type='phrasal_verb'
# The old phrasal_verb table is kept for backwards compatibility but not used.


# Word-Book relationship table (defined here after both Book and CollectionWords models)
from sqlalchemy import UniqueConstraint

word_book_link = db.Table(
    'word_book_link',
    Column('id', Integer, primary_key=True, autoincrement=True),
    Column('word_id', Integer, ForeignKey('collection_words.id', ondelete='CASCADE'), nullable=False),
    Column('book_id', Integer, ForeignKey('book.id', ondelete='CASCADE'), nullable=False),
    Column('frequency', Integer, default=1),
    UniqueConstraint('word_id', 'book_id', name='uq_word_book'),
    extend_existing=True
)


class WordContrast(db.Model):
    """Pair of commonly-confused words with a short Russian-language note
    explaining the difference (e.g. ``bus stop`` vs ``bus station``).

    Rows are stored with ``word_a_id < word_b_id`` so the pair is unique
    regardless of which direction the seed entry originally specified.
    """

    __tablename__ = 'word_contrasts'

    id = Column(Integer, primary_key=True, autoincrement=True)
    word_a_id = Column(Integer, ForeignKey('collection_words.id', ondelete='CASCADE'), nullable=False)
    word_b_id = Column(Integer, ForeignKey('collection_words.id', ondelete='CASCADE'), nullable=False)
    note_ru = Column(Text, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    word_a = relationship('CollectionWords', foreign_keys=[word_a_id])
    word_b = relationship('CollectionWords', foreign_keys=[word_b_id])

    __table_args__ = (
        UniqueConstraint('word_a_id', 'word_b_id', name='uq_word_contrast_pair'),
        Index('idx_word_contrasts_word_a', 'word_a_id'),
        Index('idx_word_contrasts_word_b', 'word_b_id'),
    )

    def __repr__(self) -> str:
        return f'<WordContrast {self.word_a_id}↔{self.word_b_id}>'

    def other_word(self, word_id: int) -> 'CollectionWords | None':
        """Return the word in this pair that *isn't* ``word_id``."""
        if word_id == self.word_a_id:
            return self.word_b
        if word_id == self.word_b_id:
            return self.word_a
        return None


def get_contrasts_for_word(word_id: int, db_session) -> list[WordContrast]:
    """All contrast pairs that reference ``word_id`` (either side).

    ``db_session`` is the scoped session (e.g. ``db.session``) — same shape as
    the existing ``get_collocations_for_word`` helper uses.
    """
    return (
        db_session.query(WordContrast)
        .filter(
            (WordContrast.word_a_id == word_id) | (WordContrast.word_b_id == word_id)
        )
        .order_by(WordContrast.id)
        .all()
    )
