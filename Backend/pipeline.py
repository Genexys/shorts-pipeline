import math
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Callable, Optional
from uuid import uuid4

from moviepy import AudioFileClip, concatenate_audioclips

import fact_check
import footage_judge
import knowledge
import persona as personas
import research
import shot_list
import video_review
from formats import LONG, VideoFormat, resolve_format
from gpt import (
    generate_long_script,
    generate_response,
    keywords_from_subject,
    generate_metadata,
    opening_variant_count,
    strengthen_opening,
    generate_script,
    get_search_terms,
    NARRATION_WORDS_PER_SECOND,
    select_music_theme,
    target_words_for,
    words_for_seconds,
)
from logstream import log
import writer
from search import search_for_stock_videos
from thumbnail import build_thumbnail
from speech import ELEVENLABS, narration_plan, synthesize_sentences
from utils import (
    OUTPUT_DIR,
    PROJECT_ROOT,
    SUBTITLES_DIR,
    TEMP_DIR,
    choose_random_song,
)
from video import (
    OPENING_SAMPLE_SECONDS,
    CHECK_LATER_SECONDS,
    MIN_CHECK_LATER_SECONDS,
    combine_videos,
    find_usable_footage,
    make_silence,
    promote_strongest_opening,
    probe_duration,
    generate_subtitles,
    generate_video,
    mix_background_music,
    normalize_audio,
    sample_frame,
    save_video,
)
from instagram import upload_reel
from youtube import (
    resolve_language,
    upload_captions,
    resolve_privacy_status,
    upload_thumbnail,
    upload_video,
)


# The shortest clip worth using when footage runs out. Below this a clip is a
# flicker however long the shot holding it.
MIN_FALLBACK_CLIP_SECONDS = 3


class PipelineCancelled(Exception):
    pass


class NoSources(Exception):
    """The search found too little on the subject, so no video is made.

    Fewer than research.MIN_USABLE_SOURCES and the brief is dropped, so the
    script would be written from nothing and have nothing to be checked
    against. On 2026-10-12 the source judge dropped all five results for
    "some female animals signal they're ready to mate through their poo"; the
    script that followed named no animal, and the fact check, left with common
    knowledge, held it for two claims the science does not support. Retrying
    finds the same nothing, so the worker does not.
    """

    def __init__(self, subject: str) -> None:
        super().__init__(f"{research.NO_SOURCES} on the subject, so no video was made: {subject}")


def _with_section_pauses(
    plan: list, audio_paths: list, pause_seconds: float
) -> list:
    """Interleaves silence between sections, leaving none at either end.

    `plan` groups the chunks by section, so the boundaries are known without
    re-parsing the script.
    """
    if pause_seconds <= 0 or len(plan) < 2:
        return list(audio_paths)

    combined: list = []
    cursor = 0
    for index, section in enumerate(plan):
        if index:
            combined.append(
                make_silence(pause_seconds, str(TEMP_DIR / f"{uuid4()}.mp3"))
            )
        combined.extend(audio_paths[cursor : cursor + len(section)])
        cursor += len(section)
    return combined


def footage_timeline(
    segments: list, url_for_path: dict, clip_origin: dict
) -> list:
    """Each planned shot with its start time and the search that found it.

    `segments` is combine_videos' (path, seconds) plan, already in playing
    order; shots are laid end to end, with no transitions between them, so a
    shot starts where the previous one stopped. A clip reused to fill the
    length appears once per time it plays.
    """
    timeline = []
    start = 0.0
    for position, (path, seconds) in enumerate(segments):
        url = url_for_path.get(path, "")
        origin = clip_origin.get(url, {})
        timeline.append(
            {
                "position": position,
                "start_seconds": round(start, 3),
                "duration_seconds": round(float(seconds), 3),
                "search_term": origin.get("term", ""),
                "search_pass": origin.get("search_pass", ""),
                "url": url,
            }
        )
        start += float(seconds)
    return timeline


def summarize_searches(searches: list, clip_origin: dict, timeline: list) -> list:
    """What each search returned, and how much of it the video used.

    Credited by identity, not by the term's text: the short-clips pass repeats
    the script terms, and each run should be credited only with its own clips.
    A clip counts once however many times it plays.
    """
    played = {shot["url"] for shot in timeline}
    return [
        {
            "search_pass": entry["search_pass"],
            "term": entry["term"],
            "results": len(entry["urls"]),
            "used": sum(
                1
                for url, origin in clip_origin.items()
                if origin is entry and url in played
            ),
        }
        for entry in searches
    ]


def held_for_review(fmt: VideoFormat, script_local: bool) -> bool:
    """Whether a video goes up private, whatever YOUTUBE_PRIVACY_STATUS says.

    On 2026-09-28 claude-opus-5 was overloaded through a long video, the local
    model wrote five of its eight sections, and it went out public with a
    fabricated claim about a real doctor (https://youtu.be/uynIVYwuEvw). A long
    video is eight sections of claims, so one the local model had any hand in
    stays private until the owner has watched it and published it by hand.

    A Short keeps the configured status; its report still carries the warning.
    """
    return fmt is LONG and script_local


@dataclass
class PipelineResult:
    video_path: str            # "output.mp4" relative to PROJECT_ROOT
    archived_path: str         # "output/<job_id>.mp4" relative to PROJECT_ROOT
    title: str
    youtube_video_id: Optional[str]
    upload_error: Optional[str]
    privacy_status: str
    format_name: str
    subtitles_path: str
    thumbnail_path: Optional[str]  # "output/<job_id>.jpg" relative to PROJECT_ROOT
    narration_provider: str
    narration_fell_back: bool
    script: str                # persisted by the worker; community posts read it
    ai_model: str              # the model the request asked for
    # The model that actually wrote the script, which is not always the one
    # asked for: the fallback Claude model stands in when the primary is
    # overloaded. Recording ai_model here instead once filed every script
    # under llama3.1:8b, including the ones Opus wrote.
    script_model: str
    # Whether the stronger model was configured and did not end up writing.
    # Silent until now: the only trace was a log line, and the container that
    # held it is recreated on every deploy.
    script_fell_back: bool
    # Everything research found, not only what the script used. The leftovers
    # are what a community post can say that the video did not.
    sources: list
    # Whether script_fell_back went all the way to the local model rather than
    # to the second Claude model. Only this one holds a long video back for
    # review. A default, so a result built in a test needs none.
    script_local: bool = False
    # Every stock search and every shot's origin, as plain dicts for
    # add_search_terms and add_stock_clips. Defaults, so a result built before
    # footage was chosen — or in a test — needs neither.
    search_terms: list = field(default_factory=list)
    stock_clips: list = field(default_factory=list)
    # Why the paid voice was not used, in its own words. None when it was.
    narration_error: Optional[str] = None
    # The Instagram Reel, when the video was cross-posted. A default, because
    # cross-posting is off by default and every result predating it has none.
    instagram_media_id: Optional[str] = None
    # The music bed under the video, by file name, and the theme it was picked
    # for. None when the video went out without music. Stored with the video so
    # the next one can avoid repeating it, and so a review can see what played.
    music_track: Optional[str] = None
    music_theme: Optional[str] = None
    # Dollars of Claude calls made for this video, as priced in writer.py. The
    # console's usage page is the bill; this is for watching the balance.
    claude_usd: Optional[float] = None
    # The fact check's findings (fact_check.ScriptCheck.summary), and every
    # reason the video went up private for review. Empty when nothing held it.
    fact_check: Optional[dict] = None
    # What the look at the finished video found (video_review.Review.summary).
    video_review: Optional[dict] = None
    # The persona that told the video (persona.PERSONAS key), or None.
    persona: Optional[str] = None
    review_reasons: list = field(default_factory=list)


# How many recent videos' music a new video avoids, while its theme has
# anything else. Three tracks a theme, so this mostly means "not the last one
# in this theme".
MUSIC_REPEAT_WINDOW = 5


def recently_played_music() -> list:
    """Music file names under the last few videos; [] if the database is unreachable."""
    try:
        from db import SessionLocal
        from repository import recent_music_tracks

        with SessionLocal() as session:
            return recent_music_tracks(session, MUSIC_REPEAT_WINDOW)
    except Exception as err:
        log(f"[!] Could not read recent music ({err}). Picking without it.", "warning")
        return []


def run_generation_pipeline(
    data: dict,
    is_cancelled: Callable[[], bool],
    on_log: Callable[[str, str], None],
) -> PipelineResult:
    def emit(message: str, level: str = "info") -> None:
        log(message, level)
        if on_log:
            on_log(message, level)

    def guard_cancelled() -> None:
        if is_cancelled and is_cancelled():
            raise PipelineCancelled("Video generation was cancelled.")

    # What this video's Claude calls cost, read back into the result below.
    writer.reset_spend()

    fmt = resolve_format(data.get("format"))
    paragraph_number = int(data.get("paragraphNumber", 1))
    # Length is the format's business, but a caller may ask for something else.
    target_words = int(data.get("targetWords") or 0) or None
    ai_model = data.get("aiModel")
    n_threads = data.get("threads")
    subtitles_position = data.get("subtitlesPosition")
    text_color = data.get("color")
    register = data.get("register")
    # Which arm of the opening-line experiment this job is in, chosen by the
    # autopilot. Absent for manual jobs, which get the unchanged prompt.
    opening_arm = data.get("openingArm")
    if opening_arm:
        emit(f"[+] Opening-line experiment: {opening_arm} arm.", "info")
    # The character telling this video, chosen by the autopilot; None for the
    # plain narrator. Shorts only: long form has no mascot or burned captions.
    character = personas.get(data.get("persona")) if fmt.burn_subtitles else None
    if character:
        emit(f"[+] Persona: {character.name}.", "info")
    anchor = (data.get("anchor") or "").strip()
    use_music = data.get("useMusic", False)
    automate_youtube_upload = data.get("automateYoutubeUpload", False)
    # Off unless INSTAGRAM_CROSSPOST says otherwise, and overridable per job so
    # the autopilot can later pick which videos are worth a Reel rather than
    # mirroring all four a day — Meta demotes accounts that post repetitive
    # content, and four near-identical uploads is what that looks like.
    crosspost_instagram = data.get(
        "crosspostInstagram",
        os.getenv("INSTAGRAM_CROSSPOST", "").strip().lower() in ("1", "true", "yes"),
    )
    job_id = str(data.get("jobId") or uuid4())

    emit("[Video to be generated]", "info")
    emit("   Subject: " + data["videoSubject"], "info")
    emit("   AI Model: " + str(ai_model), "info")
    emit(f"   Format: {fmt.name} ({fmt.width}x{fmt.height})", "info")
    emit(f"   Register: {register or 'explainer'}", "info")
    if anchor:
        emit(f"   Anchored to: {anchor[:110]}", "info")
    emit("   Custom Prompt: " + data["customPrompt"], "info")

    guard_cancelled()

    # An explicit choice from the request wins; otherwise the format decides,
    # so Shorts and long form do not share a narrator.
    voice = data.get("voice", "")
    if not voice:
        voice = fmt.voice
        emit(f'[!] No voice was selected. Using "{voice}"', "warning")
    voice_prefix = voice[:2]

    sources = []
    section_research = None
    # Verbatim facts from the best pages, filled in once the sources are known.
    # Read by section_research at call time, so long form gets them too.
    facts_block = ""
    # What the source judge is told the video is about. The event as well as
    # the topic line, because the search was for the event.
    judged_subject = data["videoSubject"] + (
        f"\n    The event it is about: {anchor}" if anchor else ""
    )

    def on_topic(found: list) -> list:
        # The writer judges; with no writer every source is kept, as before.
        return research.keep_relevant(found, judged_subject, writer.write)

    if research.is_configured():
        # Search the event, not the topic line. The topic deliberately omits
        # the date, so searching it alone returns whatever the words match —
        # a Kilby anniversary came back as a 2023 Stanford press release.
        sources = research.gather(
            [anchor or data["videoSubject"]], limit=fmt.research_results
        )

        def section_research(heading: str) -> str:
            """A brief for one section, so eight sections do not share one fact.

            Collected into `sources` as well, so the description cites what the
            script was actually written from.
            """
            found = on_topic(
                research.gather(
                    [f'{data["videoSubject"]} {heading}'], limit=fmt.research_results
                )
            )
            for source in found:
                if all(source.url != existing.url for existing in sources):
                    sources.append(source)
            section_brief = research.format_brief(found)
            if section_brief and facts_block:
                # The same facts in every section: figures_used stops any one
                # of them being repeated once a section has said it.
                return f"{section_brief}\n\n{facts_block}"
            return section_brief
        # A topic phrased colloquially matches chatter rather than reference
        # material: "mushrooms have built-in umbrellas" returned six social
        # results out of eight. The content words alone search better.
        keywords = " ".join(keywords_from_subject(data["videoSubject"]))

        def search_keywords() -> list:
            # Queries that name the phenomenon the way its explanations do;
            # the bare keywords only when the writer cannot offer any.
            queries = research.better_queries(judged_subject, writer.write) or [keywords]
            emit(
                "[!] Thin results; searching again for "
                + ", ".join(f'"{query}"' for query in queries) + ".",
                "warning",
            )
            return [
                found
                for found in research.gather(queries, limit=fmt.research_results)
                if all(found.url != existing.url for existing in sources)
            ]

        searched_keywords = False
        if len(sources) < research.MIN_USABLE_SOURCES and keywords:
            sources.extend(search_keywords())
            searched_keywords = True

        # Judged once the thin-results search has had its turn, so a topic that
        # needed the second search is judged on everything it found.
        sources = on_topic(sources)
        if len(sources) < research.MIN_USABLE_SOURCES and keywords and not searched_keywords:
            # Plenty of results, few on the subject: the droppings Short had
            # five, mostly about courtship in general.
            sources.extend(on_topic(search_keywords()))
        emit(f"[+] Research: {len(sources)} source(s) found.", "info")
        if len(sources) < research.MIN_USABLE_SOURCES:
            # Below this the brief is dropped and the script written from
            # nothing (below), so it is not written at all.
            raise NoSources(data["videoSubject"])

    brief = research.format_brief(sources)
    if len(sources) < research.MIN_USABLE_SOURCES:
        # Degrade honestly rather than let the model fill the gap. A vague but
        # truthful video beats a confident invented one.
        emit(
            f"[!] Only {len(sources)} usable source(s); writing without "
            "specifics rather than inventing them.",
            "warning",
        )
        brief = ""

    if brief:
        # The snippets are a sentence or two per page; the page's best fact is
        # usually elsewhere on it. Read the best pages in full, once ever.
        passages = knowledge.facts_for(
            sources,
            keywords_from_subject(anchor or data["videoSubject"]),
            subject=data["videoSubject"],
        )
        facts_block = knowledge.format_facts(passages)
        if facts_block:
            brief = f"{brief}\n\n{facts_block}"
            emit(
                f"[+] Knowledge: {len(passages)} verbatim fact(s) from the full pages.",
                "info",
            )

    # Filled in by write_creative with whoever ended up writing.
    script_model = ai_model or ""

    def note_model(name: str) -> None:
        nonlocal script_model
        script_model = name

    def paced(words: Optional[int]) -> Optional[int]:
        """A word count for the persona's delivery; unchanged for the narrator."""
        return int(words * character.pace) if (character and words) else words

    if fmt is LONG:
        script = generate_long_script(
            data["videoSubject"],
            target_words or fmt.target_words,
            ai_model,
            voice,
            data["customPrompt"],
            section_count=fmt.section_count,
            research=brief,
            section_research=section_research,
            register=register,
            report_model=note_model,
        )
    else:
        script = generate_script(
            data["videoSubject"],
            paragraph_number,
            ai_model,
            voice,
            data["customPrompt"],
            # A curio needs fewer words than an anniversary; a caller that
            # named its own count still gets that count.
            target_words=paced(target_words or target_words_for(register, fmt.target_words)),
            research=brief,
            register=register,
            lead_with_payoff=fmt.lead_with_payoff,
            anchor=anchor,
            max_words=paced(words_for_seconds(fmt.max_seconds)),
            report_model=note_model,
            opening_arm=opening_arm,
            persona_rules=character.rules if character else "",
        )

    script_fell_back = writer.is_configured() and script_model != writer.model_name()
    # Always False since the local model went (2026-10-12): a script is written
    # by a Claude model or not at all. Kept because the worker records it and
    # the autopilot holds a long video back on it.
    script_local = script_fell_back and writer.rank(script_model) == writer.LOCAL
    if script_fell_back:
        emit(
            f"[!] Script written by {script_model} rather than "
            f"{writer.model_name()}.",
            "warning",
        )

    if not script:
        raise RuntimeError(
            "Could not generate a script. Try a different model or prompt."
        )

    # Why this video should go up private for the owner to look at first. Each
    # check that can find something it cannot fix adds a line; any line holds
    # the upload back.
    review_reasons: list = []

    if fmt.lead_with_payoff and opening_variant_count():
        # Before the fact check, so a new first sentence is checked with the rest.
        script = strengthen_opening(script, data["videoSubject"], opening_arm, register)

    guard_cancelled()
    checked = fact_check.check_script(data["videoSubject"], script, brief, generate_response)
    if checked.script != script:
        emit("[+] Script corrected by the fact check:", "info")
        emit(checked.script, "info")
    script = checked.script
    for claim in checked.unresolved:
        review_reasons.append(f"fact check, {claim.verdict}: {claim.text}")
    if not checked.checked:
        # Not held: an outage at this step would otherwise hold every video.
        emit("[!] The script went out without a fact check.", "warning")

    # A search term per line, where the format asks for it; [] falls back to
    # terms for the whole video.
    beats = (
        shot_list.plan_beats(data["videoSubject"], script, generate_response)
        if fmt.shot_list
        else []
    )

    video_urls = []
    it = 15
    # A clip shorter than a shot cannot fill one, and the shortfall accumulates
    # across every such clip until the run needs one shot more than it has
    # footage for. Measured: seven of twenty clips came in under a twelve-second
    # cap and the video repeated itself once as a result.
    min_dur = int(fmt.max_clip_duration)

    # Every search run, in order, and which one each chosen clip came from.
    # Persisted by the worker: a Short about rain closed on a sea turtle, and
    # with the terms only in a container log there was no way to say why.
    searches: list = []
    clip_origin: dict = {}

    def search(term: str, search_pass: str, min_seconds: int) -> dict:
        guard_cancelled()
        found = search_for_stock_videos(
            term, os.getenv("PEXELS_API_KEY"), it, min_seconds
        )
        entry = {"term": term, "search_pass": search_pass, "urls": found}
        searches.append(entry)
        return entry

    # Which beat each clip was found for, by URL, and each beat's searches.
    beat_of: dict = {}
    beat_searches: list = []

    def take_for_beat(index: int, count: int, entries: Optional[list] = None) -> int:
        """Up to `count` clips no video slot has used, from one beat's searches.

        From all of them, or from `entries` alone.
        """
        taken = 0
        for entry in beat_searches[index] if entries is None else entries:
            for found_url in entry["urls"]:
                if taken >= count:
                    return taken
                if found_url not in clip_origin:
                    video_urls.append(found_url)
                    clip_origin[found_url] = entry
                    beat_of[found_url] = index
                    taken += 1
        return taken

    for index, beat in enumerate(beats):
        needed = shot_list.clips_wanted(
            beat, NARRATION_WORDS_PER_SECOND, fmt.max_clip_duration
        )
        entries = [search(beat.term, "beat", min_dur)]
        # One spare for the footage check to swap in; the backup only when
        # the term itself cannot supply it.
        if len(entries[0]["urls"]) <= needed and beat.backup:
            entries.append(search(beat.backup, shot_list.BACKUP_PASS, min_dur))
        beat_searches.append(entries)
        take_for_beat(index, needed)

    if beats and not video_urls:
        emit("[!] No footage for any line; choosing it for the whole video.", "warning")
        beats = []
        beat_of.clear()

    search_terms = (
        []
        if beats
        else get_search_terms(data["videoSubject"], fmt.search_term_count, script, ai_model)
    )
    found_per_term = [search(term, "script", min_dur) for term in search_terms]

    # Round-robin rather than taking a fixed share from each term and stopping:
    # search terms overlap and some return almost nothing, so a fixed share
    # leaves the video short of footage and it starts repeating itself.
    wanted = fmt.stock_video_count

    def collect(per_term: list, target: Optional[int] = None) -> None:
        target = wanted if target is None else target
        for depth in range(it):
            if len(video_urls) >= target:
                return
            for entry in per_term:
                if len(video_urls) >= target:
                    return
                found_urls = entry["urls"]
                if depth < len(found_urls) and found_urls[depth] not in video_urls:
                    video_urls.append(found_urls[depth])
                    clip_origin[found_urls[depth]] = entry

    if not beats:
        collect(found_per_term)

    if not beats and len(video_urls) < wanted:
        # A narrow subject starves the search, and what arrives instead is
        # whatever loosely matched one word of it — a mushroom video came back
        # with a cartoon orangutan because the term was "umbrella". Two things
        # widen the net before that happens: the subject's own content words,
        # and a shorter minimum clip. A three-second clip held a little longer
        # beats a clip about something else.
        emit(
            f"[!] {len(video_urls)} of {wanted} clips; widening the search.",
            "warning",
        )
        broader = [term for term in keywords_from_subject(data["videoSubject"], 4)]
        relaxed = max(MIN_FALLBACK_CLIP_SECONDS, min_dur // 2)
        collect([search(term, "subject", relaxed) for term in broader])
        if len(video_urls) < wanted:
            # Same terms, shorter clips: the original searches rejected these
            # only for being under the shot length.
            collect([search(term, "short-clips", relaxed) for term in search_terms])
        emit(f"[+] {len(video_urls)} clips after widening.", "info")

    if not video_urls:
        raise RuntimeError("No videos found to download.")

    video_paths = []
    url_for_path: dict = {}

    def download(urls: list) -> list:
        saved = []
        for video_url in urls:
            guard_cancelled()
            try:
                saved_video_path = save_video(video_url)
                saved.append(saved_video_path)
                url_for_path[saved_video_path] = video_url
            except Exception:
                emit(f"[-] Could not download video: {video_url}", "error")
        video_paths.extend(saved)
        return saved

    emit(f"[+] Downloading {len(video_urls)} videos...", "info")
    download(video_urls)
    emit("[+] Videos downloaded!", "success")

    ffmpeg_binary = os.getenv("FFMPEG_BINARY", "").strip() or "ffmpeg"
    # Measured before anything is chosen, so the footage check and the opening
    # both judge the frames each shot will actually show.
    footage = find_usable_footage(video_paths, fmt)
    openers = None
    # A line left without footage of its own, and a clip from elsewhere in the
    # video that was judged to fit it: beat index to path.
    borrowed: dict = {}
    # Clips of this video judged to fit a line, for the shot cap after the
    # narration: (line, paths to leave out) -> paths. None with the check off.
    fitting_clips: Optional[Callable[[str, set], list]] = None
    if footage_judge.is_enabled():
        # Where each clip's usable footage starts and how long it runs. Not
        # `windows`: that name holds the beats' timing later on, and check()
        # reads this one after it is set: on 2026-11-12 the shot cap called
        # check() then, and the web Short failed on a list indexed by a path.
        clip_windows = dict(footage)
        # Every verdict, so a line left without footage can say why.
        verdicts_seen: dict = {}

        def term_of(path: str) -> str:
            return clip_origin.get(url_for_path.get(path), {}).get("term", "")

        def line_of(path: str) -> str:
            index = beat_of.get(url_for_path.get(path))
            if index is None:
                return ""
            return shot_list.without_sign_off(
                beats[index].text, character.sign_off if character else ""
            )

        def check(paths: list, line: Optional[str] = None) -> dict:
            """Verdicts on `paths`, each judged against its own line or `line`."""
            guard_cancelled()
            frames = []
            for path in paths:
                start, seconds = clip_windows[path]
                jpeg = sample_frame(path, start + OPENING_SAMPLE_SECONDS, fmt, ffmpeg_binary)
                if not jpeg:
                    continue
                later = min(CHECK_LATER_SECONDS, seconds - OPENING_SAMPLE_SECONDS)
                frames.append(
                    footage_judge.Frame(
                        path,
                        jpeg,
                        term_of(path),
                        line_of(path) if line is None else line,
                        later=(
                            sample_frame(path, start + later, fmt, ffmpeg_binary) or b""
                            if later >= MIN_CHECK_LATER_SECONDS
                            else b""
                        ),
                    )
                )
            verdicts = footage_judge.judge(frames, data["videoSubject"], script)
            if line is None:
                verdicts_seen.update(verdicts)
            return verdicts

        def replace(rejected: list) -> dict:
            before = len(video_urls)
            if beats:
                # Each from the searches for the line it was meant to show,
                # the backup term's first.
                for path in rejected:
                    index = beat_of.get(url_for_path.get(path))
                    if index is None:
                        continue
                    backup = beats[index].backup
                    searched = any(
                        entry["search_pass"] == shot_list.BACKUP_PASS
                        for entry in beat_searches[index]
                    )
                    if backup and not searched:
                        beat_searches[index].append(
                            search(backup, shot_list.BACKUP_PASS, min_dur)
                        )
                    beat_searches[index] = shot_list.backup_first(beat_searches[index])
                    take_for_beat(index, 1)
            else:
                # From every search run so far, in the same round-robin,
                # taking results no clip has used yet.
                collect(searches, len(video_urls) + len(rejected))
            found = find_usable_footage(
                download(video_urls[before:]), fmt, keep_all_if_none=False
            )
            clip_windows.update(found)
            return found

        footage, openers = footage_judge.vet_footage(
            footage,
            check,
            replace,
            describe=lambda path: f'{os.path.basename(path)} ("{term_of(path)}")',
        )

        # A line whose terms found nothing that passed would be spoken over
        # the picture of the line before. Another term each, chosen knowing
        # why the clips were turned down, and the next results for the line's
        # own term; a line whose new clips fail too gets one more round, which
        # knows about those as well.
        for _ in range(shot_list.RESCUE_ROUNDS):
            shown = {beat_of.get(url_for_path.get(path)) for path in footage}
            empty = [index for index in range(len(beats)) if index not in shown]
            if not empty:
                break
            terms = shot_list.rescue_terms(
                data["videoSubject"],
                [
                    (
                        beats[index].text,
                        [entry["term"] for entry in beat_searches[index]],
                        [
                            verdict.problem or verdict.kind
                            for path, verdict in verdicts_seen.items()
                            if beat_of.get(url_for_path.get(path)) == index
                            and not verdict.keep
                        ],
                    )
                    for index in empty
                ],
                generate_response,
            )
            before = len(video_urls)
            for index, term in zip(empty, terms):
                own = [e for e in beat_searches[index] if e["search_pass"] == "beat"]
                if term:
                    fresh = search(term, shot_list.RESCUE_PASS, min_dur)
                    beat_searches[index].insert(0, fresh)
                    take_for_beat(index, shot_list.RESCUE_CLIPS, [fresh])
                take_for_beat(index, shot_list.RESCUE_DEEPER, own)
            found = find_usable_footage(
                download(video_urls[before:]), fmt, keep_all_if_none=False
            )
            clip_windows.update(found)
            if found:
                emit(
                    f"[+] Checking {len(found)} clip(s) for "
                    f"{len(empty)} line(s) without footage.",
                    "info",
                )
            verdicts = check(list(found)) if found else {}
            for path, window in found.items():
                verdict = verdicts.get(path)
                if verdict is not None:
                    footage_judge.log_verdict(
                        f'{os.path.basename(path)} ("{term_of(path)}")', verdict
                    )
                if verdict is None or verdict.keep:
                    footage[path] = window
                    if verdict is None or verdict.kind == footage_judge.FOOTAGE:
                        openers.add(path)

        # A line still without footage would hand its time to the clips either
        # side, and they were judged against their own lines, not this one: on
        # 2026-10-26 the horned lizard Short opened on a lizard that was not
        # one, chosen for "a lizard first aims", and the Blue Flame one held an
        # aerial of a salt pan for its last 18 s. So the video's own clips are
        # judged against the line, and one that fits plays under it too.
        def fits_line(line: str, leave_out: set) -> list:
            """The video's clips, other than `leave_out`, judged real footage for `line`."""
            candidates = [path for path in footage if path not in leave_out]
            verdicts = check(candidates, line) if candidates else {}
            return [
                path
                for path in candidates
                if verdicts.get(path) is not None
                and verdicts[path].keep
                and verdicts[path].kind == footage_judge.FOOTAGE
            ]

        fitting_clips = fits_line

        shown = {beat_of.get(url_for_path.get(path)) for path in footage}
        for index in [i for i in range(len(beats)) if i not in shown]:
            line = shot_list.without_sign_off(
                beats[index].text, character.sign_off if character else ""
            )
            if not line:
                continue
            choice = shot_list.borrow_for(
                index,
                fits_line(line, set()),
                lambda path: beat_of.get(url_for_path.get(path)),
                avoid={borrowed[index - 1]} if index - 1 in borrowed else (),
            )
            if choice:
                borrowed[index] = choice
                emit(
                    f"[+] Line {index + 1} has no footage of its own; showing "
                    f'{os.path.basename(choice)} ("{term_of(choice)}") under it too.',
                    "info",
                )

    emit("[+] Script generated!", "success")

    guard_cancelled()

    # One chunk per section needs AssemblyAI: the local subtitle fallback times
    # cues from each clip's length, and a whole paragraph in one clip would give
    # a single cue lasting a minute.
    by_section = fmt.narrate_by_section and bool(
        os.getenv("ASSEMBLY_AI_API_KEY", "").strip()
    )
    if fmt.narrate_by_section and not by_section:
        emit(
            "[!] ASSEMBLY_AI_API_KEY is not set, so narration falls back to one "
            "chunk per sentence to keep subtitle timing usable.",
            "warning",
        )

    plan = narration_plan(script, by_section)
    sentences = [chunk for section in plan for chunk in section]
    if not sentences:
        raise RuntimeError("The script produced nothing to narrate.")

    guard_cancelled()
    fallback_reasons: list = []
    audio_paths, provider = synthesize_sentences(
        sentences,
        make_path=lambda: str(TEMP_DIR / f"{uuid4()}.mp3"),
        tiktok_voice=voice,
        elevenlabs_voice_id=character.voice_id if character else fmt.elevenlabs_voice_id,
        elevenlabs_model=fmt.elevenlabs_model,
        on_log=emit,
        voice_settings=(
            {"stability": character.stability, "similarity_boost": 0.8, "use_speaker_boost": True}
            if character else None
        ),
        on_fallback=fallback_reasons.append,
    )
    # Whether the format wanted the paid voice and did not get it. Recorded
    # rather than only logged: running out of credits is otherwise discovered
    # by listening to a finished video.
    narration_fell_back = bool(fmt.elevenlabs_voice_id) and provider != ELEVENLABS
    emit(f"[+] Narrated with {provider}", "warning" if narration_fell_back else "info")

    # Silence between sections, so one thought lands before the next starts.
    spoken_paths = _with_section_pauses(plan, audio_paths, fmt.section_pause_seconds)
    if fmt.outro_seconds > 0:
        # The picture is clamped to the audio, so this is what stops the video
        # ending on the final syllable.
        spoken_paths.append(
            make_silence(fmt.outro_seconds, str(TEMP_DIR / f"{uuid4()}.mp3"))
        )

    paths = [AudioFileClip(path) for path in spoken_paths]

    final_audio = concatenate_audioclips(paths)
    tts_path = str(TEMP_DIR / f"{uuid4()}.mp3")
    try:
        final_audio.write_audiofile(tts_path)
    finally:
        final_audio.close()
        for audio_clip in paths:
            audio_clip.close()

    try:
        subtitles_path = generate_subtitles(
            audio_path=tts_path,
            sentences=sentences,
            audio_clips=paths,
            voice=voice_prefix,
            max_chars=fmt.subtitle_max_chars,
        )
    except Exception as err:
        emit(f"[-] Error generating subtitles: {err}", "error")
        subtitles_path = None

    if not subtitles_path:
        raise RuntimeError(
            "Could not generate subtitles. Check AssemblyAI key or local subtitle settings."
        )

    stock_clips: list = []

    def note_segments(segments: list) -> None:
        stock_clips.extend(footage_timeline(segments, url_for_path, clip_origin))

    temp_audio = AudioFileClip(tts_path)
    try:
        usable_paths = [path for path in video_paths if path in footage]
        starts = {path: start for path, (start, _) in footage.items()}
        if beats:
            by_beat = shot_list.beat_of_each(
                beats, usable_paths, lambda path: beat_of.get(url_for_path.get(path))
            )
            for index, path in borrowed.items():
                if path in footage and not by_beat[index]:
                    by_beat[index] = [path]
            # The strongest of the first line's clips opens the video; the
            # order elsewhere follows the narration.
            first = next((i for i, paths in enumerate(by_beat) if paths), None)
            if first is not None:
                by_beat[first] = promote_strongest_opening(
                    by_beat[first],
                    TEMP_DIR / f"{job_id}-openings",
                    ffmpeg_binary,
                    starts=starts,
                    eligible=openers,
                )
            windows = shot_list.beat_windows(
                beats,
                shot_list.narrated_sentences(script),
                personas.read_cues(subtitles_path),
                temp_audio.duration,
            )
            # No shot past MAX_HOLD_SECONDS while another clip of the video
            # fits the line: the time a beat takes over from empty lines is
            # known only now, from the narration.
            held = shot_list.held_lengths(windows, by_beat)
            for index, paths in enumerate(by_beat):
                more = shot_list.extra_clips_wanted(held[index], len(paths))
                if not more or fitting_clips is None:
                    continue
                line = shot_list.without_sign_off(
                    beats[index].text, character.sign_off if character else ""
                )
                neighbours = {index - 1, index + 1}
                extra = sorted(
                    fitting_clips(line, set(paths)) if line else [],
                    key=lambda path: beat_of.get(url_for_path.get(path)) in neighbours,
                )[:more]
                if extra:
                    emit(
                        f"[+] Line {index + 1} would hold {held[index] / len(paths):.1f}s "
                        "of one shot; adding "
                        + ", ".join(f'{os.path.basename(path)} ("{term_of(path)}")' for path in extra)
                        + ".",
                        "info",
                    )
                    by_beat[index] = list(paths) + extra
                else:
                    emit(
                        f"[!] Line {index + 1} holds {held[index] / len(paths):.1f}s of "
                        "one shot: no other clip of the video fits it.",
                        "warning",
                    )
            segments = shot_list.plan_segments(
                windows,
                [[(path, footage[path][1]) for path in paths] for paths in by_beat],
                fmt.max_clip_duration,
            )
            emit(
                "[+] Footage cut to the narration: "
                + ", ".join(
                    f'"{beat.term}"@{start:.1f}s'
                    for beat, (start, _), paths in zip(beats, windows, by_beat)
                    if paths
                ),
                "info",
            )
            combined_video_path = combine_videos(
                usable_paths, temp_audio.duration, n_threads or 2, fmt,
                on_segments=note_segments,
                footage=footage,
                segments=segments,
            )
        else:
            # One shot per clip only holds while each shot can be long enough.
            # Below this many clips the run needs more shots than it has
            # footage, and the video starts repeating itself part way through.
            least_clips = math.ceil(temp_audio.duration / fmt.max_clip_duration)
            if len(usable_paths) < least_clips:
                emit(
                    f"[!] Only {len(usable_paths)} clips for {temp_audio.duration:.0f}s; "
                    f"{least_clips} are needed to avoid repeating footage.",
                    "warning",
                )
            ordered_paths = promote_strongest_opening(
                usable_paths,
                TEMP_DIR / f"{job_id}-openings",
                ffmpeg_binary,
                starts=starts,
                eligible=openers,
            )
            combined_video_path = combine_videos(
                ordered_paths, temp_audio.duration, n_threads or 2, fmt,
                on_segments=note_segments,
                footage=footage,
            )
    finally:
        temp_audio.close()

    mascot_plan: list = []
    if character:
        # One pose per sentence, timed from the captions' own words.
        mascot_plan = personas.pose_plan(
            character, script, personas.read_cues(subtitles_path),
            probe_duration(tts_path), generate_response,
        )

    try:
        final_video_path = generate_video(
            combined_video_path,
            tts_path,
            subtitles_path,
            n_threads or 2,
            subtitles_position,
            # Same cream as the autopilot default: a video made from the
            # frontend with no colour chosen should still look like this
            # channel. See AUTOPILOT_COLOR in autopilot_config.py.
            text_color or "#F4EEE3",
            fmt,
            caption_style=character.caption_style if character else "plain",
            mascot=[(str(path), start, end) for path, start, end in mascot_plan],
        )
    except Exception as err:
        raise RuntimeError(
            f"Could not render final video. Check subtitle/font/ImageMagick setup. ({err})"
        ) from err

    title, description, keywords = generate_metadata(
        data["videoSubject"],
        script,
        ai_model,
        fmt.always_hashtags,
        fmt.metadata_label,
        # Where the first sentence is required to be the hook, it is also the
        # best title the video has.
        opening_title=fmt.lead_with_payoff,
    )

    title, description, metadata_problems = fact_check.check_metadata(
        script, title, description, generate_response
    )
    if metadata_problems:
        emit(f"[+] Metadata corrected: {'; '.join(metadata_problems)}", "info")

    description = research.append_sources(description, sources)

    emit("[+] Metadata for YouTube upload:", "info")
    emit("   Title:", "info")
    emit(f"   {title}", "info")
    emit("   Description:", "info")
    emit(f"   {description}", "info")
    emit("   Keywords:", "info")
    emit(f"  {', '.join(keywords)}", "info")

    final_output_path = str(PROJECT_ROOT / final_video_path)
    rendered_video_path = str(TEMP_DIR / final_video_path)

    guard_cancelled()

    music_track: Optional[str] = None
    music_theme: Optional[str] = None
    if use_music:
        music_theme = select_music_theme(data["videoSubject"], script, ai_model)
        song_path = choose_random_song(music_theme, avoid=recently_played_music())

        if not song_path:
            emit(
                "[-] Could not find songs in Songs/. Continuing without background music.",
                "warning",
            )
            use_music = False
        else:
            emit(
                f"[+] Music: {os.path.basename(song_path)} "
                f"(theme: {music_theme or 'not determined, using Songs/ fallback'})",
                "info",
            )

    if use_music:
        try:
            mix_background_music(rendered_video_path, song_path, final_output_path)
            music_track = os.path.basename(song_path)
            emit("[+] Music mixed, ducked under the voice, normalized.", "success")
        except Exception as err:
            # The render is already finished and usable. A failed music pass must
            # not discard a job that cost several minutes, so fall back to the
            # voice-only video instead of raising.
            detail = str(err)
            if isinstance(err, subprocess.CalledProcessError) and err.stderr:
                tail = err.stderr.strip().splitlines()
                if tail:
                    detail = tail[-1]
            emit(
                f"[!] Music mix failed ({detail}). Keeping the voice-only render.",
                "warning",
            )
            use_music = False

    if not use_music:
        # Still normalize: without this the video ships at whatever level the
        # TTS produced, which measured 4 dB under what YouTube normalizes to.
        try:
            normalize_audio(rendered_video_path, final_output_path)
        except Exception as err:
            emit(
                f"[!] Could not normalize loudness ({err}). Using the render as is.",
                "warning",
            )
            shutil.copy2(rendered_video_path, final_output_path)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    archived_path = f"{OUTPUT_DIR.name}/{job_id}.mp4"
    shutil.copy2(final_output_path, str(PROJECT_ROOT / archived_path))

    # A look at what will actually be published, captions and all. A major
    # problem holds the upload back like an unresolved fact.
    guard_cancelled()
    looked = video_review.review(
        final_output_path,
        script,
        probe_duration(final_output_path),
        TEMP_DIR / f"{job_id}-review",
        ffmpeg_binary,
        shots=[(shot["start_seconds"], shot["duration_seconds"]) for shot in stock_clips],
    )
    for problem in looked.major:
        review_reasons.append(f"video review: {problem.describe()}")

    emit(f"[+] Video generated: {final_video_path} (archived as {archived_path})", "success")

    thumbnail_path: Optional[str] = None
    if fmt.build_thumbnail:
        # Archived next to the video, not left in temp/: the worker wipes temp/
        # at the start of the next job, which would leave the artifact row
        # pointing at a deleted file within hours of the upload.
        archived_thumbnail = f"{OUTPUT_DIR.name}/{job_id}.jpg"
        try:
            build_thumbnail(
                str(PROJECT_ROOT / archived_path),
                title,
                str(PROJECT_ROOT / archived_thumbnail),
                duration=probe_duration(str(PROJECT_ROOT / archived_path)),
                work_dir=TEMP_DIR / "thumbnail",
                ffmpeg=os.getenv("FFMPEG_BINARY", "").strip() or "ffmpeg",
            )
        except Exception as err:
            # A missing thumbnail costs clicks; a failed job costs the video.
            emit(f"[!] Could not build a thumbnail ({err}).", "warning")
        else:
            thumbnail_path = archived_thumbnail

    configured_privacy, privacy_warning = resolve_privacy_status(
        os.getenv("YOUTUBE_PRIVACY_STATUS")
    )
    held = held_for_review(fmt, script_local) or bool(review_reasons)
    privacy_status = "private" if held else configured_privacy
    category_id = (os.getenv("YOUTUBE_CATEGORY_ID") or "28").strip() or "28"
    youtube_video_id: Optional[str] = None
    upload_error: Optional[str] = None
    instagram_media_id: Optional[str] = None

    if automate_youtube_upload:
        guard_cancelled()
        if privacy_warning:
            emit(f"[!] {privacy_warning}", "warning")
        if held and review_reasons:
            emit(
                "[!] Uploading as private for review: " + "; ".join(review_reasons),
                "warning",
            )
        elif held:
            emit(
                f"[!] Part of this script was written by {script_model}; uploading "
                "as private for review.",
                "warning",
            )
        emit(f"[+] Uploading to YouTube as {privacy_status}...", "info")
        try:
            youtube_video_id = upload_video(
                video_path=str(PROJECT_ROOT / archived_path),
                title=title,
                description=description,
                category=category_id,
                tags=keywords,
                privacy_status=privacy_status,
                language=resolve_language(voice),
            )
            emit(f"[+] Uploaded: https://youtu.be/{youtube_video_id}", "success")
            if thumbnail_path:
                try:
                    upload_thumbnail(
                        youtube_video_id, str(PROJECT_ROOT / thumbnail_path)
                    )
                    emit("[+] Thumbnail set.", "success")
                except Exception as err:
                    # Needs a phone-verified channel; the video is already live.
                    emit(f"[!] Thumbnail not set: {err}", "warning")
            if not fmt.burn_subtitles:
                try:
                    upload_captions(
                        youtube_video_id,
                        subtitles_path,
                        language=resolve_language(voice),
                    )
                    emit("[+] Caption track uploaded.", "success")
                except Exception as err:
                    # Needs the wider caption scope; a video without captions
                    # is worth far more than a failed job.
                    emit(f"[!] Captions not uploaded: {err}", "warning")
        except Exception as err:
            upload_error = str(err)
            emit(f"[!] YouTube upload skipped: {upload_error}", "warning")

    # Only after YouTube, and only when YouTube worked. The Reel is a
    # cross-post of a published video, not a second original, and a failure
    # here must never cost the job: by this point the video is already live.
    # Not for a video held back for review: a public Reel would publish what
    # the private upload is holding back.
    if crosspost_instagram and youtube_video_id and not held:
        guard_cancelled()
        emit("[+] Cross-posting to Instagram...", "info")
        try:
            instagram_media_id = upload_reel(
                video_path=str(PROJECT_ROOT / archived_path),
                title=title,
                description=description,
            )
            emit(f"[+] Instagram Reel published: {instagram_media_id}", "success")
        except Exception as err:
            emit(f"[!] Instagram cross-post skipped: {err}", "warning")

    spend = writer.spent()
    emit(f"[$] Claude calls for this video: ${spend:.2f}.", "info")

    return PipelineResult(
        script=script,
        ai_model=ai_model,
        script_model=script_model,
        script_fell_back=script_fell_back,
        script_local=script_local,
        sources=sources,
        search_terms=summarize_searches(searches, clip_origin, stock_clips),
        stock_clips=stock_clips,
        video_path=final_video_path,
        archived_path=archived_path,
        title=title,
        youtube_video_id=youtube_video_id,
        upload_error=upload_error,
        instagram_media_id=instagram_media_id,
        privacy_status=privacy_status,
        format_name=fmt.name,
        subtitles_path=subtitles_path,
        thumbnail_path=thumbnail_path,
        narration_provider=provider,
        narration_fell_back=narration_fell_back,
        narration_error=fallback_reasons[0] if fallback_reasons else None,
        music_track=music_track,
        music_theme=music_theme if music_track else None,
        claude_usd=spend,
        fact_check=checked.summary(),
        video_review=looked.summary(),
        persona=data.get("persona") if character else None,
        review_reasons=review_reasons,
    )
