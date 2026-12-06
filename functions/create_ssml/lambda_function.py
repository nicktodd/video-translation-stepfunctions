"""Converts the translated subtitle file into SSML for Amazon Polly.

Each subtitle becomes a pause (so speech starts when the subtitle appears)
followed by the text, with a maximum duration so Polly speeds up if the
translation is longer than the original speech.
"""
import re
from xml.sax.saxutils import escape

import boto3

# Extra time allowed on top of each subtitle's own duration.
DURATION_BUFFER_MS = 400
# Polly rejects a single <break> longer than 10 seconds.
MAX_BREAK_MS = 10_000

_TIMING = re.compile(
    r"(\d+):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d+):(\d{2}):(\d{2})[,.](\d{3})"
)

_s3 = None


def _s3_client():
    global _s3
    if _s3 is None:
        _s3 = boto3.client("s3")
    return _s3


def _to_ms(hours, minutes, seconds, millis):
    return int(hours) * 3_600_000 + int(minutes) * 60_000 + int(seconds) * 1000 + int(millis)


def parse_srt(srt_text):
    """Returns a list of (start_ms, end_ms, text)."""
    subtitles = []
    for block in re.split(r"\r?\n\s*\r?\n", srt_text.strip()):
        lines = block.splitlines()
        for position, line in enumerate(lines):
            match = _TIMING.search(line)
            if match:
                text = " ".join(l.strip() for l in lines[position + 1:] if l.strip())
                if text:
                    groups = match.groups()
                    subtitles.append((_to_ms(*groups[:4]), _to_ms(*groups[4:]), text))
                break
    return subtitles


def _breaks(pause_ms):
    parts = []
    while pause_ms > 0:
        chunk = min(pause_ms, MAX_BREAK_MS)
        parts.append(f"<break time='{chunk}ms'/>")
        pause_ms -= chunk
    return "".join(parts)


def build_ssml(subtitles):
    parts = ["<speak>"]
    previous_end = 0
    for start, end, text in subtitles:
        parts.append(_breaks(start - previous_end))
        max_duration = (end - start) + DURATION_BUFFER_MS
        parts.append(
            f"<prosody amazon:max-duration='{max_duration}ms'>{escape(text)}</prosody>"
        )
        previous_end = end
    parts.append("</speak>")
    return "".join(parts)


def lambda_handler(event, context):
    job = event["job"]
    bucket = job["bucket"]
    s3 = _s3_client()

    srt = s3.get_object(Bucket=bucket, Key=job["translated_subtitles_key"])["Body"].read()
    subtitles = parse_srt(srt.decode("utf-8"))
    if not subtitles:
        raise ValueError("The translated subtitle file is empty.")

    ssml = build_ssml(subtitles)
    s3.put_object(
        Bucket=bucket,
        Key=job["ssml_key"],
        Body=ssml.encode("utf-8"),
        ContentType="application/ssml+xml; charset=utf-8",
    )
    print(f"Wrote s3://{bucket}/{job['ssml_key']}")
    return {"subtitle_count": len(subtitles)}
