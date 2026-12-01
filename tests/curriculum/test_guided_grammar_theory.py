"""The ordinary course page restores the authored reference before practice."""

from pathlib import Path

from bs4 import BeautifulSoup
from flask import Flask
from flask.testing import FlaskClient
from pytest import MonkeyPatch
from sqlalchemy.orm import Session

from app.auth.models import User
from app.curriculum.models import CEFRLevel, LessonAttempt, LessonProgress, Lessons, Module
from tests.conftest import unique_level_code


def test_guided_grammar_renders_full_reference(
    app: Flask, db_session: Session, client: FlaskClient, test_user: User,
    tmp_path: Path, monkeypatch: MonkeyPatch,
) -> None:
    audio_folder = tmp_path / 'audio'
    audio_folder.mkdir()
    (audio_folder / 'reference.mp3').touch()
    monkeypatch.setattr(app, 'static_folder', str(tmp_path))

    module = Module(level=CEFRLevel(code=unique_level_code(), name='Local', order=1),
                    number=1, title='Grammar')
    lesson = Lessons(module=module, number=1, order=1, title='Grammar reference', type='grammar', content={
        'title': 'Guided title',
        'learning_steps': [{'title': 'Guided step', 'question_ids': ['0']}],
        'exercises': [{'type': 'fill_blank', 'question': 'She ___ ready.', 'answer': 'is'}],
        'sections': [
            {'subtitle': 'Guided step', 'description': 'Short in-practice reminder'},
            {'subtitle': 'Supplemental rule', 'description': 'Standalone reading'},
        ],
        'legacy_content': {
            'title': 'Authored reference',
            'description': 'Full explanation',
            'sections': [{
                'subtitle': 'Forms and usage',
                'table': [{'form': 'is', 'audio': '[sound:reference.mp3]'}, {'example': 'I am ready.', 'form': 'am'}],
                'usage': [{'case': 'Example use', 'examples': ['First form', 'Second form'],
                           'audio': ['[sound:missing.mp3]', '[sound:reference.mp3]']}],
                'examples': [{'english': 'She is ready.', 'russian': 'Synthetic translation.'}],
                'notes': ['&lt;strong title="removed"&gt;Remember&lt;/strong&gt; &lt;iframe&gt;&lt;/iframe&gt;'],
            }],
            'important_notes': ['Practice speaking'],
            'summary': {'title': 'Reference table', 'table': [
                {'subject': 'She', 'form': 'is'}, {'form': 'am', 'extra': 'First Conditional = as shown'},
            ]},
        },
    })
    db_session.add(lesson)
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = test_user.get_id()
        session['_fresh'] = True
    url = f'/learn/{lesson.id}/'
    response = client.get(url)
    assert response.status_code == 200
    soup = BeautifulSoup(response.data, 'html.parser')
    reference = soup.select_one('[data-grammar-reference][open]')
    assert reference and reference.find_next_sibling(id='practice-screen')
    assert [heading.get_text(strip=True) for heading in reference.select('.grammar-section h4')] == [
        'Forms and usage', 'Supplemental rule',
    ]
    assert [example.get_text(strip=True) for example in reference.select('.usage-chip li')] == [
        'First form', 'Second form',
    ]
    assert 'Synthetic translation.' in reference.get_text()
    assert reference.select_one('.note strong').get_text() == 'Remember'
    assert not reference.select_one('.note strong').attrs
    assert not reference.select('iframe')
    assert reference.select_one('.important-notes li').get_text() == 'Practice speaking'
    assert reference.select_one('.grammar-full-table[open] table td').get_text(strip=True) == 'She'
    assert [th.get_text(strip=True) for th in reference.select('.grammar-full-table th')] == ['Subject', 'Form', 'Extra']
    assert [td.get_text(strip=True) for td in reference.select('.grammar-full-table tbody tr:nth-child(2) td')] == [
        '', 'am', 'First Conditional = as shown',
    ]
    assert [td.get_text(strip=True) for td in reference.select('.grammar-section table tr:nth-child(2) td')] == [
        'am', 'I am ready.',
    ]
    assert [player['src'] for player in reference.select('audio[preload="none"]')] == [
        '/static/audio/reference.mp3', '/static/audio/reference.mp3',
    ]
    assert not db_session.query(LessonAttempt).filter_by(user_id=test_user.id, lesson_id=lesson.id).count()
    assert not db_session.query(LessonProgress).filter_by(user_id=test_user.id, lesson_id=lesson.id).count()

    progress = LessonProgress(user_id=test_user.id, lesson_id=lesson.id, status='in_progress',
                              data={'answers': {'0': 'is'}})
    db_session.add(progress)
    db_session.commit()
    for legacy_url in (url, f'/curriculum/lesson/{lesson.id}/grammar'):
        legacy_response = client.get(legacy_url, follow_redirects=True)
        assert legacy_response.status_code == 200
        legacy = BeautifulSoup(legacy_response.data, 'html.parser')
        assert legacy.select_one('#grammarForm input[name="answer_0"]')
        assert [heading.get_text(strip=True) for heading in legacy.select('.grammar-section h4')] == [
            'Forms and usage', 'Supplemental rule',
        ]
        assert len(legacy.select('.theory-section audio[src]')) == 2
        assert not legacy.select('[data-grammar-reference]')
    assert progress.data['answers'] == {'0': 'is'}

    lesson.content = {
        'title': 'Unguided rule', 'description': 'Original explanation',
        'sections': [{'subtitle': 'Original heading', 'description': 'Original section'}],
    }
    db_session.commit()
    unguided = BeautifulSoup(client.get(url).data, 'html.parser')
    assert unguided.select_one('.grammar-section h4').get_text(strip=True) == 'Original heading'
    assert 'Original section' in unguided.select_one('.theory-section').get_text()
    assert not unguided.select('.theory-section audio')
