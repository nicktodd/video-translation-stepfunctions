"""Starts an Amazon Polly task that turns the SSML file into an MP3.

This is a Lambda rather than a direct Step Functions call because the SSML
can be larger than the amount of data Step Functions can pass between steps.
The state machine itself waits for the task to finish.
"""
import boto3

_clients = {}


def _client(name):
    if name not in _clients:
        _clients[name] = boto3.client(name)
    return _clients[name]


def lambda_handler(event, context):
    job = event["job"]
    bucket = job["bucket"]

    ssml = _client("s3").get_object(Bucket=bucket, Key=job["ssml_key"])["Body"].read()

    response = _client("polly").start_speech_synthesis_task(
        Engine="standard",  # max-duration in the SSML only works with standard voices
        OutputFormat="mp3",
        OutputS3BucketName=bucket,
        OutputS3KeyPrefix=job["audio_key_prefix"],
        Text=ssml.decode("utf-8"),
        TextType="ssml",
        VoiceId=job["voice_id"],
    )
    task_id = response["SynthesisTask"]["TaskId"]
    print(f"Started Polly task {task_id}")

    # Polly names the file <prefix>.<task id>.mp3
    return {
        "task_id": task_id,
        "audio_uri": f"s3://{bucket}/{job['audio_key_prefix']}.{task_id}.mp3",
    }
