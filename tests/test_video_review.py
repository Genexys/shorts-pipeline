import json
import shutil
import subprocess

import pytest

import video_review
from video_review import MAJOR, MINOR, Problem


def test_frame_times_avoid_the_first_and_last_instant():
    times = video_review.frame_times(39.0, 12)
    assert len(times) == 12
    assert times[0] == 3.0 and times[-1] == 36.0


def test_frame_times_for_nothing_is_empty():
    assert video_review.frame_times(0, 12) == []


def test_parse_problems_keeps_valid_items_and_maps_times():
    text = json.dumps({"problems": [
        {"frame": 2, "kind": "black", "severity": "major", "note": "black screen"},
        {"frame": 9, "kind": "black", "severity": "major", "note": "out of range"},
        {"frame": 1, "kind": "nonsense", "severity": "major", "note": "bad kind"},
        {"frame": 1, "kind": "caption", "severity": "minor", "note": "typo"},
    ]})
    problems = video_review.parse_problems(text, [3.0, 6.0])
    assert [(p.frame, p.kind, p.severity, p.seconds) for p in problems] == [
        (2, "black", MAJOR, 6.0), (1, "caption", MINOR, 3.0),
    ]


def _enable(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    monkeypatch.delenv("VIDEO_REVIEW_MODEL", raising=False)


def test_disabled_without_a_key(monkeypatch, tmp_path):
    result = video_review.review("x.mp4", "n", 10, tmp_path, ask=lambda f, n: pytest.fail("asked"))
    assert not result.checked


def test_off_switch(monkeypatch, tmp_path):
    _enable(monkeypatch)
    monkeypatch.setenv("VIDEO_REVIEW_MODEL", "off")
    assert not video_review.is_enabled()


@pytest.fixture
def clip(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    path = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10",
         "-t", "4", "-pix_fmt", "yuv420p", str(path)],
        check=True, timeout=60,
    )
    return path


def test_review_reads_real_frames_and_reports_majors(monkeypatch, tmp_path, clip):
    _enable(monkeypatch)
    seen = {}

    def ask(frames, narration):
        seen["count"] = len(frames)
        seen["jpeg"] = frames[0][1][:2]
        return [Problem(3, "black", MAJOR, "black", frames[2][0]),
                Problem(5, "caption", MINOR, "typo", frames[4][0])]

    result = video_review.review(str(clip), "narration", 4.0, tmp_path / "work", ask=ask)

    assert seen["count"] == video_review.FRAME_COUNT
    assert seen["jpeg"] == b"\xff\xd8"  # JPEG
    assert result.checked
    assert [p.kind for p in result.major] == ["black"]
    assert result.summary()["problems"][0].startswith("black at ")


def test_a_failing_model_publishes_as_before(monkeypatch, tmp_path, clip):
    _enable(monkeypatch)

    def boom(frames, narration):
        raise RuntimeError("overloaded")

    result = video_review.review(str(clip), "n", 4.0, tmp_path / "work", ask=boom)
    assert not result.checked and result.problems == []


# -- severity settled against what can be checked -------------------------------------


NARRATION_XRAY = "By January 1896, physicians were already using it to see the skeletons of living patients."


def test_unrelated_footage_never_holds_the_video():
    # 2026-11-16..21: four Shorts held on openings the review itself called
    # "only a minor mismatch" or "acceptable but weak".
    settled = video_review.settle(
        [Problem(1, "unrelated", MAJOR, "back of a head in a cinema; acceptable but weak", 2.0),
         Problem(5, "unrelated", MAJOR, "a rat while the narration says 'steel bar'", 10.0)],
        "In the 1920s, two psychologists struck a steel bar.",
        shots=[(0.0, 4.8), (4.8, 4.4), (9.2, 4.4)],
    )
    assert [p.severity for p in settled] == [MINOR, MINOR]


def test_a_stand_in_in_the_opening_holds_however_brief():
    # 2026-11-03: a sloth under "An opossum playing dead", rated minor.
    settled = video_review.settle(
        [Problem(1, "stand_in", MINOR, "a sloth, not an opossum", 2.0)],
        "An opossum playing dead is not pretending.",
        shots=[(0.0, 2.5), (2.5, 4.0)],
    )
    assert settled[0].severity == MAJOR


def test_a_stand_in_holds_once_its_shot_plays_long_enough():
    # 2026-11-24: a modern lab-coat chemist for Constantin Fahlberg, 7.8 s.
    settled = video_review.settle(
        [Problem(4, "stand_in", MINOR, "a stock scientist for Fahlberg", 14.0)],
        "Its discoverer, Constantin Fahlberg, was working at Johns Hopkins.",
        shots=[(0.0, 5.0), (5.0, 4.0), (9.0, 4.2), (13.2, 7.8)],
    )
    assert settled[0].severity == MAJOR


def test_a_stand_in_that_flashes_by_is_noted_not_held():
    # 2026-11-22: one 2.4 s shot of a woman drinking tea near a named physician,
    # reported on two frames of the same shot.
    settled = video_review.settle(
        [Problem(8, "stand_in", MAJOR, "a woman for Melissa Schumacher", 25.5),
         Problem(9, "stand_in", MAJOR, "the same woman", 27.0)],
        "Physician Melissa Schumacher says it clears up as you warm up.",
        shots=[(0.0, 10.0), (10.0, 15.1), (25.1, 2.4), (27.5, 5.0)],
    )
    assert [p.severity for p in settled] == [MINOR, MINOR]


def test_brief_stand_ins_add_up_across_shots():
    settled = video_review.settle(
        [Problem(6, "stand_in", MINOR, "a woman for Ffirth", 23.0),
         Problem(7, "stand_in", MINOR, "the same woman", 26.0)],
        "Stubbins Ffirth drank it. He never got sick.",
        shots=[(0.0, 21.9), (21.9, 1.6), (23.5, 2.0), (25.5, 1.6), (27.1, 6.0)],
    )
    # Two shots of 1.6 s, each too brief alone, 3.2 s on screen together.
    assert [p.severity for p in settled] == [MAJOR, MAJOR]


def test_a_stand_in_holds_when_its_screen_time_is_unknown():
    problem = Problem(6, "stand_in", MINOR, "a stock actor for a named doctor", 20.0)
    assert video_review.settle([problem], "n")[0].severity == MAJOR
    # A frame past the end of the timeline cannot be placed either.
    beyond = video_review.settle([problem], "n", shots=[(0.0, 10.0)])
    assert beyond[0].severity == MAJOR


def test_other_kinds_keep_the_models_severity():
    settled = video_review.settle(
        [Problem(2, "black", MAJOR, "black frame", 7.0),
         Problem(3, "watermark", MINOR, "a faint logo", 10.0)],
        "n",
        shots=[(0.0, 30.0)],
    )
    assert [p.severity for p in settled] == [MAJOR, MINOR]


def test_the_summary_lists_the_minor_problems():
    review = video_review.Review(checked=True, problems=[
        Problem(2, "black", MAJOR, "black", 7.0),
        Problem(4, "unrelated", MINOR, "a rat", 10.0),
    ])
    summary = review.summary()
    assert len(summary["problems"]) == 2
    assert summary["minor"] == ["unrelated at 10s: a rat"]


def test_review_decides_stand_ins_with_the_timeline(monkeypatch, tmp_path, clip):
    _enable(monkeypatch)
    monkeypatch.setattr(video_review, "OPENING_SECONDS", 0.0)

    def ask(frames, narration):
        return [Problem(6, "stand_in", MAJOR, "a stock actor", frames[5][0])]

    brief = video_review.review(str(clip), "n", 4.0, tmp_path / "a", ask=ask,
                                shots=[(0.0, 1.0), (1.0, 1.0), (2.0, 2.0)])
    assert brief.major == [] and len(brief.minor) == 1
    unknown = video_review.review(str(clip), "n", 4.0, tmp_path / "b", ask=ask)
    assert len(unknown.major) == 1


def test_a_misspelling_the_script_does_not_have_is_not_held():
    # 2026-11-08: held for "SKELETONS", spelt as the script spells it.
    note = 'Caption reads "SKELETONS" but is misspelt as "SKELETONS" with an extra letter'
    settled = video_review.settle([Problem(11, "caption", MAJOR, note, 33.0)], NARRATION_XRAY)
    assert settled[0].severity == MINOR
    real = video_review.settle([Problem(11, "caption", MAJOR, 'reads "SKELTONS"', 33.0)], NARRATION_XRAY)
    assert real[0].severity == MAJOR


def test_the_prompt_separates_stand_ins_from_unrelated_footage():
    prompt = " ".join(video_review.PROMPT.split())
    assert '"stand_in"' in prompt and '"unrelated"' in prompt
    assert "a related species" in prompt
    assert "a stock actor while the narration names a real person" in prompt
    assert "A stand-in is major" in prompt


def test_a_stand_in_the_review_calls_close_enough_is_not_held():
    # 2026-12-05: toilet paper under paper towels, "close enough to be publishable".
    problems = [Problem(9, "stand_in", MAJOR, "toilet paper", 2.0, misleads=False)]
    settled = video_review.settle(problems, "n", shots=[(0.0, 10.0)])
    assert settled[0].severity == MINOR


def test_a_harmless_stand_in_does_not_add_to_the_time_of_a_misleading_one():
    problems = [Problem(6, "stand_in", MAJOR, "a museum", 12.0, misleads=False),
                Problem(8, "stand_in", MAJOR, "an actor for a named man", 22.0)]
    settled = video_review.settle(problems, "n", shots=[(10.0, 8.0), (21.0, 2.0)])
    assert [p.severity for p in settled] == [MINOR, MINOR]


def test_a_clips_own_lettering_holds_only_if_it_misleads():
    sign = Problem(9, "text_overlay", MAJOR, "'COFFEE DRYER' on a dryer", 27.0, misleads=False)
    title = Problem(9, "text_overlay", MAJOR, "another video's title", 27.0)
    assert [p.severity for p in video_review.settle([sign, title], "n")] == [MINOR, MAJOR]


def test_a_quoted_phrase_from_the_script_is_not_a_misspelling():
    # 2026-12-19: held for "FOR A NEW", out of "Center for a New American Security".
    note = 'Caption reads "FOR A NEW", but the narration has no such words'
    narration = "A senior fellow at the Center for a New American Security"
    settled = video_review.settle([Problem(9, "caption", MAJOR, note, 26.0)], narration)
    assert settled[0].severity == MINOR


def test_parse_problems_reads_misleads_and_holds_without_it():
    item = {"frame": 1, "kind": "stand_in", "severity": "major", "note": "x"}
    text = json.dumps({"problems": [{**item, "misleads": False}, item]})
    assert [p.misleads for p in video_review.parse_problems(text, [3.0])] == [False, True]


def test_the_review_calls_a_look_alike_with_another_use_misleading():
    # 2026-12-30: it saw the TV remote under "car key fob" and called it minor.
    prompt = " ".join(video_review.PROMPT.split())
    assert "a TV remote for a car key fob" in prompt
    assert "a look-alike with another use. It is false for" in prompt


def test_a_private_persons_details_hold_however_briefly_they_show():
    # 2027-01-01: seen, called a minor text_overlay, and published.
    name = Problem(9, video_review.PERSONAL, MINOR, "a patient's name", 23.0, misleads=False)
    shots = [(0.0, 22.0), (22.0, 0.5), (22.5, 10.0)]
    assert video_review.settle([name], "", shots)[0].severity == MAJOR


def test_writing_nobody_can_read_is_a_note():
    # A blurred form on a clipboard held a good Short on a trial run.
    item = {"frame": 1, "kind": "personal_data", "severity": "major", "note": "x", "misleads": False}
    replies = [{**item, "reads": " "}, {**item, "reads": "A. PATIENT"}, item]
    problems = video_review.parse_problems(json.dumps({"problems": replies}), [3.0])
    assert [p.severity for p in video_review.settle(problems, "")] == [MINOR, MAJOR, MAJOR]


def test_parse_problems_keeps_personal_data():
    item = {"frame": 1, "kind": "personal_data", "severity": "minor", "note": "x", "misleads": False}
    assert video_review.parse_problems(json.dumps({"problems": [item]}), [3.0])[0].kind == "personal_data"
    assert "personal_data" in video_review.SCHEMA["properties"]["problems"]["items"]["properties"]["kind"]["enum"]
