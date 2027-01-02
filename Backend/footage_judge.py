"""A look at every stock clip before it goes into a video.

Stock search matches words, not pictures. On 2026-10-03 the tomato Short
opened on an AI-drawn pelican selling fish ("vegetable market stall"), and the
Neanderthal one on a cartoon dog with a bone ("ancient bone fragment"); both
were Pixabay clips typed "animation", and the opening is picked for contrast,
which cartoons have most of. The same videos showed a tennis court for
"supreme court building", a Halloween skull for "Neanderthal skull", and the
Sputnik one an American rocket. No search term could have avoided those; only
looking at the picture can.

So frames of each clip — the one the viewer sees first, cropped as it will be
shown, and one a few seconds later — go to a Claude model with the subject,
the narration and the term that found it. A cartoon, or a clip that would mislead, is replaced by the
next search result. Realistic renders are kept but never open the video.

A clip chosen for one line of the narration is held to that line, and
loosely related is not enough: on 2026-10-13 a stylized microscope passed
under "thermal cameras were prohibitively expensive", and a skeleton in a
classroom under the 1985 date. A line left with nothing that passes gets one
more search term (shot_list.rescue_terms) rather than a picture that misleads.
Nudity and blood are never shown: on 2026-10-18 the shower curtain Short
showed a bather's bare back, and on 10-19 the paper cut Short a bloody wound.

But near enough is not the same as a detail: on 2026-10-14 a stainless pan was
turned down three times under a line about non-stick ones, and a blue tit
under great tits, neither of which a viewer would have minded. The same kind
of everyday thing passes. A named one does not: on 2026-10-20 to 10-23 an
iguana and a chameleon stood in for horned lizards, an SUV for the Blue Flame
rocket car, and convex mirrors for a concave spoon; on 11-12 fire salamanders
and an axolotl for the Iberian ribbed newt, and on 11-11 a stock model in a lab
coat for the engineer Patricia Yang. A related species is the wrong one, and a
stand-in for a real person is taken for them.

One frame was not enough either: the wet T-shirt Short of 2026-10-14 opened on
an empty glass under an espresso machine, judged at half a second in, and the
coffee pouring for the next four seconds was never seen. So a second frame, a
few seconds in, goes with the first.

Optional by construction, like writer.py: with no ANTHROPIC_API_KEY, with
FOOTAGE_MODEL=off, or on any failure, every clip is used as before.
"""

import base64
import io
import json
import os
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from logstream import log
import writer

# A frame is a judgement any current model makes well; Sonnet costs half of
# Opus and answers faster. About a cent for a Short's ten frames.
DEFAULT_MODEL = "claude-sonnet-5-5"
OFF = "off"
# Telling a cartoon from a film needs no deliberation.
EFFORT = "low"
# Thinking counts against it, so it is sized for that and not for the reply.
MAX_TOKENS = 8000
REQUEST_TIMEOUT_SECONDS = 90
# Frames per request. A long video's forty clips go in two requests rather
# than one, keeping each well inside the API's image limits.
BATCH_SIZE = 20
# How many times rejected clips are replaced by the next search results.
# The second round is for replacements that turn out no better.
REPLACEMENT_ROUNDS = 2
# Mean luminance, of 255, below which a frame shows nothing a viewer can make
# out. Night footage that reads, such as an opossum under a spotlight, is
# brighter than this.
DARK_LEVEL = 30
# Of the narration, enough to know the story; a long video's script is
# thousands of words, and the subject line carries most of it anyway.
NARRATION_CHARS = 1500

FOOTAGE = "footage"
RENDER = "render"
CARTOON = "cartoon"
KINDS = (FOOTAGE, RENDER, CARTOON)

PROMPT = """\
You are checking stock footage for a short factual video before it is cut
together. Each clip comes as the first frame the viewer will see and, mostly,
a second frame from a few seconds later, cropped as they will be shown, with
the stock search term that found it. Judge the clip by both frames: it fits
only if what the viewer sees in either would.

Video subject: {subject}

Narration:
{narration}

For each clip, decide:
- kind: "footage" for real camera footage; "render" for a realistic 3D render
  or animation (the Earth from space, molecules, a DNA helix); "cartoon" for a
  cartoon, a drawing, a mascot, or an AI-generated character or scene.
- fits: whether a viewer would accept it as illustrating this video. Stock
  footage is always approximate, so generic footage that suits the topic or
  the search term fits: a market for trade, clouds for the atmosphere, a lab
  for research. It does not fit when it would mislead or jar: it shows
  something else that merely shares a word with the search term (a tennis
  court for "supreme court"); it contradicts the story (another country's
  flag or landmarks, a modern rocket or building standing in for a historical
  one the narration names); it is horror or Halloween imagery in a story that
  is neither; it shows nudity or a bloody wound, which a general audience
  should not be shown whatever the story; it shows a private person's details,
  such as the patient's name on a scan, a chart or a prescription, or a name on
  an identity document, a bank card or a filled-in form, even small, sideways
  or for a moment (a scan with no lettering is fine, and so are brands, shop
  signs, book covers, public figures' names and historical documents); or there
  is nothing to see (blank, blurred, too dark to make out, a title card, a
  green or blue screen, or a chroma-key plate with tracking markers).
  When a clip comes with the line it plays under, judge it against that line
  too: it does not fit when it shows something the line would contradict, or
  something a viewer would not connect with what is being said. Near enough
  is not enough here: if the viewer would have to guess how the picture
  relates to the words, it does not fit. Nor does a stylized graphic, or a
  render of something else, under a line about a real object, person or
  place. But a picture of the same kind of everyday thing counts as showing
  it, even when it differs in a detail a viewer would not notice or mind: a
  stainless pan under a line about non-stick pans, any shirt for a shirt,
  any kettle for a kettle. It must be the same thing, though, with the same
  use, and not one that only looks like it: a TV remote is not a car key fob,
  a thermostat dial is not a kitchen timer. That allowance is for ordinary
  things, not named ones. When the line or the subject names a particular species, breed,
  model, building or person, only that one fits, and a related one is the
  wrong one however alike they look: a fire salamander or an axolotl under
  a line about the Iberian ribbed newt, an iguana or a chameleon under a
  line about horned lizards, a vintage road car or a modern SUV for a
  record-breaking rocket car. Under a line that names a real person, a stock
  actor or anyone else a viewer could take for them does not fit (a model in
  a lab coat as "Patricia Yang"); their work, their place or their object
  can. Nor does a picture that shows the opposite of what the line explains,
  such as a convex mirror, which shows an upright image, under a line about
  a concave one turning the image upside down.
- shows: a few words on what the frames show.
- problem: a few words naming what is wrong, or "" when it fits.

{listing}"""

SCHEMA = {
    "type": "object",
    "properties": {
        "clips": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "clip": {"type": "integer"},
                    "kind": {"type": "string", "enum": list(KINDS)},
                    "fits": {"type": "boolean"},
                    "shows": {"type": "string"},
                    "problem": {"type": "string"},
                },
                "required": ["clip", "kind", "fits", "shows", "problem"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["clips"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class Frame:
    """One clip as the judge sees it."""

    path: str
    jpeg: bytes
    term: str
    # The narration it plays under, when footage is chosen line by line.
    line: str = ""
    # A frame from a few seconds in, or b"" when the clip has none to give.
    later: bytes = b""


@dataclass(frozen=True)
class Verdict:
    kind: str
    fits: bool
    problem: str
    # What the model saw, so a clip that passed can be looked into too.
    shows: str = ""

    @property
    def keep(self) -> bool:
        return self.fits and self.kind != CARTOON


def model_name() -> str:
    return os.getenv("FOOTAGE_MODEL", "").strip() or DEFAULT_MODEL


def is_enabled() -> bool:
    return writer.is_configured() and model_name().lower() != OFF


def _client():
    import anthropic

    return anthropic.Anthropic(
        api_key=writer.api_key(), timeout=REQUEST_TIMEOUT_SECONDS, max_retries=2
    )


def _ask(frames: Sequence[Frame], subject: str, narration: str) -> Dict[str, Verdict]:
    """Verdicts for one batch, keyed by path. Raises on any failure."""
    listing = "\n".join(
        f"Clip {number}: found by \"{frame.term}\""
        + (f", plays while the narrator says: \"{frame.line}\"" if frame.line else "")
        for number, frame in enumerate(frames, 1)
    )
    content: List[dict] = [
        {
            "type": "text",
            "text": PROMPT.format(
                subject=subject.strip(),
                narration=narration.strip()[:NARRATION_CHARS],
                listing=listing,
            ),
        }
    ]
    for number, frame in enumerate(frames, 1):
        content.append({"type": "text", "text": f"Clip {number}:"})
        for jpeg in (frame.jpeg, frame.later):
            if jpeg:
                content.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": base64.standard_b64encode(jpeg).decode("ascii"),
                        },
                    }
                )
    response = _client().messages.create(
        model=model_name(),
        max_tokens=MAX_TOKENS,
        messages=[{"role": "user", "content": content}],
        output_config={
            "effort": EFFORT,
            "format": {"type": "json_schema", "schema": SCHEMA},
        },
    )
    writer.record_usage(
        getattr(response, "model", None) or model_name(),
        getattr(response, "usage", None),
        "the footage check",
    )
    if getattr(response, "stop_reason", None) == "refusal":
        raise RuntimeError("the model declined")
    text = next(block.text for block in response.content if block.type == "text")
    verdicts: Dict[str, Verdict] = {}
    for item in json.loads(text)["clips"]:
        number = item["clip"]
        if 1 <= number <= len(frames):
            verdicts[frames[number - 1].path] = Verdict(
                kind=item["kind"],
                fits=bool(item["fits"]),
                problem=item["problem"].strip(),
                shows=str(item.get("shows") or "").strip(),
            )
    return verdicts


AVAILABLE_PROMPT = """\
These are thumbnails of the first stock-footage results for "{thing}". A short
factual video would need real camera footage of {thing} itself. Does at least
one thumbnail show it: that very species, model, building or object, not a
related or look-alike one, and not a cartoon, drawing or render?"""

AVAILABLE_SCHEMA = {
    "type": "object",
    "properties": {"found": {"type": "boolean"}},
    "required": ["found"],
    "additionalProperties": False,
}


def shows_thing(jpegs: Sequence[bytes], thing: str) -> Optional[bool]:
    """Whether any of the stock thumbnails shows `thing`; None if it cannot tell.

    Asked before a topic is chosen, so the channel does not make a video about
    an animal no library has: the Iberian ribbed newt Short of 2026-11-12 had
    fire salamanders and an axolotl instead, and was held. Never raises.
    """
    if not jpegs or not thing.strip() or not is_enabled():
        return None
    content: List[dict] = [{"type": "text", "text": AVAILABLE_PROMPT.format(thing=thing.strip())}]
    for jpeg in jpegs:
        content.append({
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/jpeg",
                "data": base64.standard_b64encode(jpeg).decode("ascii"),
            },
        })
    try:
        response = _client().messages.create(
            model=model_name(),
            max_tokens=MAX_TOKENS,
            messages=[{"role": "user", "content": content}],
            output_config={
                "effort": EFFORT,
                "format": {"type": "json_schema", "schema": AVAILABLE_SCHEMA},
            },
        )
        writer.record_usage(
            getattr(response, "model", None) or model_name(),
            getattr(response, "usage", None),
            "the stock footage look-up",
        )
        if getattr(response, "stop_reason", None) == "refusal":
            return None
        text = next(block.text for block in response.content if block.type == "text")
        return bool(json.loads(text)["found"])
    except Exception as err:
        log(f"[!] Could not check stock footage of '{thing}' ({writer.scrub(str(err))}).", "warning")
        return None


def brightness(jpeg: bytes) -> Optional[float]:
    """A frame's mean luminance, 0 to 255, or None if it cannot be read."""
    try:
        from PIL import Image, ImageStat

        with Image.open(io.BytesIO(jpeg)) as image:
            return float(ImageStat.Stat(image.convert("L")).mean[0])
    except Exception:
        return None


def too_dark(frame: Frame) -> bool:
    """Whether every frame taken of a clip is too dark to make anything out.

    The black check looks for black; a dim kitchen is not black, and nor was
    the bread Short's empty tabletop of 2026-11-03 (mean 18 of 255) or the
    pasta Short's pot handle (12). Both passed the model too. Both frames must
    be dark, so a clip that fades up is still judged.
    """
    levels = [brightness(jpeg) for jpeg in (frame.jpeg, frame.later) if jpeg]
    return bool(levels) and all(level is not None and level < DARK_LEVEL for level in levels)


def judge(frames: Sequence[Frame], subject: str, narration: str) -> Dict[str, Verdict]:
    """A verdict per clip, keyed by path. Never raises.

    A clip missing from the result was not judged and is used as it is: a
    batch that fails costs its clips their check, not the video its footage.
    A clip too dark to see is turned down without asking.
    """
    if not frames or not is_enabled():
        return {}
    verdicts: Dict[str, Verdict] = {}
    visible = []
    for frame in frames:
        if too_dark(frame):
            verdicts[frame.path] = Verdict(FOOTAGE, False, "too dark to make out", "a near-black frame")
        else:
            visible.append(frame)
    frames = visible
    for start in range(0, len(frames), BATCH_SIZE):
        batch = list(frames[start : start + BATCH_SIZE])
        try:
            verdicts.update(_ask(batch, subject, narration))
        except Exception as err:
            log(
                f"[!] Could not check {len(batch)} clip(s) ({writer.scrub(str(err))}); "
                "using them unchecked.",
                "warning",
            )
    return verdicts


Footage = Dict[str, Tuple[float, float]]


def log_verdict(clip: str, verdict: Verdict) -> None:
    """One line per judged clip, the ones kept too, with what the model saw."""
    seen = f" ({verdict.shows})" if verdict.shows else ""
    if verdict.keep:
        log(f"[+] Using {clip}: {verdict.kind}{seen}.", "info")
    else:
        log(
            f"[!] Not using {clip}: {verdict.kind}"
            + (f", {verdict.problem}" if verdict.problem else "")
            + f"{seen}.",
            "warning",
        )


def vet_footage(
    footage: Footage,
    check: Callable[[List[str]], Dict[str, Verdict]],
    replace: Callable[[int], Footage],
    describe: Callable[[str], str] = lambda path: path,
    rounds: int = REPLACEMENT_ROUNDS,
) -> Tuple[Footage, Set[str]]:
    """The footage to use, and which of it may open the video.

    `footage` is find_usable_footage's map of path to (start, seconds).
    `check` judges paths (judge, with the frames taken); `replace` is given
    the rejected paths, fetches a clip for each where it can, and returns
    their footage, possibly fewer or none. Clips
    the check rejects are dropped and replaced, for up to `rounds` rounds.

    Openers are the clips judged real footage. Clips nobody judged count as
    openers too, so a check that never ran changes nothing. If every clip is
    rejected and nothing replaces them, they are all used after all: a video
    with poor footage beats no video.
    """
    kept: Footage = {}
    openers: Set[str] = set()
    rejected: Footage = {}
    pending = dict(footage)
    for round_number in range(rounds + 1):
        verdicts = check(list(pending)) if pending else {}
        dropped: List[str] = []
        for path, window in pending.items():
            verdict = verdicts.get(path)
            if verdict is not None:
                log_verdict(describe(path), verdict)
            if verdict is None or verdict.keep:
                kept[path] = window
                if verdict is None or verdict.kind == FOOTAGE:
                    openers.add(path)
                continue
            dropped.append(path)
            rejected[path] = window
        if not dropped or round_number == rounds:
            break
        pending = replace(dropped)
        if not pending:
            break
        log(f"[+] Checking {len(pending)} replacement clip(s).", "info")

    if not kept:
        log("[!] The footage check rejected every clip; using them anyway.", "warning")
        return dict(rejected), set(rejected)
    return kept, openers
