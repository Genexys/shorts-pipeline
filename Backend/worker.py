import time

from dotenv import load_dotenv

from db import SessionLocal, init_db
from logstream import log
from pipeline import NoSources, PipelineCancelled, run_generation_pipeline
from repository import (
    add_artifact,
    add_research_sources,
    add_script,
    add_search_terms,
    add_stock_clips,
    append_event,
    claim_next_queued_job,
    get_job,
    mark_cancelled,
    mark_completed,
    mark_failed,
    recover_running_jobs,
    requeue_for_retry,
)
from notify import send_telegram
from startup_check import require_mounts, songs_required
from utils import ENV_FILE, SONGS_DIR, SUBTITLES_DIR, TEMP_DIR, check_env_vars, clean_dir
from youtube import TOKEN_FILE


POLL_SECONDS = 1.0
RETRY_DELAY_SECONDS = 30

_sleep = time.sleep


def _job_cancelled(job_id: str) -> bool:
    with SessionLocal() as session:
        job = get_job(session, job_id)
        if not job:
            return True
        return bool(job.cancel_requested or job.status == "cancelled")


def _log_event(job_id: str, message: str, level: str) -> None:
    with SessionLocal() as session:
        append_event(session, job_id, "log", level, str(message))
        session.commit()


def process_next_job() -> bool:
    with SessionLocal() as session:
        job = claim_next_queued_job(session)

    if not job:
        return False

    job_id = job.id

    clean_dir(str(TEMP_DIR))
    clean_dir(str(SUBTITLES_DIR))

    try:
        result = run_generation_pipeline(
            data={**job.payload, "jobId": job_id},
            is_cancelled=lambda: _job_cancelled(job_id),
            on_log=lambda message, level: _log_event(job_id, message, level),
        )
    except PipelineCancelled as err:
        with SessionLocal() as session:
            mark_cancelled(session, job_id, str(err))
    except NoSources as err:
        # Not retried: a second search finds the same nothing.
        with SessionLocal() as session:
            mark_failed(session, job_id, str(err))
    except Exception as err:
        should_delay_retry = False
        with SessionLocal() as session:
            current = get_job(session, job_id)
            if current and current.cancel_requested:
                mark_cancelled(session, job_id, "Cancelled during failure handling.")
            elif current and (current.attempt_count or 0) < current.max_attempts:
                requeue_for_retry(session, job_id, str(err))
                should_delay_retry = True
            else:
                mark_failed(session, job_id, str(err))
        if should_delay_retry:
            _sleep(RETRY_DELAY_SECONDS)
    else:
        try:
            with SessionLocal() as session:
                add_script(
                    session, job_id, result.script, result.script_model, commit=False
                )
                add_research_sources(session, job_id, result.sources, commit=False)
                add_search_terms(session, job_id, result.search_terms, commit=False)
                add_stock_clips(session, job_id, result.stock_clips, commit=False)
                add_artifact(
                    session,
                    job_id,
                    "video",
                    result.archived_path,
                    {
                        "title": result.title,
                        "uploadError": result.upload_error,
                        "format": result.format_name,
                        "narration": result.narration_provider,
                        "narrationFellBack": result.narration_fell_back,
                        "narrationError": result.narration_error,
                        "scriptModel": result.script_model,
                        "scriptFellBack": result.script_fell_back,
                        "scriptLocal": result.script_local,
                        "music": result.music_track,
                        "musicTheme": result.music_theme,
                        "claudeUsd": result.claude_usd,
                        "factCheck": result.fact_check,
                        "videoReview": result.video_review,
                        "persona": result.persona,
                        "reviewReasons": result.review_reasons,
                    },
                    commit=False,
                )
                if result.thumbnail_path:
                    add_artifact(
                        session,
                        job_id,
                        "thumbnail",
                        result.thumbnail_path,
                        {"format": result.format_name},
                        commit=False,
                    )
                if result.youtube_video_id:
                    add_artifact(
                        session,
                        job_id,
                        "youtube_video",
                        f"https://youtu.be/{result.youtube_video_id}",
                        {
                            "videoId": result.youtube_video_id,
                            "privacyStatus": result.privacy_status,
                        },
                        commit=False,
                    )
                mark_completed(session, job_id, result.video_path)
        except Exception as err:
            log(f"[-] Bookkeeping failed for job {job_id}: {err}", "error")
            try:
                with SessionLocal() as session:
                    mark_failed(session, job_id, f"bookkeeping failed: {err}")
            except Exception as inner_err:
                log(
                    f"[-] Could not mark job {job_id} failed after bookkeeping "
                    f"error: {inner_err}",
                    "error",
                )

    return True


def main() -> None:
    load_dotenv(ENV_FILE)
    # Before recover_running_jobs and before claiming anything: a worker that
    # cannot see its token or its songs will still happily build a video, just
    # a silent one that never uploads.
    require_mounts(
        "worker",
        token_file=TOKEN_FILE,
        songs_dir=SONGS_DIR,
        need_songs=songs_required(),
        notify=send_telegram,
    )
    check_env_vars()
    init_db()

    with SessionLocal() as session:
        recovered = recover_running_jobs(session)
    if recovered:
        print(f"[worker] recovered {len(recovered)} interrupted job(s)")

    while True:
        processed = process_next_job()
        if not processed:
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
