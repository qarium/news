#!/usr/bin/env python3
"""Narrate an issue with Speechify and assemble its audio version.

Reads the per-section narration files (``NN-<section>.txt``: plain speakable text,
numbered in speaking order), synthesizes them chunk by chunk, inserts the jingle
between the sections, levels everything to the voice's loudness and lays an
optional music bed under the result.

The text is never rewritten: a section must already be plain text (the narration
editor writes it); markdown leftovers are refused, not repaired.

Standard library only. ffmpeg in PATH enables loudness alignment, the music bed and
any sample rate; without it the jingle must already share the speech rate.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

API_URL = "https://api.speechify.ai/v1/audio/speech"
API_SPOKEN_LIMIT = 2000
RETRY_STATUS = {429, 500, 502, 503, 504}

SECTIONS_DIR_NAME = "article-audio"
CACHE_DIR_NAME = ".cache"
OUTPUT_NAME = "news.mp3"
SECTION_GLOB = "[0-9][0-9]-*.txt"
ISSUE_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

RATE_KEYWORDS = ("x-slow", "slow", "medium", "default", "fast", "x-fast")
RATE_NEUTRAL = {"medium", "default", "100%"}  # the voice's own pace: no prosody wrapper
RATE_MULTIPLIER_RE = re.compile(r"^(\d+(?:\.\d+)?)x?$")  # the UI notation: 1.2x
BED_LEVEL_RE = re.compile(r"^-?\d+(?:\.\d+)?dB$")  # the bed's level under the voice
LOUDNESS_RE = re.compile(r'"input_i"\s*:\s*"(-?[\d.]+)"')
JINGLE_LEVEL_LU = 0.0  # jingles sit at the voice's own loudness, never above it
LIMITER_CEILING = 0.89  # about -1 dBFS: the summed mix never clips

PARAGRAPH_SPLIT_RE = re.compile(r"\n\s*\n")
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+")
CLAUSE_SPLIT_RE = re.compile(r"(?<=[,;:])\s+")
DIGIT_RE = re.compile(r"\d")
STRESS_MARK = "́"
# Masked words such as "п**дец" keep their asterisks: a marker must sit at a word edge.
MARKDOWN_LEFTOVERS = (
    ("heading", re.compile(r"^\s*#", re.MULTILINE)),
    ("table row", re.compile(r"^\s*\|", re.MULTILINE)),
    ("list marker", re.compile(r"^\s*(?:[-•▪]|\d+[.)])\s+\S", re.MULTILINE)),
    ("bold", re.compile(r"(?<![\w*])\*\*(?!\s)|(?<!\s)\*\*(?![\w*])")),
    ("italic", re.compile(r"(?<![\w*])\*(?!\s)[^*\n]+(?<!\s)\*(?![\w*])")),
    ("link", re.compile(r"\[[^\]]+\]\([^)]*\)")),
    ("code", re.compile(r"`")),
)
# Punctuation a narrator may be made to read aloud ("два дефиса, и ту и"): code is spoken
# by its meaning or its name, never by its spelling.
SPOKEN_SYNTAX_RE = re.compile(
    r"\b(?:дефис|слэш|бэкслэш|подч[её]рчивани|кавычк|скобк|зв[её]здочк|реш[её]тк"
    r"|точка с запятой)\w*",
    re.IGNORECASE,
)

BITRATES_V1_L3 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
BITRATES_V2_L3 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
SAMPLE_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


class SpeechifyError(Exception):
    """A condition the run cannot recover from; the message is shown to the user."""


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- models


@dataclass(frozen=True)
class Settings:
    """Everything that shapes the sound or the requests."""

    voice_id: str
    model: str
    language: str
    rate: str
    output_format: str
    retries: int
    timeout: int
    chunk_chars: int
    break_ms: int
    bed_level_db: float
    fade_in: float
    fade_out: float
    dry_run: bool
    allow_mixed_rates: bool


@dataclass(frozen=True)
class Paths:
    """Where the narration comes from and where the audio goes."""

    sections_dir: Path
    out: Path
    jingle: Path | None  # the sound between two sections; None = they follow each other
    music: Path | None

    @property
    def cache_dir(self) -> Path:
        return self.sections_dir / CACHE_DIR_NAME


@dataclass
class Section:
    """One narration file: a block of speech between two jingles."""

    path: Path
    paragraphs: list[str] = field(default_factory=list)
    digits: int = 0
    stress_marks: int = 0

    @property
    def label(self) -> str:
        return self.path.name


@dataclass(frozen=True)
class StreamInfo:
    """What the MPEG frames of a stream add up to."""

    frames: int = 0
    sample_rate: int = 0
    samples: int = 0
    clean: bool = True

    @property
    def duration(self) -> float:
        return self.samples / self.sample_rate if self.sample_rate else 0.0


@dataclass(frozen=True)
class Jingle:
    """The jingle inserted between two sections."""

    path: Path
    frames: bytes
    info: StreamInfo

    @property
    def name(self) -> str:
        return self.path.name


# ---------------------------------------------------------------- narration


def load_sections(sections_dir: Path) -> list[Section]:
    """Load the numbered narration files, refusing anything that is not speakable."""
    files = sorted(sections_dir.glob(SECTION_GLOB)) if sections_dir.is_dir() else []
    if not files:
        raise SpeechifyError(f"no {SECTION_GLOB} narration files in {sections_dir}")

    sections = []
    for path in files:
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            raise SpeechifyError(f"{path.name} is empty")

        for name, pattern in MARKDOWN_LEFTOVERS:
            match = pattern.search(text)
            if match:
                window = text[max(0, match.start() - 30) : match.end() + 30]
                raise SpeechifyError(
                    f"{path.name}: markdown leftover ({name}) near: "
                    f"…{window.replace(chr(10), ' ')}… — the narration must be plain text"
                )

        match = SPOKEN_SYNTAX_RE.search(text)
        if match:
            window = text[max(0, match.start() - 30) : match.end() + 30]
            raise SpeechifyError(
                f"{path.name}: code read by its spelling ({match.group(0).lower()}) near: "
                f"…{window.replace(chr(10), ' ')}… — say what it means, or its name the way "
                f"developers pronounce it; never the punctuation"
            )

        paragraphs = [re.sub(r"\s+", " ", p).strip() for p in PARAGRAPH_SPLIT_RE.split(text)]
        paragraphs = [p for p in paragraphs if p]
        sections.append(
            Section(
                path=path,
                paragraphs=paragraphs,
                digits=sum(len(DIGIT_RE.findall(p)) for p in paragraphs),
                stress_marks=text.count(STRESS_MARK),
            )
        )

    return sections


def chunk_section(section: Section, limit: int) -> list[str]:
    """Join the section's paragraphs into requests of at most `limit` spoken characters."""
    chunks: list[str] = []
    current = ""

    for paragraph in section.paragraphs:
        pieces = [paragraph] if len(paragraph) <= limit else split_long(paragraph, limit)
        for piece in pieces:
            if not current:
                current = piece
            elif len(current) + 1 + len(piece) <= limit:
                current = f"{current} {piece}"
            else:
                chunks.append(current)
                current = piece

    if current:
        chunks.append(current)

    return chunks


def split_long(paragraph: str, limit: int) -> list[str]:
    """Split an over-long paragraph at sentence, then clause, then word boundaries."""
    pieces: list[str] = []

    for sentence in SENTENCE_SPLIT_RE.split(paragraph):
        if len(sentence) <= limit:
            pieces.append(sentence)
            continue

        for clause in CLAUSE_SPLIT_RE.split(sentence):
            if len(clause) <= limit:
                pieces.append(clause)
                continue

            pieces.extend(split_by_words(clause, limit))

    return pieces


def split_by_words(text: str, limit: int) -> list[str]:
    pieces: list[str] = []
    current = ""

    for word in text.split(" "):
        if current and len(current) + 1 + len(word) > limit:
            pieces.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()

    if current:
        pieces.append(current)

    return pieces


# ---------------------------------------------------------------- Speechify


class SpeechifyClient:
    """Synthesizes text chunks and caches them by text and voice settings."""

    def __init__(self, api_key: str, settings: Settings, cache_dir: Path) -> None:
        self._api_key = api_key
        self._settings = settings
        self._cache_dir = cache_dir

    def synthesize(self, text: str, tail_break_ms: int) -> tuple[Path, int]:
        """Return (the cached MP3, billed characters); a cache hit bills nothing."""
        cache_path = self._cache_path(text, tail_break_ms)
        if cache_path.is_file():
            return cache_path, 0

        audio, billed = self._request(self._ssml(text, tail_break_ms))
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_bytes(audio)

        return cache_path, billed

    def _cache_path(self, text: str, tail_break_ms: int) -> Path:
        settings = self._settings
        key = [
            text,
            settings.voice_id,
            settings.model,
            settings.language,
            settings.rate,
            settings.output_format,
            tail_break_ms,
        ]
        digest = hashlib.sha1(json.dumps(key, ensure_ascii=False).encode("utf-8")).hexdigest()
        return self._cache_dir / f"{digest}.mp3"

    def _ssml(self, text: str, tail_break_ms: int) -> str:
        body = (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&apos;")
        )

        if tail_break_ms:
            body += f'<break time="{tail_break_ms}ms"/>'

        # One prosody per request: a change inside a sentence breaks the intonation.
        rate = self._settings.rate
        if rate in RATE_NEUTRAL:
            return f"<speak>{body}</speak>"

        return f'<speak><prosody rate="{rate}">{body}</prosody></speak>'

    def _request(self, ssml: str) -> tuple[bytes, int]:
        settings = self._settings
        payload = {
            "input": ssml,
            "voice_id": settings.voice_id,
            "model": settings.model,
            "language": settings.language,
            "output_format": settings.output_format,
        }
        request = urllib.request.Request(
            API_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )

        for attempt in range(1, settings.retries + 1):
            try:
                with urllib.request.urlopen(request, timeout=settings.timeout) as response:
                    data = json.loads(response.read().decode("utf-8"))

                return base64.b64decode(data["audio_data"]), int(
                    data.get("billable_characters_count") or 0
                )

            except urllib.error.HTTPError as error:
                body = error.read().decode("utf-8", "replace")[:400]
                if error.code not in RETRY_STATUS or attempt == settings.retries:
                    raise SpeechifyError(
                        f"Speechify request failed (HTTP {error.code}): {body}"
                    ) from error

                delay = retry_delay(
                    error.headers.get("Retry-After", "") if error.headers else "", attempt
                )
                log(
                    f"  HTTP {error.code}, retry {attempt}/{settings.retries - 1} in {delay:.0f}s"
                )

            except (urllib.error.URLError, TimeoutError, OSError) as error:
                if attempt == settings.retries:
                    raise SpeechifyError(f"Speechify request failed: {error}") from error

                delay = min(2**attempt, 30)
                log(
                    f"  network error ({error}), retry {attempt}/{settings.retries - 1} in {delay}s"
                )

            except (KeyError, ValueError) as error:
                raise SpeechifyError(f"unexpected Speechify response: {error}") from error

            time.sleep(delay)

        raise SpeechifyError("Speechify request failed after retries")


def retry_delay(retry_after: str, attempt: int) -> float:
    """Honor a numeric Retry-After; otherwise back off exponentially."""
    return float(retry_after) if retry_after.isdigit() else float(min(2**attempt, 30))


# ---------------------------------------------------------------- MPEG frames


def parse_frame(data: bytes, pos: int):
    """Return (length, sample_rate, samples) of the MPEG audio frame at pos, or None."""
    if pos + 4 > len(data) or data[pos] != 0xFF or (data[pos + 1] & 0xE0) != 0xE0:
        return None

    version_bits = (data[pos + 1] >> 3) & 0x3
    layer_bits = (data[pos + 1] >> 1) & 0x3
    if layer_bits != 1 or version_bits == 1:  # Layer III only
        return None

    bitrate_idx = (data[pos + 2] >> 4) & 0xF
    rate_idx = (data[pos + 2] >> 2) & 0x3
    padding = (data[pos + 2] >> 1) & 0x1
    if bitrate_idx in (0, 15) or rate_idx == 3:
        return None

    if version_bits == 3:
        bitrate = BITRATES_V1_L3[bitrate_idx] * 1000
        samples = 1152
    else:
        bitrate = BITRATES_V2_L3[bitrate_idx] * 1000
        samples = 576

    sample_rate = SAMPLE_RATES[version_bits][rate_idx]
    length = (144 if version_bits == 3 else 72) * bitrate // sample_rate + padding

    return length, sample_rate, samples


def strip_id3(data: bytes) -> bytes:
    if data[:3] == b"ID3" and len(data) >= 10:
        size = (
            ((data[6] & 0x7F) << 21)
            | ((data[7] & 0x7F) << 14)
            | ((data[8] & 0x7F) << 7)
            | (data[9] & 0x7F)
        )
        data = data[10 + size :]

    if len(data) >= 128 and data[-128:-125] == b"TAG":
        data = data[:-128]

    return data


def strip_info_frame(data: bytes) -> bytes:
    """Drop a leading Xing/Info header frame: it carries another stream's frame count."""
    frame = parse_frame(data, 0)
    if not frame:
        return data

    version_bits = (data[1] >> 3) & 0x3
    mono = ((data[3] >> 6) & 0x3) == 3
    side_info = (17 if mono else 32) if version_bits == 3 else (9 if mono else 17)
    marker = data[4 + side_info : 8 + side_info]

    return data[frame[0] :] if marker in (b"Xing", b"Info") else data


def stream_info(data: bytes) -> StreamInfo:
    """Walk the frames of a raw MPEG stream and sum them up."""
    frames = samples = sample_rate = pos = 0
    clean = True

    while pos + 4 <= len(data):
        frame = parse_frame(data, pos)
        if not frame:
            clean = False
            break

        length, rate, count = frame
        frames += 1
        sample_rate = sample_rate or rate
        samples += count
        pos += length

    clean = clean and pos == len(data)
    return StreamInfo(frames, sample_rate, samples, clean)


def to_mpeg_frames(audio: bytes, source: str) -> bytes:
    """Accept an MP3 with or without ID3/Xing headers; refuse anything else.

    Anything before the first frame (an ID3 tag with a bogus size, padding) is skipped:
    only the frames themselves may be stitched.
    """
    is_mpeg = audio[:3] == b"ID3" or (
        len(audio) > 2 and audio[0] == 0xFF and (audio[1] & 0xE0) == 0xE0
    )
    if not is_mpeg:
        raise SpeechifyError(
            f"{source}: the response is not MPEG audio (starts with {audio[:4]!r})"
        )

    offset = first_frame_offset(audio)
    if offset is None:
        raise SpeechifyError(f"{source}: no MPEG frames found")

    return strip_info_frame(audio[offset:])


def first_frame_offset(data: bytes) -> int | None:
    """Where the frames start: a valid header whose frame is followed by another one."""
    position = data.find(b"\xff")

    while position != -1:
        frame = parse_frame(data, position)
        if frame and position + frame[0] <= len(data):
            following = parse_frame(data, position + frame[0])
            if following or position + frame[0] == len(data):
                return position

        position = data.find(b"\xff", position + 1)

    return None


# ---------------------------------------------------------------- jingles


def load_jingle(path: Path) -> Jingle:
    """The jingle between two sections."""
    frames = to_mpeg_frames(path.read_bytes(), path.name)
    info = stream_info(frames)

    if not info.frames:
        raise SpeechifyError(f"jingle {path.name} is not a valid MP3 stream")
    if not info.clean:
        log(f"  warning: jingle {path.name} has bytes outside MPEG frames")

    return Jingle(path, frames, info)


def level_jingles(
    jingles: list[Jingle], voice_lufs: float, sample_rate: int, ffmpeg: str
) -> list[Jingle]:
    """Re-encode every jingle to the voice's loudness so a transition never jumps.

    Works for any jingle, whatever its level or sample rate; one with no measurable
    level is kept as is.
    """
    leveled = []

    for jingle in jingles:
        lufs = measure_loudness(ffmpeg, jingle.path)
        if lufs is None:
            log(f"  jingle {jingle.name}: no measurable level, kept as is")
            leveled.append(jingle)
            continue

        gain = round(voice_lufs + JINGLE_LEVEL_LU - lufs, 1)
        frames = to_mpeg_frames(
            run_ffmpeg(
                ffmpeg,
                "-i",
                str(jingle.path),
                "-map",
                "0:a",  # audio only: a cover art stream cannot go into a headerless pipe
                "-af",
                f"volume={gain}dB",
                "-ar",
                str(sample_rate),
                "-ac",
                "1",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "128k",
                # No metadata, no ID3: a tag written to a pipe carries a bogus size.
                "-map_metadata",
                "-1",
                "-write_id3v1",
                "0",
                "-id3v2_version",
                "0",
                "-f",
                "mp3",
                "pipe:1",
            ),
            jingle.name,
        )

        log(f"  jingle {jingle.name}: {lufs:.1f} LUFS, {gain:+.1f} dB -> the voice's level")
        leveled.append(Jingle(jingle.path, frames, stream_info(frames)))

    return leveled


# ---------------------------------------------------------------- ffmpeg


def run_ffmpeg(ffmpeg: str, *args: str) -> bytes:
    """Run ffmpeg quietly and return its stdout; a failure is a SpeechifyError."""
    result = subprocess.run(
        [ffmpeg, "-y", "-hide_banner", "-nostats", "-loglevel", "error", *args],
        capture_output=True,
        check=False,
    )

    if result.returncode != 0:
        raise SpeechifyError(f"ffmpeg failed: {result.stderr.decode('utf-8', 'replace')[:400]}")

    return result.stdout


def measure_loudness(ffmpeg: str, path: Path) -> float | None:
    """Integrated loudness (LUFS) of a file, from ffmpeg's loudnorm analysis pass.

    Returns None when the file has no measurable level (silence).
    """
    result = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostats",
            "-i",
            str(path),
            "-af",
            "loudnorm=print_format=json",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    if result.returncode != 0:
        raise SpeechifyError(f"cannot analyze {path}: {result.stderr[-400:]}")

    match = LOUDNESS_RE.search(result.stderr)
    if not match or match.group(1) in ("-inf", "inf", "nan"):
        return None

    return float(match.group(1))


def mix_bed(
    ffmpeg: str, speech: Path, music: Path, out: Path, settings: Settings, voice_lufs: float
) -> None:
    """Lay a looping music bed under the stitched speech at a constant level.

    The bed is loudness-aligned to the voice (bed_level_db under it) and stays there:
    no ducking, so nothing pumps with the rhythm of the speech. After the last word
    the music plays alone for `fade_out` seconds and fades to silence.
    """
    if not music.is_file():
        raise SpeechifyError(f"music track not found: {music}")

    bed_lufs = measure_loudness(ffmpeg, music)
    if voice_lufs is None or bed_lufs is None:
        raise SpeechifyError("cannot measure the loudness of the speech or the music track")

    gain_db = round(voice_lufs + settings.bed_level_db - bed_lufs, 1)

    speech_seconds = stream_info(to_mpeg_frames(speech.read_bytes(), speech.name)).duration
    total = speech_seconds + settings.fade_out
    fade_out_start = max(0.0, speech_seconds - 0.5)
    mono = "aresample=24000,aformat=sample_fmts=fltp:channel_layouts=mono"

    graph = (
        f"[1:a]{mono},volume={gain_db}dB,"
        f"afade=t=in:st=0:d={settings.fade_in},"
        f"afade=t=out:st={fade_out_start:.2f}:d={settings.fade_out + 0.5}[bed];"
        f"[0:a]{mono},apad=pad_dur={settings.fade_out}[voice];"
        "[voice][bed]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
        f"alimiter=limit={LIMITER_CEILING}:level=false[a]"
    )

    run_ffmpeg(
        ffmpeg,
        "-i",
        str(speech),
        "-stream_loop",
        "-1",
        "-i",
        str(music),
        "-filter_complex",
        graph,
        "-map",
        "[a]",
        "-t",
        f"{total:.3f}",
        "-ar",
        "24000",
        "-ac",
        "1",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "128k",
        str(out),
    )

    log(
        f"  music bed: {music.name} — voice {voice_lufs:.1f} LUFS, track {bed_lufs:.1f} LUFS, "
        f"gain {gain_db:+.1f} dB = {settings.bed_level_db:g} dB under the voice, constant "
        f"level; music tail after the last word: {settings.fade_out:g}s"
    )


# ---------------------------------------------------------------- assembly


def stitch(section_audios: list[list[bytes]], jingles: list[Jingle]) -> bytes:
    """Speech sections with a jingle between every two consecutive ones."""
    parts: list[bytes] = []

    for index, audios in enumerate(section_audios):
        if index and jingles:
            parts.append(jingles[(index - 1) % len(jingles)].frames)

        parts.extend(audios)

    return b"".join(parts)


def describe_layout(plan: list[tuple[Section, list[str]]], jingles: list[Jingle]) -> str:
    """The listening order: sections, repeated requests and the jingles between them."""
    items = []

    for index, (section, chunks) in enumerate(plan):
        if index and jingles:
            items.append(f"[{jingles[(index - 1) % len(jingles)].name}]")

        repeat = f" x{len(chunks)}" if len(chunks) > 1 else ""
        items.append(section.path.stem + repeat)

    return " → ".join(items)


# ---------------------------------------------------------------- run


def synthesize_sections(
    plan: list[tuple[Section, list[str]]],
    client: SpeechifyClient,
    settings: Settings,
    jingles: list[Jingle],
    ffmpeg: str | None,
) -> tuple[list[list[bytes]], int, int, int]:
    """Return (audio per section, billed characters, cache hits, speech sample rate)."""
    section_audios: list[list[bytes]] = []
    billed_total = cached_hits = speech_rate = request_no = 0

    for section, chunks in plan:
        audios: list[bytes] = []

        for index, chunk in enumerate(chunks):
            request_no += 1
            tail_break = settings.break_ms if index == len(chunks) - 1 else 0

            cache_path, billed = client.synthesize(chunk, tail_break)
            cached_hits += billed == 0
            label = "cached" if not billed else f"{len(chunk)} chars"
            log(f"  request {request_no}: {label}  [{section.label}]")
            billed_total += billed

            frames = to_mpeg_frames(cache_path.read_bytes(), f"request {request_no}")
            info = stream_info(frames)
            if not info.frames:
                raise SpeechifyError(
                    f"request {request_no}: the synthesized audio has no MPEG frames"
                )

            speech_rate = speech_rate or info.sample_rate
            audios.append(frames)

        section_audios.append(audios)

    if not ffmpeg:
        foreign = {jingle.info.sample_rate for jingle in jingles} - {speech_rate}
        if foreign and not settings.allow_mixed_rates:
            raise SpeechifyError(
                f"the jingle runs at {', '.join(map(str, foreign))} Hz but the speech is "
                f"{speech_rate} Hz; re-encode the jingle to {speech_rate} Hz, pass "
                f"--allow-mixed-rates or run where ffmpeg is available"
            )

    return section_audios, billed_total, cached_hits, speech_rate


def finalize(
    paths: Paths,
    settings: Settings,
    section_audios: list[list[bytes]],
    jingles: list[Jingle],
    speech_rate: int,
    ffmpeg: str | None,
) -> None:
    """Level the jingles to the bare speech, stitch, lay the bed and write the output."""
    speech_path = paths.out.with_name(f"{paths.out.stem}.speech.mp3")
    voice_lufs = None

    if ffmpeg:
        # The jingles and the bed take their level from the bare speech.
        speech_path.write_bytes(stitch(section_audios, []))
        voice_lufs = measure_loudness(ffmpeg, speech_path)
        if voice_lufs is None:
            raise SpeechifyError("the synthesized speech has no measurable level")

        log(f"  voice: {voice_lufs:.1f} LUFS")

        if jingles:
            jingles = level_jingles(jingles, voice_lufs, speech_rate, ffmpeg)

    try:
        if paths.music and ffmpeg:
            speech_path.write_bytes(stitch(section_audios, jingles))
            mix_bed(ffmpeg, speech_path, paths.music, paths.out, settings, voice_lufs)
        else:
            paths.out.write_bytes(stitch(section_audios, jingles))
    finally:
        speech_path.unlink(missing_ok=True)


def run(paths: Paths, settings: Settings) -> None:
    sections = load_sections(paths.sections_dir)
    plan = [(section, chunk_section(section, settings.chunk_chars)) for section in sections]
    spoken_chars = sum(len(chunk) for _, chunks in plan for chunk in chunks)

    log(
        f"sections: {paths.sections_dir} ({len(sections)} files); "
        f"requests: {sum(len(chunks) for _, chunks in plan)}; spoken chars: ~{spoken_chars}"
    )

    for section, chunks in plan:
        notes = []
        if section.digits:
            notes.append(f"{section.digits} digit(s) left")
        if section.stress_marks:
            notes.append(f"{section.stress_marks} stress mark(s)")

        sizes = ", ".join(str(len(chunk)) for chunk in chunks)
        suffix = f"  [{'; '.join(notes)}]" if notes else ""
        log(f"  {section.label}: {len(chunks)} chunk(s), {sizes} chars{suffix}")

    jingles = [load_jingle(paths.jingle)] if paths.jingle else []
    if jingles:
        log(f"jingle: {jingles[0].name} ({jingles[0].info.sample_rate} Hz)")
    else:
        log("jingle: none, the sections follow each other without a sound between them")

    ffmpeg = shutil.which("ffmpeg")
    if paths.music and not ffmpeg:
        raise SpeechifyError(
            "a music bed is configured but ffmpeg is not in PATH; install it in the image "
            "or clear audio.music in the profile"
        )

    layout = describe_layout(plan, jingles)
    log(f"layout: {layout}")
    if paths.music:
        log(f"music bed: {paths.music}, {settings.bed_level_db:g} dB under the voice")

    if settings.dry_run:
        if not ffmpeg:
            log("  no ffmpeg: jingles keep their own level and must share the speech rate")
        log("dry run: no requests sent")
        return

    client = SpeechifyClient(os.environ.get("SPEECHIFY_API_KEY", ""), settings, paths.cache_dir)
    section_audios, billed, cached, speech_rate = synthesize_sections(
        plan, client, settings, jingles, ffmpeg
    )

    paths.out.parent.mkdir(parents=True, exist_ok=True)
    finalize(paths, settings, section_audios, jingles, speech_rate, ffmpeg)

    info = stream_info(to_mpeg_frames(paths.out.read_bytes(), paths.out.name))
    inserted = max(0, len(section_audios) - 1) if jingles else 0
    minutes, seconds = divmod(round(info.duration), 60)
    print(
        f"audio: {paths.out}\n"
        f"duration: {minutes}:{seconds:02d} at {info.sample_rate} Hz, "
        f"{paths.out.stat().st_size / 1_000_000:.1f} MB\n"
        f"sections: {len(section_audios)}; requests: {sum(len(c) for _, c in plan)}"
        f"{f'; cached: {cached}' if cached else ''}; jingles inserted: {inserted}"
        f"{'; jingles leveled to the voice' if ffmpeg and jingles else ''}"
        f"{f'; music bed {paths.music.name} at {settings.bed_level_db:g} dB' if paths.music else ''}"
        f"; billed characters: {billed}\n"
        f"layout: {layout}"
    )


# ---------------------------------------------------------------- CLI


def normalize_rate(value: str) -> str:
    """Accept the UI multiplier (1.2x), a percentage (+20%) or an SSML keyword (fast)."""
    value = value.strip().lower()

    if value in RATE_KEYWORDS:
        return value

    if re.fullmatch(r"[+-]?\d+%", value) and -50 <= int(value[:-1]) <= 9900:
        return value

    multiplier = RATE_MULTIPLIER_RE.match(value)
    if multiplier:
        percent = round((float(multiplier.group(1)) - 1) * 100)
        if -50 <= percent <= 9900:
            return "medium" if percent == 0 else f"{percent:+d}%"

    raise SpeechifyError(
        f"--rate must be a multiplier like 1.2x (0.5x to 100x), a percentage like +20% "
        f"or one of {', '.join(RATE_KEYWORDS)}, got {value!r}"
    )


def parse_bed_level(value: str) -> float:
    """The bed's level under the voice, in dB: -12dB is 12 dB under it."""
    if BED_LEVEL_RE.match(value) and -60 <= float(value[:-2]) <= 0:
        return float(value[:-2])

    raise SpeechifyError(
        f"--music-volume must be 0dB to -60dB (the bed's level under the voice), got {value!r}"
    )


def resolve_issue(issue_dir: Path, date: str | None) -> Path:
    if date:
        folder = issue_dir / date
        if folder.is_dir():
            return folder

        raise SpeechifyError(f"issue folder not found: {folder}")

    dated = sorted(
        path
        for path in issue_dir.iterdir()
        if path.is_dir() and ISSUE_DATE_RE.fullmatch(path.name)
    )
    if not dated:
        raise SpeechifyError(f"no dated issue folders in {issue_dir}")

    return dated[-1]


def build_parser() -> argparse.ArgumentParser:
    env = os.environ.get
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )

    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--sections", type=Path, help="folder with NN-<section>.txt narration files"
    )
    source.add_argument(
        "--issue-dir", type=Path, help="artifacts/<slug>; the latest dated folder is used"
    )
    parser.add_argument(
        "--date", help="issue date (YYYY-MM-DD) inside --issue-dir; default: the latest"
    )

    parser.add_argument(
        "--out", type=Path, help="output MP3; default: news.mp3 next to the sections folder"
    )

    parser.add_argument("--voice-id", default=env("SPEECHIFY_VOICE_ID"))
    parser.add_argument("--model", default=env("SPEECHIFY_MODEL", "simba-3.5"))
    parser.add_argument("--language", default=env("SPEECHIFY_LANGUAGE", "ru-RU"))
    parser.add_argument(
        "--rate",
        default=env("SPEECHIFY_RATE", "1.0x"),
        help="speaking rate: a multiplier like 1.2x, a percentage like +20% or x-slow…x-fast",
    )
    parser.add_argument(
        "--output-format",
        default=env("SPEECHIFY_OUTPUT_FORMAT", "mp3_24000_128"),
        help="Speechify MP3 output; the frames are stitched as they come",
    )

    parser.add_argument(
        "--jingle",
        type=Path,
        default=env("SPEECHIFY_JINGLE") or None,
        help="jingle between the sections; a project-relative or absolute path",
    )
    parser.add_argument(
        "--music",
        type=Path,
        default=env("SPEECHIFY_MUSIC") or None,
        help="optional music bed; a project-relative path or an absolute one",
    )
    parser.add_argument(
        "--music-volume",
        default=env("SPEECHIFY_MUSIC_VOLUME", "-12dB"),
        help="bed level under the voice, in dB: -12dB is 12 dB under it",
    )
    parser.add_argument("--fade-in", type=float, default=1.5, help="bed fade-in, seconds")
    parser.add_argument(
        "--fade-out",
        type=float,
        default=3.0,
        help="music tail after the last word, fading to silence, seconds",
    )

    parser.add_argument(
        "--chunk-chars", type=int, default=1900, help="max spoken characters per request"
    )
    parser.add_argument(
        "--break-ms", type=int, default=400, help="pause appended to every section"
    )
    parser.add_argument("--retries", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=120)

    parser.add_argument(
        "--allow-mixed-rates",
        action="store_true",
        help="do not refuse a jingle with another sample rate (no ffmpeg only)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan and the layout, call nothing"
    )

    return parser


def resolve_asset(path: Path | None, what: str) -> Path | None:
    """A project-relative asset path made absolute and checked; None passes through."""
    if path is None:
        return None

    if not path.is_absolute():
        path = PROJECT_ROOT / path

    if not path.is_file():
        raise SpeechifyError(f"{what} not found: {path}")

    return path


def parse_args(argv: list[str] | None = None) -> tuple[Paths, Settings]:
    args = build_parser().parse_args(argv)
    rate = normalize_rate(args.rate)
    bed_level_db = parse_bed_level(args.music_volume)

    if not args.output_format.startswith("mp3_"):
        raise SpeechifyError(
            f"--output-format must be mp3_* for frame stitching, got {args.output_format}"
        )
    if not 1 <= args.chunk_chars <= API_SPOKEN_LIMIT:
        raise SpeechifyError(f"--chunk-chars must be between 1 and {API_SPOKEN_LIMIT}")

    if args.issue_dir:
        folder = resolve_issue(args.issue_dir, args.date)
        sections_dir = folder / SECTIONS_DIR_NAME
    else:
        sections_dir = args.sections

    jingle = resolve_asset(args.jingle, "jingle")
    music = resolve_asset(args.music, "music track")

    if not args.dry_run:
        if not os.environ.get("SPEECHIFY_API_KEY", "").strip():
            raise SpeechifyError("SPEECHIFY_API_KEY is not set")
        if not args.voice_id:
            raise SpeechifyError(
                "voice id is not set: pass --voice-id or SPEECHIFY_VOICE_ID (audio.voice_id)"
            )

    paths = Paths(
        sections_dir=sections_dir,
        out=args.out or sections_dir.parent / OUTPUT_NAME,
        jingle=jingle,
        music=music,
    )

    settings = Settings(
        voice_id=args.voice_id or "",
        model=args.model,
        language=args.language,
        rate=rate,
        output_format=args.output_format,
        retries=args.retries,
        timeout=args.timeout,
        chunk_chars=args.chunk_chars,
        break_ms=args.break_ms,
        bed_level_db=bed_level_db,
        fade_in=args.fade_in,
        fade_out=args.fade_out,
        dry_run=args.dry_run,
        allow_mixed_rates=args.allow_mixed_rates,
    )

    return paths, settings


def main(argv: list[str] | None = None) -> int:
    try:
        paths, settings = parse_args(argv)
        run(paths, settings)
    except SpeechifyError as error:
        log(f"ERROR: {error}")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
