import pytest

from anki_bot import audio
from anki_bot.audio import (
    add_batch,
    clamp,
    flag,
    more_kind,
    new_term,
    next_batch,
    no_audio,
    points,
    rank,
    tick,
    tier,
    ticked_file,
    ticked_track,
)


def rec(id_, user, country="Argentina", rate=0, votes=0):
    return {"id": id_, "username": user, "country": country, "sex": "m", "rate": rate,
            "num_votes": votes, "pathmp3": f"https://audio.test/{id_}.mp3"}


@pytest.mark.parametrize(
    ("score", "expected"),
    [(36, 2), (24, 2), (23, 1), (12, 1), (11, 0), (0, 0), (-11, 0), (-12, -1), (-23, -1), (-24, -2), (-36, -2)],
)
def test_tiers(score, expected):
    assert tier(score) == expected


def test_scores_are_capped():
    assert clamp(37) == 36 and clamp(-40) == -36 and clamp(5) == 5


def test_ranking_order_for_every_tier():
    options = [
        rec(1, "blocked_ar", rate=9),
        rec(2, "low_cl", "Chile", rate=9),
        rec(3, "low_ar", rate=1),
        rec(4, "plain_cl", "Chile", rate=9),
        rec(5, "fav_cl", "Chile", rate=0),
        rec(6, "star_cl", "Chile", rate=0),
        rec(7, "plain_ar", rate=0),
        rec(8, "fav_ar", rate=0),
        rec(9, "star_ar", rate=0),
    ]
    scores = {
        "blocked_ar": -24, "low_cl": -12, "low_ar": -15, "fav_cl": 12, "star_cl": 30,
        "fav_ar": 20, "star_ar": 24,
    }
    ranked = rank(options, scores, "Argentina")
    assert [o["username"] for o in ranked] == [
        "star_ar", "star_cl",       # tier 2, preferred country first
        "fav_ar", "plain_ar",       # preferred country: tier 1, then tier 0
        "fav_cl", "plain_cl",       # other countries: tier 1, then tier 0
        "low_ar", "low_cl",         # tier −1, preferred country first
        "blocked_ar",               # tier −2
    ]
    assert [o["tier"] for o in ranked] == [2, 2, 1, 0, 1, 0, -1, -1, -2]


def test_inside_a_group_rate_then_votes_then_forvo_order():
    options = [rec(1, "a", rate=1, votes=9), rec(2, "b", rate=2, votes=0), rec(3, "c", rate=1, votes=9), rec(4, "d", rate=1, votes=10)]
    assert [o["username"] for o in rank(options, {}, "Argentina")] == ["b", "d", "a", "c"]


def test_best_rated_without_preferred_country():
    options = [rec(1, "cl", "Chile", rate=3), rec(2, "ar", rate=1), rec(3, "es", "Spain", rate=2)]
    assert [o["username"] for o in rank(options, {}, None)] == ["cl", "es", "ar"]
    # The preferred country only wins inside the same tier group.
    assert [o["username"] for o in rank(options, {}, "Spain")] == ["es", "cl", "ar"]


def term_with(options, scores=None):
    return new_term("gato", rank(options, scores or {}, "Argentina"), "2026-12-17T10:00:00+00:00")


def show(term, **kw):
    batch = next_batch(term, **kw)
    return add_batch(term, batch, {str(o["id"]): f"f{o['id']}.mp3" for o in batch})


def test_batches_of_three_and_the_tick_moves():
    term = term_with([rec(i, f"u{i}", rate=10 - i) for i in range(1, 8)])
    term = show(term)
    assert term["batches"] == [[1, 2, 3]] and term["ticked"] == 1
    assert more_kind(term) == ("more", 0)
    term = show(term)
    assert term["batches"][-1] == [4, 5, 6] and term["ticked"] == 4
    assert ticked_track(term) == 4
    term = show(term)
    assert term["batches"][-1] == [7] and more_kind(term) == (None, 0)
    assert next_batch(term) == []


def test_hidden_speakers_wait_behind_the_eye_button():
    term = term_with([rec(1, "ok"), rec(2, "bad1"), rec(3, "bad2")], {"bad1": -30, "bad2": -24})
    term = show(term)
    assert term["batches"] == [[1]]
    assert more_kind(term) == ("hidden", 2)
    term = show(term, hidden=True)
    assert term["batches"][-1] == [2, 3]
    assert more_kind(term) == (None, 0)


def test_only_hidden_speakers_are_shown_straight_away():
    term = term_with([rec(1, "bad1"), rec(2, "bad2")], {"bad1": -30, "bad2": -30})
    term = show(term)
    assert term["batches"] == [[1, 2]] and term["ticked"] == 1


def test_tick_and_no_audio():
    term = show(term_with([rec(1, "a"), rec(2, "b")]))
    assert ticked_file(term) == "f1.mp3"
    term = tick(term, 2)
    assert term["ticked"] == 2 and ticked_file(term) == "f2.mp3"
    assert tick(term, 3) is None and tick(term, 0) is None
    term = no_audio(term)
    assert ticked_file(term) is None and ticked_track(term) is None
    term = tick(term, 1)  # ticking again undoes No audio
    assert not term["no_audio"] and ticked_file(term) == "f1.mp3"


# --- points (PLAN §14.3) ---


def six():
    return term_with([rec(i, f"u{i}", rate=10 - i) for i in range(1, 8)])


def test_picked_from_the_only_batch():
    term = tick(show(six()), 2)
    assert points(term) == {"u2": +1}  # u1 and u3: last batch, 0


def test_passed_once_and_twice_is_still_minus_one():
    term = show(show(six()))  # More once: u1–u3 passed, u4 ticked
    assert points(term) == {"u1": -1, "u2": -1, "u3": -1, "u4": +1}
    term = show(term)  # More again: u4–u6 passed too, u7 ticked
    assert points(term) == {"u1": -1, "u2": -1, "u3": -1, "u4": -1, "u5": -1, "u6": -1, "u7": +1}


def test_pick_from_an_earlier_batch_wins_over_the_pass():
    term = tick(show(show(six())), 2)
    assert points(term) == {"u1": -1, "u2": +1, "u3": -1}


def test_same_speaker_in_two_batches_gets_one_change():
    options = [rec(1, "a", rate=5), rec(2, "b", rate=4), rec(3, "c", rate=3), rec(4, "a", rate=2), rec(5, "d", rate=1)]
    term = show(show(term_with(options)))  # batch 1: a b c; batch 2: a d
    assert points(term) == {"a": +1, "b": -1, "c": -1}
    term = tick(term, 5)  # d ticked; a was passed in batch 1 → −1 once
    assert points(term) == {"a": -1, "b": -1, "c": -1, "d": +1}


def test_no_audio_scores_only_the_skipped_batches():
    assert points(no_audio(show(six()))) == {}
    assert points(no_audio(show(show(six())))) == {"u1": -1, "u2": -1, "u3": -1}


def test_nothing_shown_means_no_points():
    assert points(term_with([])) == {}


def test_flags():
    assert flag("Argentina") == "🇦🇷" and flag("United Kingdom") == "🇬🇧"
    assert flag("Atlantis") == "" and flag(None) == ""
    assert audio.sex_sign("f") == "♀" and audio.sex_sign("") == ""
