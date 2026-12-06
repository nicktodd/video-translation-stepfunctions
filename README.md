# Automated Translate and Transcode Video Pipeline

A serverless pipeline that takes a video and produces a version dubbed and subtitled in another language:

1. Transcribes the speech in the video
2. Translates the text
3. Creates subtitles in both languages
4. Generates an AI voice speaking the translation, timed to match the original
5. Packages the video, the new audio track and the subtitles as an HLS stream

There is a simple web page for uploading a video, choosing the language to dub it into, and watching the results.

It uses Amazon S3, EventBridge, Step Functions, Lambda, Transcribe, Translate, Polly, MediaConvert, DynamoDB, API Gateway and CloudFront, and is deployed with AWS SAM. Everything it needs is created by the template; nothing has to be set up by hand first.

## How it works

```mermaid
flowchart TD
    Upload[Upload video to input/] -->|EventBridge| Prepare[Prepare Job - Lambda]
    Prepare --> Transcribe[Start Transcription - Transcribe]
    Transcribe --> WaitT{Finished?}
    WaitT -->|not yet| WaitT
    WaitT -->|yes| Subs[Translate And Create Subtitles - Lambda + Translate]
    Subs --> Ssml[Create SSML - Lambda]
    Ssml --> Speech[Start Speech Synthesis - Lambda + Polly]
    Speech --> WaitP{Finished?}
    WaitP -->|not yet| WaitP
    WaitP -->|yes| Media[Create Media - MediaConvert]
    Media --> Done[Result with playback link]
    Done -.-> CDN[CloudFront serves the web page and stream]
    Page[Web page] -.->|upload link| Upload
    Page -.->|lists jobs| Jobs[(Jobs table)]
    Prepare -.->|records job| Jobs
    Done -.->|marks ready| Jobs
```

| Step | What does it | Notes |
|------|--------------|-------|
| Prepare Job | [functions/prepare_job](functions/prepare_job/lambda_function.py) | Works out the languages, the Polly voice and where every file goes. Rejects unsupported requests before anything is spent. |
| Start Transcription | Step Functions calls Transcribe directly | The state machine checks every 15 seconds until the job finishes. |
| Translate And Create Subtitles | [functions/translate_subtitles](functions/translate_subtitles/lambda_function.py) | Groups the transcript into subtitles and translates each one. Writes `original.srt` and `translated.srt`. |
| Create SSML | [functions/create_ssml](functions/create_ssml/lambda_function.py) | Turns the translated subtitles into SSML with pauses and maximum durations so the speech lines up with the video. |
| Start Speech Synthesis | [functions/start_speech](functions/start_speech/lambda_function.py) | Starts the Polly task. The state machine checks every 10 seconds until the audio is ready. |
| Create Media | Step Functions calls MediaConvert directly | Step Functions waits for the job and fails the execution if the job fails. |

The workflow also records each job in a DynamoDB table (when it starts and when it finishes) so the web page can list it.

The workflow definition is in [statemachine/video-transcode.asl.json](statemachine/video-transcode.asl.json).

### Web page

| Part | Where | Notes |
|------|-------|-------|
| Upload form and video list | [web/index.html](web/index.html) | Served from the output bucket through CloudFront. |
| Player | [web/player.html](web/player.html) | Plays one finished video, with the dubbed audio and subtitles. |
| API | [functions/web_api](functions/web_api/lambda_function.py) | `GET /api/config`, `GET /api/videos`, `POST /api/uploads`. Reached through CloudFront under `/api/`, so the page and the API share one address. |

The browser uploads the video straight to S3 using a short-lived upload link from the API. The file is saved under `input/` with the chosen languages in its name, which starts the workflow in the usual way.

### Storage

| Location | Contents |
|----------|----------|
| Media bucket, `input/` | Videos you upload. |
| Media bucket, `work/<job id>/` | Transcript, subtitles, SSML and audio for one job. Deleted automatically after 7 days (`WorkFileRetentionDays`). |
| Output bucket, `<job id>/` | The finished HLS stream. Private; served through CloudFront. |
| Output bucket, root | The web pages. |
| Jobs table | One item per job: title, languages, status and playback link. |

The job id is the Step Functions execution name, so the files for any execution are easy to find.

## Deploy

You need the [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html) and Python 3.13.

```bash
sam build
sam deploy --parameter-overrides UploadAccessCode=<choose a code>
```

| Parameter | Purpose |
|-----------|---------|
| `UploadAccessCode` | The code people must enter on the web page to upload a video. Processing a video costs money, so uploads from the web page are switched off until you set this. The list of videos is visible to anyone with the address. |
| `MaxUploadMb` | Largest video the web page will accept. Default 500. |
| `NotificationEmail` | Optional address to email when a job fails. |
| `WorkFileRetentionDays` | Days to keep intermediate files. Default 7. |

Then publish the web pages to the output bucket (the bucket name is in the stack outputs as `OutputBucketName`):

```bash
aws s3 cp web/ s3://<OutputBucketName>/ --recursive --cache-control max-age=300
```

The address of the web page is in the stack outputs as `WebsiteUrl`.

That is all you need to run the application. To have it built and deployed automatically on every push, set up the pipeline below.

## CI/CD pipeline

[pipeline.yaml](pipeline.yaml) creates an AWS CodePipeline that builds, tests and deploys the application whenever you push to a branch.

```mermaid
flowchart LR
    Source[Source<br/>GitHub] --> Build[Build<br/>CodeBuild: tests, lint,<br/>sam build, sam package]
    Build --> ChangeSet[Create change set<br/>CloudFormation]
    ChangeSet --> Approve[Manual approval]
    Approve --> Execute[Execute change set<br/>CloudFormation + CodeDeploy canary]
    Execute --> Publish[Publish<br/>CodeBuild: web pages,<br/>smoke test]
```

| Stage | What happens | Defined in |
|-------|--------------|------------|
| Source | A push to the chosen branch starts the pipeline. | [pipeline.yaml](pipeline.yaml) |
| Build | Runs the unit tests and lints the template, then packages the code. Nothing is deployed if a test fails. | [buildspec.yml](buildspec.yml) |
| Deploy | CloudFormation works out what would change (a change set), waits for someone to approve it, then applies it. | [pipeline.yaml](pipeline.yaml) |
| Publish | Copies the web pages to the output bucket and checks the site and API respond. | [buildspec-publish.yml](buildspec-publish.yml) |

### Canary release of the web API

The web API function is released gradually by AWS CodeDeploy. When its code changes, 10% of requests go to the new version for 5 minutes. If the new version reports any errors in that time, CodeDeploy puts the old version back and CloudFormation rolls the whole deployment back. Otherwise all traffic moves to the new version.

This is set up by `AutoPublishAlias` and `DeploymentPreference` on `WebApiFunction` in [template.yaml](template.yaml), and the `WebApiCanaryErrorsAlarm` alarm. Change the pace with the `ApiDeploymentType` parameter; `AllAtOnce` skips the wait.

To see a rollback, push a change that makes [functions/web_api/lambda_function.py](functions/web_api/lambda_function.py) raise an error, approve the deployment, and reload the web page a few times while CodeDeploy is shifting traffic.

### Set up the pipeline

Do this once. The pipeline is its own stack, separate from the application.

1. Make sure you have a connection to GitHub. If you do not, create one in the AWS console under **Developer Tools > Settings > Connections** and approve it.

2. Store two values in Parameter Store, in the region you deploy to, so neither is in the repository or the pipeline definition. They are the connection's ARN and the upload access code:

   ```bash
   aws ssm put-parameter --name /video-transcoder/github-connection-arn --type String --value "<connection ARN>"
   aws ssm put-parameter --name /video-transcoder/upload-access-code --type SecureString --value "<choose a code>"
   ```

3. Create the pipeline:

   ```bash
   aws cloudformation deploy --stack-name video-transcoder-pipeline --template-file pipeline.yaml        --capabilities CAPABILITY_IAM --parameter-overrides BranchName=master
   ```

4. Push to the branch, or choose **Release change** on the pipeline (`PipelineUrl` in the stack outputs).

| Parameter | Purpose |
|-----------|---------|
| `GitHubRepository` | Repository to build, as `owner/name`. |
| `BranchName` | Pushes to this branch start the pipeline. Default `master`. |
| `AppStackName` | Application stack to deploy. Default `video-transcoder`. |
| `GitHubConnectionArn` | Name of the Parameter Store parameter holding the connection ARN. |
| `UploadAccessCodeParameter` | Name of the Parameter Store parameter holding the access code. |
| `RequireApproval` | `false` removes the manual approval step. |
| `ApiDeploymentType` | Pace of the canary release. |
| `NotificationEmail` | Optional address to email when a translation job fails. |

The pipeline deploys with its own IAM role, limited to the services the application uses and to IAM roles belonging to the application stack.

## Translate a video

### From the web page

Open `WebsiteUrl`, choose a video (MP4 or WebM), the language spoken in it and the language to dub it into, enter the access code and select **Upload and translate**. The video appears in the list as *Processing* and changes to *Ready* with a **Watch** link when it is finished. The list refreshes by itself.

### From the command line

Name the file with the language it is in and the language you want, separated by double underscores, and upload it to the `input/` folder of the media bucket (`MediaBucketName` in the stack outputs):

```bash
aws s3 cp myvideo__en-US__es.mp4 s3://<MediaBucketName>/input/
```

Here the video is in US English (`en-US`) and will be translated into Spanish (`es`). The upload starts the workflow.

You can also start an execution yourself and give the languages explicitly:

```json
{
    "video_file": "input/myvideo.mp4",
    "source_language": "en-US",
    "target_language": "es"
}
```

The source language can be any [language code Transcribe supports](https://docs.aws.amazon.com/transcribe/latest/dg/supported-languages.html). The target language must be one of: `de`, `en`, `es`, `fr`, `it`, `ja`, `pt`, `ru`, `tr`, `zh`. To add another, add it to the table at the top of [functions/prepare_job/lambda_function.py](functions/prepare_job/lambda_function.py) with a Polly *standard* voice.

## Watch the result

Every finished video is listed on the web page with a **Watch** link, however it was started. The execution's output also contains the same link as `playback_url`:

```
https://<distribution>.cloudfront.net/player.html?video=<job id>/<video name>
```

Choose the audio track and subtitles from the player controls. The output also contains `manifest_url` if you want to use the HLS stream in your own player.

## When something goes wrong

- A failed job shows as *Failed* in the list on the web page.
- A failed, timed out or aborted execution publishes a message to the SNS topic in the stack outputs (`FailureTopicArn`).
- Open the execution in the Step Functions console to see which step failed and why.
- The state machine logs errors to CloudWatch Logs, and the state machine and functions are traced with X-Ray.

## Tests

```bash
pip install pytest boto3
python -m pytest
```

The tests cover the logic that does not need AWS (job preparation, subtitle grouping, SSML generation, the web API's checks) and check the output against the files in [samples/](samples/).

## More

[c4-diagrams.md](c4-diagrams.md) has context, container and component diagrams.
