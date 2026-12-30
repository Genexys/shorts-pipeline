"""Autopilot: invents topics, queues generation jobs on a schedule, reports to Telegram.

Run:  uv run python Backend/autopilot.py
"""

import functools
import io
import os
import re
import sys
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence

import requests
from PIL import Image

from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.orm import Session

from analytics import fetch_metrics
from autopilot_config import (
    AutopilotConfig,
    ConfigError,
    choose_opening_arm,
    choose_persona,
    choose_register,
    next_format,
    slot_available,
    week_start,
)
from db import SessionLocal, init_db
from heartbeat import Heartbeat
from gpt import (
    ANNIVERSARY,
    CURIO,
    EXPLAINER,
    OPENING_CONTROL,
    TOPIC_BRIEFS,
    extract_json_object,
    write_creative,
)
from logstream import log
from models import Topic
from notify import TELEGRAM_MAX_CAPTION, send_telegram, send_telegram_photo
from repository import (
    add_topic,
    as_utc,
    count_longform_since,
    list_published_videos,
    upsert_metrics,
    count_topics_used_today,
    get_job,
    has_active_jobs,
    last_topic_used_at,
    daily_movement,
    get_research_sources,
    get_script,
    record_stats,
    top_performing_subjects,
    worst_performing_subjects,
    list_artifacts,
    mark_topic_finished,
    next_planned_topic,
    normalize_subject,
    queue_topic_job,
    recent_topic_subjects,
    release_topic_slot,
    topics_awaiting_result,
)
import anniversary
import footage_judge
import research
import search
from posts import generate_post
from thumbnail import pick_still
from startup_check import require_mounts
from utils import ENV_FILE, OUTPUT_DIR, PROJECT_ROOT, SONGS_DIR, TEMP_DIR
from video import probe_duration
from youtube import TOKEN_FILE, fetch_statistics

TICK_SECONDS = 60
CLEANUP_INTERVAL_SECONDS = 3600
TOPIC_ATTEMPTS = 3
TOPIC_FAILURE_NOTIFY_AFTER = 10
# Every topic the channel has used, not the last few: on 2026-10-30 to 11-10
# twenty of thirty-six topics were ones it had made two to six weeks before
# (the kettle, toast, a spoon three times), once they had fallen out of a
# fifty-topic window. A year of four a day is about 20k tokens of prompt.
RECENT_TOPICS_LIMIT = 2000
# A drafted topic sharing this share of its content words with one already
# used is the same video again, however it is worded ("quieter right before
# it boils" for "quieter just before it boils"): 60 % of them when two words
# are shared, half when three or more are. Two shared words at half is too
# loose: "a straw looks broken in a glass of water" is not "a glass of water
# sweats".
REPEAT_OVERLAP = 0.6
REPEAT_OVERLAP_LOOSE = 0.5
REPEAT_MIN_SHARED = 2
REPEAT_MANY_SHARED = 3
TOPIC_MIN_WORDS = 4
TOPIC_MAX_WORDS = 12
ERROR_TEXT_LIMIT = 500
STALL_WARNING_SECONDS = 3 * 3600
OUTPUT_RETENTION_PATTERNS = ("*.mp4", "*.jpg")
# Daily is plenty: the numbers move slowly, the API runs about three days
# behind anyway, and its quota is shared with uploads.
METRICS_REFRESH_INTERVAL_SECONDS = 24 * 3600
# How far back to ask. Comfortably longer than the channel's history, and the
# window costs nothing extra — one query covers every video in it.
METRICS_LOOKBACK_DAYS = 90
# A still lifts a community post's reach, and the post is meant to be pasted
# into Studio, so the caption is the post text and nothing else — a prefix
# would be copied along with it.
POST_STILL_NAME = "post_still.jpg"

# Counts are read once a day, in the morning, so each reading covers a whole
# finished day rather than a partial one. The Data API is current, unlike
# Analytics — that is the whole reason this exists alongside it.
STATS_HOUR = 9
# Retention comes from the Analytics API, which the documentation puts 48 to 72
# hours behind. A daily digest of it would mostly repeat itself; a week is the
# shortest interval over which the numbers actually move.
DIGEST_WEEKDAY = 0  # Monday
DIGEST_HOUR = 10
# Nothing younger than this has settled data to rank on. See §7.5 of the plan:
# the threshold is arithmetic, not caution.
DIGEST_MIN_AGE_DAYS = 7
# How many topics the model drafts before choosing one, and how many of the
# channel's best and worst Shorts it is shown while choosing. One idea per call
# used to be the whole search; ten drafted and one chosen costs a few hundred
# tokens more and compares the idea against its alternatives.
TOPIC_CANDIDATES = 8
TOPIC_EXAMPLES = 6
# What each format is ranked on, in words. Shorts rank on the share of viewers
# who did not swipe away at once (formats.ENGAGED_SHARE), long form on seconds
# watched.
DIGEST_LABELS = {
    "short": ("fewest swiped away", "most swiped away"),
    "long": ("held attention longest", "lost them earliest"),
}


def build_payload(
    config: AutopilotConfig,
    subject: str,
    format_name: str = "short",
    register: str = EXPLAINER,
    anchor: str = "",
    opening_arm: str = OPENING_CONTROL,
    persona: str = "",
) -> dict:
    """Same shape as Frontend/app.js sends, plus upload flag and thread count."""
    return {
        "videoSubject": subject,
        "format": format_name,
        "register": register,
        # The event an anniversary topic was built from. The script is written
        # in another process that never sees the day's list, and without this
        # it researches the topic line alone and writes about whatever the
        # words happen to match — a Kilby anniversary became a 2023 Stanford
        # press release that way.
        "anchor": anchor,
        # The opening-line experiment's arm. Stored with the job so the results
        # can be read back from generation_jobs.payload against video_metrics.
        "openingArm": opening_arm,
        # The persona telling it (persona.PERSONAS key), "" for the narrator.
        "persona": persona,
        "aiModel": config.model,
        "voice": config.voice,
        "paragraphNumber": config.paragraphs,
        "automateYoutubeUpload": True,
        "useMusic": config.use_music,
        "threads": os.cpu_count() or 2,
        "subtitlesPosition": config.subtitles_position,
        "customPrompt": config.custom_prompt,
        "color": config.color,
    }


def build_notifier(config: AutopilotConfig) -> Callable[[str], bool]:
    return functools.partial(
        send_telegram, token=config.telegram_bot_token, chat_id=config.telegram_chat_id
    )


# Words that say nothing about which video a topic is. The senses too: "your
# voice sound" is in helium and in recordings, which are two videos.
_TOPIC_STOPWORDS = set(
    """a an and are as at be but by can do does for from get gets go goes had has
    have how in into is it its just make makes not of off on or out over right so
    some than that the their them then there they this to too up was way were what
    when where which while who why will with you your yours
    feel feels look looks seem seems sound sounds turn turns stay stays keep keeps""".split()
)


def topic_words(subject: str) -> set:
    """A topic's content words, singular and lower case."""
    words = set()
    for word in re.findall(r"[a-z]+", (subject or "").lower()):
        if len(word) < 3 or word in _TOPIC_STOPWORDS:
            continue
        if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
            word = word[:-1]
        words.add(word)
    return words


def repeats_topic(subject: str, used: Sequence[str]) -> Optional[str]:
    """The used topic `subject` would be a second video of, or None."""
    words = topic_words(subject)
    if not words:
        return None
    for old in used:
        shared = len(words & topic_words(old))
        ratio = shared / len(words)
        if (shared >= REPEAT_MIN_SHARED and ratio >= REPEAT_OVERLAP) or (
            shared >= REPEAT_MANY_SHARED and ratio >= REPEAT_OVERLAP_LOOSE
        ):
            return old
    return None


def build_topic_prompt(
    niche: str,
    recent: list[str],
    register: str = EXPLAINER,
    material: str = "",
    best: Sequence[str] = (),
    worst: Sequence[str] = (),
    unavailable: Sequence[str] = (),
) -> str:
    # Substitution happens after dedent/strip (via .format, not an f-string): recent
    # subjects are unindented, and interpolating them before dedent would drag the
    # whole block's common-indent calculation down to zero, leaving every other line
    # still indented.
    recent_block = "\n".join(f"- {subject}" for subject in recent) or "- (none yet)"
    template = textwrap.dedent(
        """
        You pick topics for short vertical YouTube videos (YouTube Shorts).

        Channel niche: {niche}

        {material}Every topic must meet these requirements:
        - Written in English.
        - Between {min_words} and {max_words} words.
        - {brief}
        - Must not repeat or rephrase any of the topics already used below.

        Topics already used (do not repeat, do not paraphrase):
        {recent_block}

        {performance}First write {candidates} candidate topics that meet the requirements.
        Then choose the one a viewer scrolling a feed is least likely to swipe
        past in the first two seconds: the one whose surprising claim they can
        recognise from their own life at once.

        Also name, as a two- or three-word stock footage search term, the one
        particular animal, person, object or place the chosen video cannot be
        shown without ("horned lizard", "Citigroup Center"), or "" when ordinary
        footage of everyday things will do (a kettle, a glass of water).
        {unavailable}
        Return ONLY a JSON object: {{"candidates": ["...", "..."], "subject": "...", "must_show": "..."}}
        """
    ).strip()
    material_block = (
        "Real material found by searching. Pick one of these and turn it into a\n"
        "        topic; do not invent something else, and do not use anything the\n"
        f"        notes do not support.\n\n        {material}\n\n        "
        if material.strip()
        else ""
    )
    return template.format(
        niche=niche,
        min_words=TOPIC_MIN_WORDS,
        max_words=TOPIC_MAX_WORDS,
        recent_block=recent_block,
        brief=TOPIC_BRIEFS[register],
        material=material_block,
        performance=performance_block(best, worst),
        candidates=TOPIC_CANDIDATES,
        unavailable=unavailable_block(unavailable),
    )


def unavailable_block(things: Sequence[str]) -> str:
    """The things the stock libraries were found to have no footage of, or ""."""
    if not things:
        return ""
    listed = ", ".join(f'"{thing}"' for thing in things)
    return (
        f"No stock footage could be found of {listed}; "
        "do not choose a topic that needs it.\n"
    )


def performance_block(best: Sequence[str], worst: Sequence[str]) -> str:
    """What this channel's own numbers say, for the topic prompt; "" without any.

    Ranked on the share of viewers who did not swipe away at once, which is
    what decided how far a Short travelled in the first month: every Short got
    a test batch of about a thousand views, and the ones viewers stayed on
    were the ones that got more.
    """
    if not best and not worst:
        return ""
    lines = ["What this channel's own viewers did, by the share who stayed past the first seconds."]
    if best:
        lines.append("Kept the most viewers:")
        lines += [f"- {subject}" for subject in best]
    if worst:
        lines.append("Lost the most viewers at once:")
        lines += [f"- {subject}" for subject in worst]
    lines.append(
        "These are the kind of topic to look for, never topics to make again. "
        "Openings set in the viewer's own day, on an object or a sensation they "
        "know, kept the most; openings on a name, a place or a species kept the "
        "fewest."
    )
    return "\n        ".join(lines) + "\n\n        "


# Thumbnails looked at to tell whether stock footage of a thing exists.
STOCK_PREVIEWS = 8
PREVIEW_TIMEOUT_SECONDS = 20
PREVIEW_SIDE = 384


def stock_has(thing: str) -> Optional[bool]:
    """Whether the stock libraries have real footage of `thing`; None if unknown.

    Unknown (no keys, no model, a failed request) lets the topic through: a
    check that cannot run must not stop the channel.
    """
    urls = search.stock_previews(thing, STOCK_PREVIEWS)
    if urls is None:
        return None
    if not urls:
        return False
    jpegs = []
    for url in urls:
        try:
            response = requests.get(url, timeout=PREVIEW_TIMEOUT_SECONDS)
            response.raise_for_status()
            with Image.open(io.BytesIO(response.content)) as image:
                # A thumbnail tells a newt from a salamander at this size, for a
                # fifth of the tokens of the full preview.
                image = image.convert("RGB")
                image.thumbnail((PREVIEW_SIDE, PREVIEW_SIDE))
                out = io.BytesIO()
                image.save(out, "JPEG", quality=80)
                jpegs.append(out.getvalue())
        except Exception:
            continue
    return footage_judge.shows_thing(jpegs, thing) if jpegs else None


class Autopilot:
    def __init__(
        self,
        config: AutopilotConfig,
        session_factory: Callable[[], Session],
        notify: Callable[[str], bool] = send_telegram,
        generate: Callable[[str, str], str] = write_creative,
        output_dir: Path = OUTPUT_DIR,
        fetch_metrics: Callable = fetch_metrics,
        generate_post: Callable = generate_post,
        send_photo: Callable = send_telegram_photo,
        stock_has: Callable[[str], Optional[bool]] = stock_has,
    ) -> None:
        self.config = config
        self.session_factory = session_factory
        self.notify = notify
        self.generate = generate
        self.output_dir = Path(output_dir)
        self.fetch_metrics = fetch_metrics
        self.generate_post = generate_post
        self.send_photo = send_photo
        self.stock_has = stock_has
        self.failed_topic_ticks = 0
        self.topic_failure_notified = False
        self.last_cleanup_at: Optional[datetime] = None
        self.last_metrics_at: Optional[datetime] = None
        self.last_stats_day = None
        self.last_digest_week = None
        self.stall_notified: set[int] = set()

    # -- messages ------------------------------------------------------------

    def start_message(self) -> str:
        return (
            f"Autopilot started. Niche: {self.config.niche}. "
            f"{self.config.videos_per_day}/day, window {self.config.window_label} "
            f"{self.config.tz_name}. Long form: {self.config.longform_per_week}/week."
        )

    # -- tick ----------------------------------------------------------------

    def database_reachable(self) -> bool:
        try:
            with self.session_factory() as session:
                session.execute(text("SELECT 1"))
            return True
        except Exception as err:
            log(f"[-] Database unreachable: {err}", "error")
            return False

    def run_tick(self, now: datetime) -> None:
        for step in (
            lambda: self.finish_completed_topics(),
            lambda: self.warn_stalled_topics(now),
            lambda: self.maybe_create_job(now),
            lambda: self.refresh_metrics(now),
            lambda: self.snapshot_stats(now),
            lambda: self.weekly_digest(now),
            lambda: self.cleanup_output(now),
        ):
            try:
                step()
            except Exception as err:
                log(f"[-] Autopilot step failed: {err}", "error")

    # -- step 1 --------------------------------------------------------------

    def finish_completed_topics(self) -> int:
        finished = 0
        with self.session_factory() as session:
            for topic in topics_awaiting_result(session):
                job = get_job(session, topic.job_id) if topic.job_id else None
                if job is None:
                    job_ref = topic.job_id or "unknown"
                    mark_topic_finished(session, topic.id, "failed")
                    self.notify(f"❌ {topic.subject}\njob {job_ref} not found\njob {job_ref}, attempts 0")
                    finished += 1
                    continue
                if job.status == "completed":
                    message = self._success_message(session, topic, job.id)
                    mark_topic_finished(session, topic.id, "done")
                    self.notify(message)
                    finished += 1
                    # After the result, never instead of it: a post that cannot
                    # be written must not cost the notification that the video
                    # is live.
                    try:
                        self.send_post_draft(session, topic, job)
                    except Exception as err:
                        log(f"[-] Could not draft a post: {err}", "warning")
                    continue
                elif job.status == "failed" and (job.error_message or "").startswith(
                    research.NO_SOURCES
                ):
                    # Nothing to write it from: another topic takes the slot.
                    message = f"⏭ {topic.subject}\ntoo few sources; skipped, another topic takes the slot\njob {job.id}"
                    release_topic_slot(session, topic.id)
                elif job.status == "failed":
                    error = (job.error_message or "unknown error")[:ERROR_TEXT_LIMIT]
                    message = f"❌ {topic.subject}\n{error}\njob {job.id}, attempts {job.attempt_count}"
                    mark_topic_finished(session, topic.id, "failed")
                elif job.status == "cancelled":
                    message = f"⚠️ {topic.subject} cancelled\njob {job.id}"
                    mark_topic_finished(session, topic.id, "failed")
                else:
                    continue
                finished += 1
                self.notify(message)
        return finished

    def _success_message(self, session: Session, topic: Topic, job_id: str) -> str:
        title = topic.subject
        second_line = "upload skipped: unknown reason"
        # A list, not a string: a run can degrade in more than one way at once,
        # and the second warning used to silently overwrite the first.
        warnings: list = []
        script_warning = ""
        script_model = ""
        written_locally = False
        uploaded_private = False
        review_reasons: list = []
        review_notes: list = []
        for artifact in list_artifacts(session, job_id):
            metadata = artifact.metadata_json or {}
            if artifact.artifact_type == "video":
                title = metadata.get("title") or title
                if metadata.get("uploadError"):
                    second_line = f"upload skipped: {metadata['uploadError']}"
                if metadata.get("narrationFellBack"):
                    # Almost always exhausted ElevenLabs credits. Worth saying
                    # out loud: the video is fine but sounds like a different
                    # channel, and every one after it will too until topped up.
                    warnings.append(
                        f"⚠️ narrated with {metadata.get('narration')} — "
                        "the paid voice was unavailable"
                        + (f": {metadata['narrationError']}" if metadata.get("narrationError") else "")
                    )
                if metadata.get("scriptFellBack"):
                    # The difference between the two writers is visible in the
                    # script: the fallback restates its own sentences and skips
                    # the turn a curio lives on. Until now this was a log line
                    # in a container that a deploy throws away.
                    script_warning = (
                        f"⚠️ written by {metadata.get('scriptModel')} — "
                        "the stronger model was unavailable or declined"
                    )
                script_model = metadata.get("scriptModel") or ""
                review_reasons = list(metadata.get("reviewReasons") or [])
                review_notes = list((metadata.get("videoReview") or {}).get("minor") or [])
                written_locally = (
                    bool(metadata.get("scriptLocal")) and metadata.get("format") == "long"
                )
            elif artifact.artifact_type == "youtube_video":
                second_line = artifact.path
                uploaded_private = metadata.get("privacyStatus") == "private"
        if written_locally and uploaded_private:
            # The pipeline held it back: a long video the local model had a
            # hand in went out public on 2026-09-28 with a fabricated claim
            # about a real doctor. Nothing else will publish it, so the report
            # has to say plainly that the owner must.
            script_warning = (
                "🔒 uploaded as PRIVATE for review — part of the script was "
                f"written by the local model ({script_model}). Watch it, then "
                "publish it by hand in YouTube Studio if it holds up."
            )
        if review_reasons and uploaded_private:
            # A check found something it could not fix. Nothing else will
            # publish the video, so the report says what to look at.
            warnings.append(
                "🔒 uploaded as PRIVATE for review:\n"
                + "\n".join(f"  • {reason}" for reason in review_reasons[:5])
                + "\nCheck it, fix or pin a correction, then publish it by hand."
            )
        if review_notes:
            # Minor findings do not hold the video. They used to be a line in
            # the worker's log; here they can be looked at, or ignored.
            warnings.append(
                "📝 review notes (not held):\n"
                + "\n".join(f"  • {note}" for note in review_notes[:3])
            )
        if script_warning:
            warnings.append(script_warning)
        tail = "".join(f"\n{line}" for line in warnings)
        return f"✅ {title}\n{second_line}{tail}\njob {job_id}"

    def send_post_draft(self, session: Session, topic: Topic, job) -> bool:
        """Sends a ready-to-paste community post, with a still from the video.

        For a text post the caption is the post text alone: Telegram copies a
        caption whole, so anything added around it would be pasted into Studio
        too. A poll or a quiz is entered field by field, and its draft says
        which it is and, for a quiz, marks the correct answer — see Post.render.
        """
        script = get_script(session, job.id) or ""
        notes = "\n\n".join(
            f"[{index}] {row.title or row.url}\n{row.snippet}"
            for index, row in enumerate(get_research_sources(session, job.id), 1)
        )
        title = topic.subject
        video_path = None
        for artifact in list_artifacts(session, job.id):
            if artifact.artifact_type == "video":
                video_path = PROJECT_ROOT / artifact.path
                title = (artifact.metadata_json or {}).get("title") or title

        post = self.generate_post(
            topic.subject, title, script, self.config.model, research=notes
        )
        if post is None:
            log("[!] No usable post text for this video.", "warning")
            return False

        text = post.render()
        still = self._still_for(job.id, video_path)
        sent = False
        if still and len(text) <= TELEGRAM_MAX_CAPTION:
            sent = self.send_photo(still, text)
        elif still:
            # Too long to ride along with the picture; both are still wanted.
            self.send_photo(still, "")
            sent = self.notify(text)
        else:
            sent = self.notify(text)
        log(f"[+] Drafted a {post.kind} post for job {job.id}", "success")
        return bool(sent)

    def _still_for(self, job_id: str, video_path: Optional[Path]) -> Optional[str]:
        """A frame from the finished video, or None if one cannot be read."""
        if not video_path or not Path(video_path).exists():
            return None
        try:
            return pick_still(
                str(video_path),
                str(TEMP_DIR / f"{job_id}-{POST_STILL_NAME}"),
                duration=probe_duration(str(video_path)),
                work_dir=TEMP_DIR / f"{job_id}-still",
                ffmpeg=os.getenv("FFMPEG_BINARY", "").strip() or "ffmpeg",
            )
        except Exception as err:
            log(f"[!] Could not take a still ({err}).", "warning")
            return None

    def warn_stalled_topics(self, now: datetime) -> int:
        """Notify once per topic when its job has been queued/running for too long."""
        warned = 0
        with self.session_factory() as session:
            for topic in topics_awaiting_result(session):
                if topic.id in self.stall_notified or topic.job_id is None:
                    continue
                job = get_job(session, topic.job_id)
                if job is None or job.status not in ("queued", "running"):
                    continue
                used_at = as_utc(topic.used_at)
                if used_at is None or (now - used_at).total_seconds() < STALL_WARNING_SECONDS:
                    continue
                hours = int((now - used_at).total_seconds() // 3600)
                self.stall_notified.add(topic.id)
                self.notify(
                    f"⚠️ {topic.subject}\njob {job.id} {job.status} for {hours}h, worker may be stuck"
                )
                warned += 1
        return warned

    # -- step 2 --------------------------------------------------------------

    def maybe_create_job(self, now: datetime) -> Optional[str]:
        with self.session_factory() as session:
            used_today = count_topics_used_today(session, now, self.config.tz)
            last_used = last_topic_used_at(session)
            if not slot_available(now, self.config, used_today, last_used):
                return None
            # Not atomic against a concurrent POST /api/generate: the worker only runs
            # one job at a time, so a race here costs one extra queued job, not a crash.
            if has_active_jobs(session):
                log("[*] Autopilot: a job is already queued or running, waiting.", "info")
                return None

            register = choose_register(self.config)
            topic = next_planned_topic(session)
            anchor = ""
            if topic is None:
                topic, anchor = self.generate_topic(session, register)
            if topic is None:
                return None

            longform_this_week = count_longform_since(
                session, week_start(now, self.config.tz)
            )
            format_name = next_format(
                longform_this_week,
                self.config,
                now.astimezone(self.config.tz).weekday(),
            )

            opening_arm = choose_opening_arm(self.config, format_name, register)
            persona = choose_persona(self.config, format_name)
            job = queue_topic_job(
                session,
                topic,
                build_payload(
                    self.config, topic.subject, format_name, register, anchor,
                    opening_arm, persona,
                ),
                now=now,
            )
            log(
                f"[+] Autopilot queued {format_name} {register} job {job.id} "
                f"for topic '{topic.subject}' (opening: {opening_arm}"
                f"{', persona: ' + persona if persona else ''})",
                "success",
            )
            return job.id

    def generate_topic(
        self, session: Session, register: str = EXPLAINER
    ) -> tuple:
        """Returns (topic, anchor). The anchor is the event an anniversary
        topic came from, and empty for every other register."""
        recent = recent_topic_subjects(session, RECENT_TOPICS_LIMIT)
        # A curio is found, not invented. Asked to make one up, the model
        # produces either an overstatement it will later defend by fabricating,
        # or a fact it half-remembers.
        material = ""
        if register == CURIO and research.is_configured():
            seed = research.curio_seed()
            found = research.gather([seed], limit=research.DEFAULT_RESULT_COUNT)
            material = research.format_brief(found)
            log(
                f"[+] Curio seed '{seed}': {len(found)} source(s).",
                "info" if found else "warning",
            )
        elif register == ANNIVERSARY:
            events = anniversary.fetch_events()
            material = anniversary.format_events(events)
            log(f"[+] {len(events)} usable events for today.", "info" if events else "warning")
            if not events:
                # Most days are wars and disasters once the grim ones are cut.
                # An explainer beats an anniversary forced out of nothing.
                register = EXPLAINER

        best = top_performing_subjects(session, "short", TOPIC_EXAMPLES, DIGEST_MIN_AGE_DAYS)
        worst = worst_performing_subjects(session, "short", TOPIC_EXAMPLES, DIGEST_MIN_AGE_DAYS)
        unavailable: list = []

        def topic_prompt() -> str:
            return build_topic_prompt(
                self.config.niche, recent, register, material,
                best=best, worst=worst, unavailable=unavailable,
            )

        prompt = topic_prompt()
        last_problem = "no response"
        for attempt in range(1, TOPIC_ATTEMPTS + 1):
            try:
                response = self.generate(prompt, self.config.model)
            except Exception as err:
                last_problem = f"model error: {err}"
                log(f"[-] Topic attempt {attempt}/{TOPIC_ATTEMPTS}: {last_problem}", "warning")
                continue
            parsed = extract_json_object(response)
            subject = parsed.get("subject") if isinstance(parsed, dict) else None
            candidates = parsed.get("candidates") if isinstance(parsed, dict) else None
            if isinstance(candidates, list) and candidates:
                log(f"[+] {len(candidates)} topic candidates: "
                    + " | ".join(str(c)[:60] for c in candidates[:TOPIC_CANDIDATES]), "info")
            if not isinstance(subject, str) or not subject.strip():
                last_problem = "response is not JSON with a 'subject' key"
                log(f"[-] Topic attempt {attempt}/{TOPIC_ATTEMPTS}: {last_problem}", "warning")
                continue
            subject = " ".join(subject.split())
            picked_subject = subject
            repeated = repeats_topic(subject, recent)
            if repeated and register != ANNIVERSARY:
                # The anniversary's anchor belongs to its own subject, so only
                # the other registers can fall back to a candidate.
                fresh = [
                    " ".join(str(c).split())
                    for c in (candidates if isinstance(candidates, list) else [])
                    if isinstance(c, str) and not repeats_topic(c, recent)
                    and TOPIC_MIN_WORDS <= len(str(c).split()) <= TOPIC_MAX_WORDS
                ]
                if fresh:
                    log(f"[-] '{subject}' would repeat '{repeated}'; using '{fresh[0]}'.", "warning")
                    subject, repeated = fresh[0], None
            if repeated:
                last_problem = f"'{subject}' repeats '{repeated}'"
                log(f"[-] Topic attempt {attempt}/{TOPIC_ATTEMPTS}: {last_problem}", "warning")
                continue
            # An anniversary topic must carry the event it came from; nothing
            # else downstream can recover it.
            picked = parsed.get("anchor") if isinstance(parsed, dict) else None
            anchor = " ".join(picked.split()) if isinstance(picked, str) else ""
            if register == ANNIVERSARY and not anchor:
                last_problem = "anniversary topic came back without an anchor"
                log(f"[-] Topic attempt {attempt}/{TOPIC_ATTEMPTS}: {last_problem}", "warning")
                continue
            word_count = len(subject.split())
            if word_count < TOPIC_MIN_WORDS or word_count > TOPIC_MAX_WORDS:
                last_problem = f"subject has {word_count} words: '{subject}'"
                log(f"[-] Topic attempt {attempt}/{TOPIC_ATTEMPTS}: {last_problem}", "warning")
                continue
            # What the video cannot be shown without, for the model's own pick;
            # a fallback candidate came without one.
            needed = parsed.get("must_show") if subject == picked_subject else None
            must_show = " ".join(needed.split()) if isinstance(needed, str) else ""
            if must_show and self.stock_has(must_show) is False:
                unavailable.append(must_show)
                last_problem = f"no stock footage of '{must_show}' for '{subject}'"
                log(f"[-] Topic attempt {attempt}/{TOPIC_ATTEMPTS}: {last_problem}", "warning")
                prompt = topic_prompt()
                continue
            topic = add_topic(session, subject, self.config.niche, "claude")
            if topic is None:
                last_problem = f"duplicate topic '{normalize_subject(subject)}'"
                log(f"[-] Topic attempt {attempt}/{TOPIC_ATTEMPTS}: {last_problem}", "warning")
                continue
            self.failed_topic_ticks = 0
            self.topic_failure_notified = False
            return topic, anchor

        self.failed_topic_ticks += 1
        log(
            f"[!] Autopilot could not get a topic ({last_problem}). "
            f"Failed ticks in a row: {self.failed_topic_ticks}.",
            "warning",
        )
        if self.failed_topic_ticks >= TOPIC_FAILURE_NOTIFY_AFTER and not self.topic_failure_notified:
            self.topic_failure_notified = True
            self.notify(
                f"⚠️ Autopilot: topic generation failed {self.failed_topic_ticks} ticks in a row. "
                f"Last problem: {last_problem}"
            )
        return None, ""

    # -- step 3 --------------------------------------------------------------

    def refresh_metrics(self, now: datetime) -> int:
        """Pulls settled performance numbers for everything published.

        Returns the number of videos that had processed data. Videos the API
        has not finished processing are simply not written: absent is not zero,
        and storing a zero for a two-day-old video would make every fresh
        upload rank as a failure.

        Like every autopilot step this must not raise; run_tick isolates it,
        and metrics are a nicety while making videos is the job.
        """
        if self.last_metrics_at is not None and (
            now - self.last_metrics_at
        ) < timedelta(seconds=METRICS_REFRESH_INTERVAL_SECONDS):
            return 0
        self.last_metrics_at = now

        with self.session_factory() as session:
            published = list_published_videos(session)
        if not published:
            return 0

        since = (now - timedelta(days=METRICS_LOOKBACK_DAYS)).date()
        # One request for every video, not one per video: the query is cheap
        # next to videos.insert but it is not free, and the quota is shared.
        measured = self.fetch_metrics([row[0] for row in published], since)
        if not measured:
            log(
                f"[*] No settled analytics yet for any of {len(published)} "
                f"published video(s).",
                "info",
            )
            return 0

        with self.session_factory() as session:
            for video_id, job_id, format_name, published_at in published:
                metrics = measured.get(video_id)
                if metrics is None:
                    continue
                upsert_metrics(
                    session, metrics, job_id, format_name, published_at, commit=False
                )
            session.commit()
        log(f"[+] Refreshed metrics for {len(measured)} video(s).", "success")
        return len(measured)

    def snapshot_stats(self, now: datetime) -> int:
        """Records each video's current counts, once per morning.

        These come from the Data API, which is current. The Analytics numbers
        that drive ranking run two to three days behind by design, so without
        this there is no way to see what a video published today is doing.
        """
        local = now.astimezone(self.config.tz)
        if local.hour < STATS_HOUR or self.last_stats_day == local.date():
            return 0

        with self.session_factory() as session:
            published = list_published_videos(session)
        if not published:
            self.last_stats_day = local.date()
            return 0

        counts = fetch_statistics([row[0] for row in published])
        if not counts:
            log("[!] No statistics came back; will try again tomorrow.", "warning")
            self.last_stats_day = local.date()
            return 0

        with self.session_factory() as session:
            record_stats(session, local.date(), counts, commit=False)
            movement = daily_movement(
                session, local.date(), local.date() - timedelta(days=1)
            )
            session.commit()
        self.last_stats_day = local.date()

        self.notify(self._movement_message(movement))
        log(f"[+] Recorded counts for {len(counts)} video(s).", "success")
        return len(counts)

    def _movement_message(self, movement: list) -> str:
        """Yesterday's numbers, busiest first."""
        total = sum(views for _, views, _ in movement)
        gained = sum(gain for _, _, gain in movement if gain is not None)
        lines = [f"📊 {gained:+} views yesterday, {total} on the channel"]
        for video_id, views, gain in movement[:5]:
            change = "new" if gain is None else f"{gain:+}"
            lines.append(f"  {change:>6}  {views:>6} total  youtu.be/{video_id}")
        return "\n".join(lines)

    def weekly_digest(self, now: datetime) -> bool:
        """Once a week, what the settled retention numbers say."""
        local = now.astimezone(self.config.tz)
        week = (local.isocalendar().year, local.isocalendar().week)
        if (
            local.weekday() != DIGEST_WEEKDAY
            or local.hour < DIGEST_HOUR
            or self.last_digest_week == week
        ):
            return False
        self.last_digest_week = week

        with self.session_factory() as session:
            lines = ["🗓 Weekly retention"]
            for format_name in ("short", "long"):
                best = top_performing_subjects(
                    session, format_name, 3, DIGEST_MIN_AGE_DAYS
                )
                worst = worst_performing_subjects(
                    session, format_name, 2, DIGEST_MIN_AGE_DAYS
                )
                if not best:
                    lines.append(
                        f"\n{format_name}: nothing older than "
                        f"{DIGEST_MIN_AGE_DAYS} days has settled data yet."
                    )
                    continue
                kept, lost = DIGEST_LABELS[format_name]
                lines.append(f"\n{format_name} — {kept}:")
                lines += [f"  + {subject}" for subject in best]
                if worst:
                    lines.append(f"{format_name} — {lost}:")
                    lines += [f"  - {subject}" for subject in worst]
        self.notify("\n".join(lines))
        return True

    # -- step 4 --------------------------------------------------------------

    def cleanup_output(self, now: datetime) -> int:
        if self.last_cleanup_at is not None and (
            now - self.last_cleanup_at
        ) < timedelta(seconds=CLEANUP_INTERVAL_SECONDS):
            return 0
        self.last_cleanup_at = now
        if not self.output_dir.exists():
            return 0
        cutoff = now.timestamp() - self.config.output_retention_days * 86400
        deleted = 0
        # Thumbnails are archived beside their video, so they age out with it.
        for pattern in OUTPUT_RETENTION_PATTERNS:
            for path in self.output_dir.glob(pattern):
                try:
                    if path.is_file() and path.stat().st_mtime < cutoff:
                        path.unlink()
                        deleted += 1
                except OSError as err:
                    log(f"[-] Could not delete {path}: {err}", "warning")
        if deleted:
            log(f"[+] Autopilot deleted {deleted} old file(s) from {self.output_dir}", "info")
        return deleted


def main() -> int:
    load_dotenv(ENV_FILE)
    # The autopilot queues every job with upload switched on, so a blind
    # autopilot is what turns a mount problem into a published gap. It has no
    # Songs mount of its own; the worker checks those.
    require_mounts(
        "autopilot",
        token_file=TOKEN_FILE,
        songs_dir=SONGS_DIR,
        need_songs=False,
        notify=send_telegram,
    )
    init_db()
    try:
        config = AutopilotConfig.from_env()
    except ConfigError as err:
        print(f"[autopilot] configuration error: {err}")
        return 1

    pilot = Autopilot(config, SessionLocal, notify=build_notifier(config))
    log(f"[+] {pilot.start_message()}", "success")
    pilot.notify(pilot.start_message())
    # After the mount check and the database: a ping means the autopilot is
    # ready to work, not merely that its process is up.
    heartbeat = Heartbeat.from_env()
    log(f"[*] {heartbeat.describe()}", "info")

    while True:
        pilot.run_tick(datetime.now(timezone.utc))
        heartbeat.beat(alive=pilot.database_reachable)
        time.sleep(TICK_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
