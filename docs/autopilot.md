# Autopilot

`Backend/autopilot.py` runs next to the API and the worker. Every minute it:

1. Checks topics whose job finished: `completed` marks the topic `done`, `failed` or `cancelled` marks it `failed`, and sends a Telegram message; and warns once when a job has been queued or running for more than 3 hours. A published video is followed by a second message: a ready-to-paste community post, captioned onto a still from the video (see [Community posts](#community-posts)).
2. Decides whether to queue a new job (see below) using a manually added topic first, otherwise a topic invented by Claude for `AUTOPILOT_NICHE`.
3. Once a day pulls settled performance numbers for every published video into `video_metrics`.
4. Each morning records every published video's current view, like and comment counts, and reports the day's movement to Telegram.
5. Each Monday sends a retention digest built from the settled Analytics numbers.
6. Once an hour deletes `output/*.mp4` and `output/*.jpg` older than `OUTPUT_RETENTION_DAYS`.

Run locally:

```bash
uv run python Backend/autopilot.py
```

The worker must be running as well; the autopilot only queues jobs.

## When a job is created

All of these must hold:

- `AUTOPILOT_ENABLED=true`;
- local time (`TZ`) is inside `AUTOPILOT_WINDOW`;
- fewer than `AUTOPILOT_VIDEOS_PER_DAY` topics were used today;
- at least `window length / AUTOPILOT_VIDEOS_PER_DAY` has passed since the last topic was used (with the default `09:00-21:00` and 2 per day that is 6 hours);
- no job is `queued` or `running`, including jobs started from the UI.

Autopilot jobs are created with two attempts: a transient failure (TTS down, a Claude outage that outlasted the fallback) is retried once by the worker.

## Topics

Every subject ever used is stored in the `topics` table with a normalized form (lowercase, letters, digits and spaces). Exact duplicates are rejected, and every used subject (up to 2000) is passed to the model with an instruction not to repeat or paraphrase them. A pick that still shares most of its content words with a used subject (60 % of them with two shared, half with three or more) is a repeat: the autopilot logs `'<pick>' would repeat '<old>'`, takes the first of the model's other candidates that is not one, and asks again if none is. Until 2026-11-10 only the last 50 subjects were shown, and twenty of thirty-six topics in the fortnight before were videos the channel had already made. The channel's best Shorts are shown as the kind of topic to look for, never as topics to make again.

The model also names, as a stock search term, the one animal, person, object or place the chosen video cannot be shown without (`must_show`, empty for everyday things). Before the topic is accepted, the first eight Pexels and Pixabay thumbnails for that term go to `FOOTAGE_MODEL`, which says whether any shows that very thing rather than a look-alike. If none does, the autopilot logs `no stock footage of '<thing>'`, tells the model so, and asks again; on 2026-11-12 the Iberian ribbed newt Short was made with fire salamanders and an axolotl and had to be held. A check that cannot run (no keys, a failed request) lets the topic through. It costs about $0.002 a topic.

Add your own topics ahead of time:

```bash
curl -X POST http://localhost:8080/api/topics -H "Content-Type: application/json" \
  -d '{"subject": "Why octopuses have three hearts"}'
curl "http://localhost:8080/api/topics?status=planned&limit=50"
```

Responses: `201` with the topic, `409` if it already exists, `400` if the subject is empty.

## Telegram

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token into `TELEGRAM_BOT_TOKEN`.
2. Send any message to the bot, then open `https://api.telegram.org/bot<token>/getUpdates` and copy `message.chat.id` into `TELEGRAM_CHAT_ID`.

Messages:

- `Autopilot started. Niche: <niche>. <N>/day, window <window> <tz>.`
- `✅ <title>` + YouTube link (or `upload skipped: <reason>`) + job id
  - with `⚠️ narrated with tiktok — the paid voice was unavailable: <reason>` when ElevenLabs refused; every video after it will sound the same until that is fixed
  - with `⚠️ written by <model>` when the primary Claude model did not write the script
  - with `🔒 uploaded as PRIVATE for review` instead, for a long video the local model helped write: it went up private whatever `YOUTUBE_PRIVACY_STATUS` says, and stays that way until published by hand (see "The writer" in `docs/configuration.md`)
- `⚠️ The Anthropic credit balance has run out.` (or `Anthropic rejected the API key`) — sent by whichever process hit it, worker or autopilot, at most once every four hours each; scripts are written by the local model until it is fixed
- `❌ <subject>` + error + job id and attempts
- `⏭ <subject>` + `too few sources; skipped, another topic takes the slot` — the search found fewer than two sources on the subject, so no video was made and the slot is free again
- `⚠️ <subject> cancelled` + job id
- `⚠️ <subject>` + `job <id> queued for <N>h, worker may be stuck` — once per topic after 3 hours without a result
- one warning after 10 consecutive minutes without a usable topic from the model

If the token or chat id is empty, messages are printed to the log with a `[telegram disabled]` prefix.

## Pausing

Set `AUTOPILOT_ENABLED=false` and restart the autopilot process. Finished jobs are still reported. In Docker, see the pause command in `docs/docker.md`.

## Community posts

YouTube has no API for creating community posts, so after each upload the
autopilot sends one to Telegram to be pasted into Studio by hand.

For a text post the caption **is the post text and nothing else**. Telegram
copies a caption whole, so a heading or the video link would be pasted into
Studio along with it. The video link is in the preceding success message
instead.

Polls and quizzes are entered field by field, so their drafts do carry a first
line saying which they are, because as a list of options they look identical and
Studio treats them differently:

- **poll** — an opinion question: `POLL — opinion, no correct answer`. Options up
  to 65 characters.
- **quiz** — a question with one right answer, taken from the research notes:
  `QUIZ — select the ✅ answer as correct`. The correct answer is marked ✅ and
  the explanation for Studio's explanation field follows the options. Answers up
  to 80 characters, explanation up to 500. The answers are shuffled, since a
  model puts the right one first, and a quiz whose correct answer cannot be
  identified is sent as a plain question rather than with a guess. Quizzes are
  written by the stronger model where one is configured.

A still from the video rides along, because a community post with a picture
reaches further than one without. It is a plain frame — `pick_still`, not
`build_thumbnail` — since the post carries its own words and a title burned
into the image would only repeat them.

A post that cannot be written is logged and dropped. It never costs the
notification that the video is live, and there is no placeholder text: an
obviously generated post is worse than no post.

Posts of the `fact` and `quiz` kinds need the video's research notes, which are
stored from 2026-09-10 onward. Older videos get a question or a poll.

## Two clocks

The two sets of numbers come from different APIs with different freshness, and
conflating them is how you end up reading a fresh video as a failure.

**Counts — views, likes, comments — come from the Data API and are current.**
They are read once each morning, so every reading covers a whole finished day
rather than a partial one, and stored as one row per video per day. That makes
a curve: how fast a video picked up and whether it kept going.

**Retention comes from the Analytics API, which Google documents as running 48
to 72 hours behind.** A daily digest of it would mostly repeat itself, so the
digest is weekly, and it only ranks videos older than seven days — anything
younger has no settled data at all and reads as zero rather than as unknown.

Shorts are ranked on the **engaged share**: `engagedViews / views`, the share
of feed viewers who did not swipe away almost at once. Only Shorts with at least
300 views count, so the feed must actually have tested them. Long form is
ranked on average seconds watched. The first month is the reason for the
Shorts metric. Each Short got a test batch of about a thousand views on day
one and almost nothing after. Among the Shorts that got one, the engaged share
tracked views at Spearman 0.37, against 0.2 for the view percentage.
