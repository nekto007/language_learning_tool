from app.admin.services.curriculum_audio_matching import audio_places, match_audio_places


def test_exact_matching_uses_slot_and_script_and_keeps_one_word_out_of_cards():
    places = [
        *audio_places(1, 'listening_immersion', {'audio_text': 'Leo comes on Saturday.'}),
        *audio_places(2, 'reading', {'text': {'lines': [{'text': 'Mia moved to a new town.'}]}}),
        *audio_places(3, 'card', {'cards': [{'front': 'Nice to meet you.'}, {'front': 'Hello'}]}),
    ]
    slots = {
        1: {'kind': 'text', 'text': 'Lesson 1: Leo comes on Saturday.'},
        2: {'kind': 'text', 'text': 'Recording for the reading lesson.'},
        3: {'kind': 'phrase', 'text': 'Nice to meet you.'},
        4: {'kind': 'phrase', 'text': 'Hello'},
    }
    result = match_audio_places(slots, places, {1: 'Leo comes on Sunday.', 2: 'Mia moved to a new town.'})
    assert set(result.matched) == {1, 2, 3}
    assert [place.path for place in result.matched[3]] == ['content.cards[1]']
    assert not result.fuzzy


def test_fuzzy_matching_requires_one_best_candidate_on_both_sides():
    sentence = 'They can bring the new chairs to the small hall in the morning.'
    variant = sentence.replace('small', 'big')
    places = [*audio_places(1, 'shadow_reading', {'text': sentence})]
    slot = {'kind': 'text', 'text': f'Mia | {variant}'}
    result = match_audio_places({1: slot}, places)
    assert result.fuzzy == {1}
    assert result.matched[1][0].lesson_number == 1

    extra = audio_places(2, 'shadow_reading', {'text': sentence.replace('small', 'other')})
    result = match_audio_places({1: slot}, [*places, *extra])
    assert not result.matched and result.ambiguous == {1}
    result = match_audio_places({1: slot, 2: {'kind': 'text', 'text': variant}}, places)
    assert not result.matched and result.ambiguous == {1, 2}


def test_spoken_full_dialogue_cannot_use_the_prompt_even_if_slot_mentions_a_gap():
    prompt = 'A: What time?\nB: ___\nA: Thank you.'
    full = 'What time?\nIt is one.\nThank you.'
    places = list(audio_places(1, 'dialogue_completion_quiz', {'exercises': [
        {'type': 'dialogue_completion', 'dialogue': prompt, 'correct': 'It is one.'},
    ]}))
    result = match_audio_places({1: {'kind': 'dialogue', 'text': prompt}}, places, {1: full})
    assert [place.field for place in result.matched[1]] == ['review_audio_url']
