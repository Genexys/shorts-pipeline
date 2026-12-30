from pipeline import PipelineResult
from repository import create_job, get_job, list_artifacts, list_job_events
import research
import worker


def _disable_cleanup(monkeypatch):
    monkeypatch.setattr(worker, "clean_dir", lambda _: None)


def _no_sleep(monkeypatch) -> list[int]:
    """Patch worker._sleep so retry-branch tests never actually sleep."""
    sleeps: list[int] = []
    monkeypatch.setattr(worker, "_sleep", lambda seconds: sleeps.append(seconds))
    return sleeps


def test_process_next_job_returns_false_when_queue_is_empty(
    monkeypatch, session_factory
):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    _disable_cleanup(monkeypatch)

    assert worker.process_next_job() is False


def test_process_next_job_marks_completed_and_records_artifacts(
    monkeypatch, session_factory
):
    with session_factory() as session:
        job = create_job(session, payload={"videoSubject": "worker success"})

    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    _disable_cleanup(monkeypatch)

    def fake_pipeline(data, is_cancelled, on_log):
        assert data["videoSubject"] == "worker success"
        assert data["jobId"] == job.id
        assert is_cancelled() is False
        on_log("pipeline started", "info")
        return PipelineResult(
            video_path="output.mp4",
            archived_path=f"output/{data['jobId']}.mp4",
            title="Great title",
            youtube_video_id="vid123",
            upload_error=None,
            privacy_status="private",
            format_name="short",
            subtitles_path="subtitles/x.srt",
            thumbnail_path=None,
            narration_provider="elevenlabs",
            narration_fell_back=False,
            script="A narration script.",
            ai_model="llama3.1:8b",
            script_model="claude-opus-5",
            script_fell_back=False,
            sources=[],
            search_terms=[
                {"search_pass": "script", "term": "rain on soil", "results": 9, "used": 1},
            ],
            stock_clips=[
                {"position": 0, "start_seconds": 0.0, "duration_seconds": 3.2,
                 "search_pass": "script", "search_term": "rain on soil", "url": "u1"},
            ],
        )

    monkeypatch.setattr(worker, "run_generation_pipeline", fake_pipeline)

    assert worker.process_next_job() is True

    from repository import get_stock_clips
    with session_factory() as session:
        clips = get_stock_clips(session, job.id)
        assert [(c.search_term, c.url) for c in clips] == [("rain on soil", "u1")]

    with session_factory() as session:
        updated_job = get_job(session, job.id)
        assert updated_job is not None
        assert updated_job.status == "completed"
        assert updated_job.result_path == "output.mp4"
        assert updated_job.payload == {"videoSubject": "worker success"}

        event_types = [event.event_type for event in list_job_events(session, job.id)]
        assert "running" in event_types
        assert "log" in event_types
        assert "complete" in event_types

        artifacts = {a.artifact_type: a for a in list_artifacts(session, job.id)}
        assert artifacts["video"].path == f"output/{job.id}.mp4"
        assert artifacts["video"].metadata_json == {
            "title": "Great title",
            "uploadError": None,
            "format": "short",
            "narration": "elevenlabs",
            "narrationFellBack": False,
            "narrationError": None,
            "scriptModel": "claude-opus-5",
            "scriptFellBack": False,
            "scriptLocal": False,
            "music": None,
            "musicTheme": None,
            "claudeUsd": None,
            "factCheck": None,
            "videoReview": None,
            "persona": None,
            "reviewReasons": [],
        }
        assert artifacts["youtube_video"].path == "https://youtu.be/vid123"
        assert artifacts["youtube_video"].metadata_json == {
            "videoId": "vid123",
            "privacyStatus": "private",
        }


def test_process_next_job_marks_failed_when_bookkeeping_raises(
    monkeypatch, session_factory
):
    with session_factory() as session:
        job = create_job(session, payload={"videoSubject": "bookkeeping down"})

    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    _disable_cleanup(monkeypatch)
    _no_sleep(monkeypatch)

    def fake_pipeline(data, is_cancelled, on_log):
        return PipelineResult(
            video_path="output.mp4",
            archived_path=f"output/{data['jobId']}.mp4",
            title="Great title",
            youtube_video_id=None,
            upload_error=None,
            privacy_status="private",
            format_name="short",
            subtitles_path="subtitles/x.srt",
            thumbnail_path=None,
            narration_provider="elevenlabs",
            narration_fell_back=False,
            script="A narration script.",
            ai_model="llama3.1:8b",
            script_model="claude-opus-5",
            script_fell_back=False,
            sources=[],
        )

    monkeypatch.setattr(worker, "run_generation_pipeline", fake_pipeline)

    def failing_add_artifact(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(worker, "add_artifact", failing_add_artifact)

    assert worker.process_next_job() is True

    with session_factory() as session:
        updated_job = get_job(session, job.id)
        assert updated_job is not None
        assert updated_job.status == "failed"
        assert updated_job.attempt_count == 1
        assert updated_job.error_message is not None
        assert updated_job.error_message.startswith("bookkeeping failed:")
        assert list_artifacts(session, job.id) == []


def test_process_next_job_records_upload_error_without_youtube_artifact(
    monkeypatch, session_factory
):
    with session_factory() as session:
        job = create_job(session, payload={"videoSubject": "no upload"})

    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    _disable_cleanup(monkeypatch)

    def fake_pipeline(data, is_cancelled, on_log):
        return PipelineResult(
            video_path="output.mp4",
            archived_path=f"output/{data['jobId']}.mp4",
            title="T",
            youtube_video_id=None,
            upload_error="No valid YouTube credentials",
            privacy_status="private",
            format_name="short",
            subtitles_path="subtitles/x.srt",
            thumbnail_path=None,
            narration_provider="elevenlabs",
            narration_fell_back=False,
            script="A narration script.",
            ai_model="llama3.1:8b",
            script_model="claude-opus-5",
            script_fell_back=False,
            sources=[],
        )

    monkeypatch.setattr(worker, "run_generation_pipeline", fake_pipeline)

    assert worker.process_next_job() is True

    with session_factory() as session:
        assert get_job(session, job.id).status == "completed"
        artifacts = list_artifacts(session, job.id)
        assert [a.artifact_type for a in artifacts] == ["video"]
        assert artifacts[0].metadata_json["uploadError"] == "No valid YouTube credentials"
        # The weekly long-form budget will count these, so the format must be
        # recorded whether the upload succeeded or not.
        assert artifacts[0].metadata_json["format"] == "short"


def test_process_next_job_marks_cancelled_on_pipeline_cancelled(
    monkeypatch, session_factory
):
    with session_factory() as session:
        job = create_job(session, payload={"videoSubject": "worker cancelled"})

    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    _disable_cleanup(monkeypatch)

    def fake_pipeline(*_args, **_kwargs):
        raise worker.PipelineCancelled("cancelled by user")

    monkeypatch.setattr(worker, "run_generation_pipeline", fake_pipeline)

    assert worker.process_next_job() is True

    with session_factory() as session:
        updated_job = get_job(session, job.id)
        assert updated_job is not None
        assert updated_job.status == "cancelled"

        events = list_job_events(session, job.id)
        assert events[-1].event_type == "cancelled"
        assert events[-1].message == "cancelled by user"


def test_process_next_job_marks_failed_on_pipeline_error(monkeypatch, session_factory):
    with session_factory() as session:
        job = create_job(session, payload={"videoSubject": "worker failure"})

    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    _disable_cleanup(monkeypatch)
    _no_sleep(monkeypatch)

    def fake_pipeline(*_args, **_kwargs):
        raise RuntimeError("pipeline exploded")

    monkeypatch.setattr(worker, "run_generation_pipeline", fake_pipeline)

    assert worker.process_next_job() is True

    with session_factory() as session:
        updated_job = get_job(session, job.id)
        assert updated_job is not None
        assert updated_job.status == "failed"
        assert updated_job.error_message == "pipeline exploded"

        events = list_job_events(session, job.id)
        assert events[-1].event_type == "error"
        assert events[-1].message == "pipeline exploded"


def test_job_cancelled_helper_returns_true_for_missing_job(
    monkeypatch, session_factory
):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)

    assert worker._job_cancelled("missing-job-id") is True


def test_job_cancelled_helper_reflects_cancel_flag(monkeypatch, session_factory):
    with session_factory() as session:
        job = create_job(session, payload={"videoSubject": "cancel-check"})

    monkeypatch.setattr(worker, "SessionLocal", session_factory)

    assert worker._job_cancelled(job.id) is False

    with session_factory() as session:
        job_to_update = get_job(session, job.id)
        assert job_to_update is not None
        job_to_update.cancel_requested = True
        session.commit()

    assert worker._job_cancelled(job.id) is True


def test_log_event_helper_persists_log_event(monkeypatch, session_factory):
    with session_factory() as session:
        job = create_job(session, payload={"videoSubject": "log-check"})

    monkeypatch.setattr(worker, "SessionLocal", session_factory)

    worker._log_event(job.id, "hello event", "warning")

    with session_factory() as session:
        events = list_job_events(session, job.id)
        assert events[-1].event_type == "log"
        assert events[-1].level == "warning"
        assert events[-1].message == "hello event"


def test_process_next_job_requeues_when_attempts_remain(monkeypatch, session_factory):
    with session_factory() as session:
        job = create_job(session, payload={"videoSubject": "retry me"}, max_attempts=2)

    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    _disable_cleanup(monkeypatch)
    sleeps = _no_sleep(monkeypatch)

    def fake_pipeline(*_args, **_kwargs):
        raise RuntimeError("tts unavailable")

    monkeypatch.setattr(worker, "run_generation_pipeline", fake_pipeline)

    assert worker.process_next_job() is True
    with session_factory() as session:
        first = get_job(session, job.id)
        assert first.status == "queued"
        assert first.attempt_count == 1
        assert list_job_events(session, job.id)[-1].event_type == "retry"
    assert sleeps == [worker.RETRY_DELAY_SECONDS]

    assert worker.process_next_job() is True
    with session_factory() as session:
        second = get_job(session, job.id)
        assert second.status == "failed"
        assert second.attempt_count == 2
        assert second.error_message == "tts unavailable"
    assert sleeps == [worker.RETRY_DELAY_SECONDS]


def test_a_subject_with_no_sources_fails_without_a_retry(monkeypatch, session_factory):
    with session_factory() as session:
        job = create_job(session, payload={"videoSubject": "poo signals"}, max_attempts=2)

    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    _disable_cleanup(monkeypatch)
    sleeps = _no_sleep(monkeypatch)

    def fake_pipeline(*_args, **_kwargs):
        raise worker.NoSources("poo signals")

    monkeypatch.setattr(worker, "run_generation_pipeline", fake_pipeline)

    assert worker.process_next_job() is True
    with session_factory() as session:
        failed = get_job(session, job.id)
        assert failed.status == "failed"
        assert failed.error_message.startswith(research.NO_SOURCES)
    assert sleeps == []


def test_process_next_job_cancels_instead_of_requeue_when_cancel_races_failure(
    monkeypatch, session_factory
):
    with session_factory() as session:
        job = create_job(session, payload={"videoSubject": "cancel race"}, max_attempts=2)

    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    _disable_cleanup(monkeypatch)
    sleeps = _no_sleep(monkeypatch)

    def fake_pipeline(*_args, **_kwargs):
        with session_factory() as session:
            racing_job = get_job(session, job.id)
            racing_job.cancel_requested = True
            session.commit()
        raise RuntimeError("boom during cancel race")

    monkeypatch.setattr(worker, "run_generation_pipeline", fake_pipeline)

    assert worker.process_next_job() is True
    with session_factory() as session:
        updated = get_job(session, job.id)
        assert updated.status == "cancelled"
        assert updated.attempt_count == 1
        assert list_job_events(session, job.id)[-1].event_type == "cancelled"
    assert sleeps == []

    # Nothing claimable: the job is cancelled, not stuck in queued.
    assert worker.process_next_job() is False


def test_process_next_job_records_a_thumbnail_when_one_was_built(
    monkeypatch, session_factory
):
    with session_factory() as session:
        job = create_job(session, payload={"videoSubject": "with thumbnail"})

    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    _disable_cleanup(monkeypatch)

    def fake_pipeline(data, is_cancelled, on_log):
        return PipelineResult(
            video_path="output.mp4",
            archived_path=f"output/{data['jobId']}.mp4",
            title="Long one",
            youtube_video_id=None,
            upload_error=None,
            privacy_status="private",
            format_name="long",
            subtitles_path="subtitles/x.srt",
            thumbnail_path="output/thumb.jpg",
            narration_provider="elevenlabs",
            narration_fell_back=False,
            script="A narration script.",
            ai_model="llama3.1:8b",
            script_model="claude-opus-5",
            script_fell_back=False,
            sources=[],
        )

    monkeypatch.setattr(worker, "run_generation_pipeline", fake_pipeline)
    assert worker.process_next_job() is True

    with session_factory() as session:
        artifacts = {a.artifact_type: a for a in list_artifacts(session, job.id)}
        assert artifacts["thumbnail"].path == "output/thumb.jpg"
        assert artifacts["thumbnail"].metadata_json == {"format": "long"}


def test_process_next_job_stores_the_script(monkeypatch, session_factory):
    # Community posts read it after the fact; without it a post can only
    # restate the topic. The table existed from the start and nothing wrote
    # to it until now.
    from repository import get_script

    with session_factory() as session:
        job = create_job(session, payload={"videoSubject": "with script"})

    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    _disable_cleanup(monkeypatch)

    def fake_pipeline(data, is_cancelled, on_log):
        return PipelineResult(
            video_path="output.mp4",
            archived_path=f"output/{job.id}.mp4",
            title="T",
            youtube_video_id=None,
            upload_error=None,
            privacy_status="private",
            format_name="long",
            subtitles_path="subtitles/x.srt",
            thumbnail_path=None,
            narration_provider="elevenlabs",
            narration_fell_back=False,
            script="The deep sea is mostly unexplored.",
            ai_model="llama3.1:8b",
            script_model="claude-opus-5",
            script_fell_back=False,
            sources=[],
        )

    monkeypatch.setattr(worker, "run_generation_pipeline", fake_pipeline)
    assert worker.process_next_job() is True

    with session_factory() as session:
        assert get_script(session, job.id) == "The deep sea is mostly unexplored."
