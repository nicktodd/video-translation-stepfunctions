"""Creates the dubbed audio track and the subtitle files.

Each translated segment is spoken separately by Amazon Polly, measured, and
placed at the moment the original speaker said it, so the dub stays in step
with the picture.

If a segment takes longer to say than the time available:

1. A small overrun is fixed by asking Polly to speak a little faster.
2. A large overrun is sent back to be reworded more briefly (see the
   "shorten" mode of translate_subtitles). The state machine then runs this
   function again. Speech for unchanged segments is reused, not re-created.
3. If it is still too long after that, it is spoken at the fastest allowed
   speed and the following segments start slightly late rather than overlap.

A line that a reviewer corrected is never reworded; it skips step 2.

Polly's newer voices do not support the SSML "max-duration" feature the
original version of this project relied on, which is why the fitting is done
here instead.
"""
import concurrent.futures
import hashlib
import io
import json
import math
import os
import wave
from xml.sax.saxutils import escape

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

SAMPLE_RATE = 16000          # the highest rate Polly offers for raw (PCM) audio
BYTES_PER_SECOND = SAMPLE_RATE * 2   # 16-bit mono

# Fastest speech we accept, as a percentage of the voice's normal speed.
MAX_SPEED_PERCENT = int(os.environ.get("MAX_SPEED_PERCENT", "125"))
# How many times segments may be sent back for a shorter wording.
MAX_SHORTEN_ROUNDS = 2
# Silence kept between one segment's speech and the next.
GAP_SECONDS = 0.1
# A segment counts as "late" if it starts this long after it should.
LATE_SECONDS = 0.25
PARALLEL_REQUESTS = 4

_clients = {}


def _client(name):
    if name not in _clients:
        config = Config(retries={"max_attempts": 10, "mode": "adaptive"})
        _clients[name] = boto3.client(name, config=config)
    return _clients[name]


# ---------------------------------------------------------------------------
# Subtitles
# ---------------------------------------------------------------------------

def format_time(seconds):
    """73.045 -> '00:01:13,045' (SRT timestamp format)."""
    total_ms = round(seconds * 1000)
    hours, rest = divmod(total_ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, ms = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def to_srt(segments, field):
    blocks = []
    for index, segment in enumerate(segments, start=1):
        blocks.append(
            f"{index}\n{format_time(segment['start'])} --> {format_time(segment['end'])}\n"
            f"{segment[field]}\n"
        )
    return "\n".join(blocks)


# ---------------------------------------------------------------------------
# Speech
# ---------------------------------------------------------------------------

def duration(pcm):
    return len(pcm) / BYTES_PER_SECOND


def available_seconds(segments, index):
    """Time a segment's speech may take: until just before the next one starts."""
    start, end = segments[index]["start"], segments[index]["end"]
    if index + 1 < len(segments):
        return max(segments[index + 1]["start"] - start - GAP_SECONDS, end - start)
    return end - start + 1.0


def to_ssml(text, speed_percent):
    if speed_percent == 100:
        return f"<speak>{escape(text)}</speak>"
    return f"<speak><prosody rate='{speed_percent}%'>{escape(text)}</prosody></speak>"


class Speaker:
    """Speaks text with one Polly voice, keeping each result in S3 for reuse."""

    def __init__(self, bucket, cache_prefix, voice):
        self.bucket = bucket
        self.cache_prefix = cache_prefix
        self.voice = voice

    def _cache_key(self, text, speed_percent):
        identity = f"{self.voice['engine']}|{self.voice['voice_id']}|{speed_percent}|{text}"
        return f"{self.cache_prefix}{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:32]}.pcm"

    def speak(self, text, speed_percent=100):
        s3 = _client("s3")
        key = self._cache_key(text, speed_percent)
        try:
            return s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except ClientError as error:
            if error.response["Error"]["Code"] not in ("NoSuchKey", "AccessDenied", "404"):
                raise
        response = _client("polly").synthesize_speech(
            Engine=self.voice["engine"],
            VoiceId=self.voice["voice_id"],
            OutputFormat="pcm",
            SampleRate=str(SAMPLE_RATE),
            TextType="ssml",
            Text=to_ssml(text, speed_percent),
        )
        pcm = response["AudioStream"].read()
        s3.put_object(Bucket=self.bucket, Key=key, Body=pcm)
        return pcm


def choose_voice(bucket, cache_prefix, voices, sample_text):
    """Returns a Speaker for the first voice in the list this region offers."""
    last_error = None
    for voice in voices:
        speaker = Speaker(bucket, cache_prefix, voice)
        try:
            speaker.speak(sample_text)
            return speaker
        except ClientError as error:
            code = error.response["Error"]["Code"]
            if code in ("ThrottlingException", "ServiceFailureException"):
                raise
            print(f"Voice {voice['voice_id']} ({voice['engine']}) not usable here: {code}")
            last_error = error
    raise last_error or ValueError("No voices are configured for this language.")


def fit_segment(speaker, text, seconds_available, may_send_back):
    """Speaks one segment so that it fits its time slot if possible.

    Returns (pcm, speed_percent, overrun). overrun is None when the speech
    fits; otherwise it says how long the text takes at normal speed. When
    the text is to be sent back for rewording (may_send_back), no fast
    version is made, so pcm is None.
    """
    pcm = speaker.speak(text)
    spoken = duration(pcm)
    if spoken <= seconds_available:
        return pcm, 100, None

    # +2 leaves a little headroom: the speed-up Polly applies is approximate.
    needed_percent = math.ceil(spoken / seconds_available * 100) + 2
    if needed_percent <= MAX_SPEED_PERCENT:
        return speaker.speak(text, needed_percent), needed_percent, None

    overrun = {
        "spoken_seconds": round(spoken, 2),
        "available_seconds": round(seconds_available, 2),
    }
    if may_send_back:
        return None, MAX_SPEED_PERCENT, overrun
    return speaker.speak(text, MAX_SPEED_PERCENT), MAX_SPEED_PERCENT, overrun


def assemble(segments, clips):
    """Places each clip at its segment's start time. Returns (pcm, late_count).

    A clip never overlaps the previous one: if the previous speech is still
    going, the clip starts as soon as it ends.
    """
    track = bytearray()
    late = 0
    gap_bytes = int(GAP_SECONDS * SAMPLE_RATE) * 2
    earliest = 0
    for segment, clip in zip(segments, clips):
        if not clip:
            continue
        planned = int(segment["start"] * SAMPLE_RATE) * 2
        start = max(planned, earliest)
        if start - planned > LATE_SECONDS * BYTES_PER_SECOND:
            late += 1
        track.extend(bytes(start - len(track)))  # silence up to the start
        track.extend(clip)
        earliest = len(track) + gap_bytes
    return bytes(track), late


def to_wav(pcm):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------

def lambda_handler(event, context):
    job = event["job"]
    bucket = job["bucket"]
    s3 = _client("s3")
    attempt = (event.get("dub") or {}).get("attempt", 0) + 1

    data = json.loads(s3.get_object(Bucket=bucket, Key=job["segments_key"])["Body"].read())
    segments = data["segments"]
    spoken_segments = [s for s in segments if s["translated"].strip()]
    if not spoken_segments:
        raise ValueError("There is no translated text to speak.")

    # Rewording needs Claude, and we only ask a limited number of times.
    may_send_back = (
        data.get("translation_engine") == "claude" and attempt <= MAX_SHORTEN_ROUNDS
    )

    speaker = choose_voice(
        bucket, job["audio_cache_prefix"], job["voices"], spoken_segments[0]["translated"]
    )

    def fit(index):
        segment = segments[index]
        if not segment["translated"].strip():
            return None, 100, None
        # A line a person corrected is theirs to word: never reword it, only
        # speed it up, even if that means the next line starts a little late.
        send_back = may_send_back and not segment.get("reviewed")
        return fit_segment(
            speaker, segment["translated"], available_seconds(segments, index), send_back
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=PARALLEL_REQUESTS) as pool:
        results = list(pool.map(fit, range(len(segments))))

    # Segments to send back for rewording: too long, and no speech was made
    # for them (fit_segment only skips the speech when sending back is allowed).
    too_long = 0
    for segment, (pcm, speed_percent, overrun) in zip(segments, results):
        segment["speed_percent"] = speed_percent
        segment.pop("overrun", None)
        if overrun and pcm is None:
            segment["overrun"] = overrun
            too_long += 1

    summary = {
        "attempt": attempt,
        "voice_id": speaker.voice["voice_id"],
        "engine": speaker.voice["engine"],
        "segment_count": len(segments),
        "sped_up_count": sum(1 for _, speed, overrun in results if speed > 100 and not overrun),
        "shortened_count": sum(1 for s in segments if s.get("shortened")),
        "too_long_count": too_long,
        "late_count": 0,
    }

    def save_segments():
        s3.put_object(
            Bucket=bucket,
            Key=job["segments_key"],
            Body=json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"),
            ContentType="application/json; charset=utf-8",
        )

    if too_long:
        # Hand the long segments back for a shorter wording, then run again.
        save_segments()
        print(f"Attempt {attempt}: {too_long} segments too long; asking for shorter wording")
        return {**summary, "needs_shortening": True}

    track, late = assemble(segments, [pcm for pcm, _, _ in results])
    summary["late_count"] = late
    data["dub"] = summary
    save_segments()

    s3.put_object(Bucket=bucket, Key=job["audio_key"], Body=to_wav(track), ContentType="audio/wav")
    # Written last so the subtitles show exactly the words that are spoken.
    for key, field in (
        (job["original_subtitles_key"], "original"),
        (job["translated_subtitles_key"], "translated"),
    ):
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=to_srt(segments, field).encode("utf-8"),
            ContentType="application/x-subrip; charset=utf-8",
        )

    print(f"Dub created: {json.dumps(summary)}")
    return {**summary, "needs_shortening": False}
