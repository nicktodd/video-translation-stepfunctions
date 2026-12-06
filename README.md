# Automated Translate and Transcode Video Pipeline

A serverless pipeline that takes a video and produces a version dubbed and subtitled in another language:

1. Transcribes the speech in the video
2. Translates it with Claude on Amazon Bedrock, keeping each line short enough to be spoken in the time available
3. Optionally pauses so a person can check and correct the translation
4. Generates an AI voice speaking the translation, fitted line by line to the original timing
5. Packages the video, the new audio track and the subtitles as an HLS stream

There is a simple web page for uploading a video, choosing the language to dub it into, reviewing translations and watching the results.

It uses Amazon S3, EventBridge, Step Functions, Lambda, Transcribe, Bedrock, Translate, Polly, MediaConvert, DynamoDB, API Gateway and CloudFront, and is deployed with AWS SAM. Everything it needs is created by the template; nothing has to be set up by hand first.

## How it works

```mermaid
flowchart TD
    Upload[Upload video to input/] -->|EventBridge| Prepare[Prepare Job - Lambda]
    Prepare --> Transcribe[Start Transcription - Transcribe]
    Transcribe --> WaitT{Finished?}
    WaitT -->|not yet| WaitT
    WaitT -->|yes| Translate[Translate - Lambda + Claude on Bedrock]
    Translate --> ReviewQ{Review requested?}
    ReviewQ -->|yes| Review[Wait For Review - paused until a person approves]
    ReviewQ -->|no| Dub
    Review --> Dub[Create Dubbed Audio - Lambda + Polly]
    Dub --> Fit{Any line too long to say in time?}
    Fit -->|yes| Shorten[Shorten Translations - Lambda + Claude]
    Shorten --> Dub
    Fit -->|no| Media[Create Media - MediaConvert]
    Media --> Done[Result with playback link]
```

| Step | What does it | Notes |
|------|--------------|-------|
| Prepare Job | [functions/prepare_job](functions/prepare_job/lambda_function.py) | Works out the languages, the Polly voices to use and where every file goes. Rejects unsupported requests before anything is spent. |
| Start Transcription | Step Functions calls Transcribe directly | The state machine checks every 15 seconds until the job finishes. |
| Translate | [functions/translate_subtitles](functions/translate_subtitles/lambda_function.py) | Groups the transcript into segments (one subtitle each) and translates them. |
| Wait For Review | Step Functions and DynamoDB | Only if a review was requested. The workflow stores a task token on the job and stops. It resumes when someone approves or rejects the translation on the web page. |
| Create Dubbed Audio | [functions/create_dub](functions/create_dub/lambda_function.py) | Speaks each segment with Polly, measures it and places it at the right moment. Writes the audio track and both subtitle files. |
| Shorten Translations | [functions/translate_subtitles](functions/translate_subtitles/lambda_function.py) | Rewords the segments that were too long to say in time, then the dub is created again. |
| Create Media | Step Functions calls MediaConvert directly | Step Functions waits for the job and fails the execution if the job fails. |

The workflow also records each job in a DynamoDB table so the web page can list it.

The workflow definition is in [statemachine/video-transcode.asl.json](statemachine/video-transcode.asl.json).

### Translation

Translation is done by Claude (Claude Opus 5.5 by default) through Amazon Bedrock. Compared with translating one subtitle at a time, it:

- reads whole passages, so sentences split across several subtitles are translated as sentences;
- is told how many seconds each line has, and prefers a concise wording when the target language runs longer;
- corrects obvious speech-recognition mistakes when the context makes the intended word clear.

If Claude cannot be used (the model is not enabled in the account, it is unavailable, or it declines the content) the job carries on with Amazon Translate instead, and the execution output says which engine was used. Set `TranslationEngine=translate` to use Amazon Translate always.

### Fitting the speech to the picture

A translation often takes longer to say than the original. For each segment, in order:

1. Polly speaks it at normal speed. If it fits before the next segment starts, that is used.
2. If it is a little too long, Polly speaks it faster, up to `MaxSpeedPercent` (default 125%).
3. If that is not enough, the segment goes back to Claude with the measured time and the time available, to be reworded more briefly. This can happen twice.
4. If it is still too long, it is spoken at the top speed and the next segment starts slightly late instead of overlapping.

The subtitles are written last, so they always show the words that are actually spoken. The execution output reports how many segments were sped up, shortened or started late.

Voices are Polly's generative voices where the language has one, then neural, then standard. The list is at the top of [functions/prepare_job/lambda_function.py](functions/prepare_job/lambda_function.py).

### Reviewing a translation

Tick **Let me check the translation before the dub is made** when uploading (or upload to `input/review/` instead of `input/`). When the translation is ready the video shows as *Needs review* in the list. The review page shows the original and the translation side by side; correct any lines, then approve or reject. A review can wait for up to 7 days.

A line you correct is kept exactly as you wrote it. If it is too long for its time slot it is spoken faster, and the next line may start slightly late, but it is never reworded.

### Web page

| Part | Where | Notes |
|------|-------|-------|
| Upload form and video list | [web/index.html](web/index.html) | Served from the output bucket through CloudFront. |
| Review | [web/review.html](web/review.html) | Check and correct a translation, then approve or reject it. |
| Player | [web/player.html](web/player.html) | Plays one finished video, with the dubbed audio and subtitles. |
| API | [functions/web_api](functions/web_api/lambda_function.py) | Lists jobs, issues upload links and accepts reviews. Reached through CloudFront under `/api/`, so the pages and the API share one address. |

The browser uploads the video straight to S3 using a short-lived upload link from the API. The file is saved under `input/` with the chosen languages in its name, which starts the workflow in the usual way.

### Storage

| Location | Contents |
|----------|----------|
| Media bucket, `input/` | Videos you upload. |
| Media bucket, `work/<job id>/` | Transcript, segments, speech clips, audio track and subtitles for one job. Deleted automatically after 7 days (`WorkFileRetentionDays`). |
| Output bucket, `<job id>/` | The finished HLS stream. Private; served through CloudFront. |
| Output bucket, root | The web pages. |
| Jobs table | One item per job: title, languages, status and playback link. |

The job id is the Step Functions execution name, so the files for any execution are easy to find.

## Deploy

You need the [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html), Python 3.13 and AWS credentials for the account you are deploying to. For Claude translation, the account also needs access to the model in the [Amazon Bedrock console](https://console.aws.amazon.com/bedrock/home#/modelaccess); without it, jobs fall back to Amazon Translate.

```bash
sam build
sam deploy --parameter-overrides UploadAccessCode=<choose a code>
```

| Parameter | Purpose |
|-----------|---------|
| `UploadAccessCode` | The code people must enter on the web page to upload a video or submit a review. Processing a video costs money, so both are switched off until you set this. The list of videos is visible to anyone with the address. |
| `TranslationEngine` | `claude` (default) or `translate`. |
| `TranslationModelId` | The Claude model on Bedrock. Default `anthropic.claude-opus-5-5`. |
| `MaxSpeedPercent` | Fastest the dubbing voice may speak to fit a line. Default 125. |
| `MaxUploadMb` | Largest video the web page will accept. Default 500. |
| `NotificationEmail` | Optional address to email when a job fails. |
| `WorkFileRetentionDays` | Days to keep intermediate files. Default 7. |

Then publish the web pages to the output bucket (the bucket name is in the stack outputs as `OutputBucketName`):

```bash
aws s3 cp web/ s3://<OutputBucketName>/ --recursive --cache-control max-age=300
```

The address of the web page is in the stack outputs as `WebsiteUrl`. The first deployment takes several minutes, most of it creating the CloudFront distribution.

[samconfig.toml](samconfig.toml) holds the stack name (`video-transcoder`) and region (`us-east-1`). Pass `UploadAccessCode` on every deploy; leaving it out switches uploads off again.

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

   In Git Bash on Windows, put `MSYS_NO_PATHCONV=1` in front of these commands; otherwise the shell rewrites the parameter name as a file path and the command fails.

3. Create the pipeline:

   ```bash
   aws cloudformation deploy --stack-name video-transcoder-pipeline --template-file pipeline.yaml \
       --capabilities CAPABILITY_IAM --parameter-overrides BranchName=master
   ```

4. Push to the branch, or choose **Release change** on the pipeline (`PipelineUrl` in the stack outputs). Each run stops at the **Approve** step until someone approves it in the console.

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

To check the translation first, tick the review box; see [Reviewing a translation](#reviewing-a-translation).

There is a short video to try it with in [samples/](samples/).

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

The source language can be any [language code Transcribe supports](https://docs.aws.amazon.com/transcribe/latest/dg/supported-languages.html). The target language must be one of: `de`, `en`, `es`, `fr`, `it`, `ja`, `pt`, `ru`, `tr`, `zh`. To add another, add it to the table at the top of [functions/prepare_job/lambda_function.py](functions/prepare_job/lambda_function.py) with its Polly voices, and to the list in [functions/web_api/lambda_function.py](functions/web_api/lambda_function.py). Add `"review": true` to pause for a review.

## Watch the result

Every finished video is listed on the web page with a **Watch** link, however it was started. The execution's output also contains the same link as `playback_url`:

```
https://<distribution>.cloudfront.net/player.html?video=<job id>/<video name>
```

Choose the audio track and subtitles from the player controls. The output also contains `manifest_url` if you want to use the HLS stream in your own player.

## When something goes wrong

- A failed job shows as *Failed* in the list on the web page, and a rejected translation as *Rejected*.
- A failed, timed out or aborted execution publishes a message to the SNS topic in the stack outputs (`FailureTopicArn`).
- Open the execution in the Step Functions console to see which step failed and why.
- The state machine logs errors to CloudWatch Logs, and the state machine and functions are traced with X-Ray.

## Limitations

- **Long videos.** The dub for a whole video is created in one Lambda run of up to 15 minutes, which is enough for roughly an hour of speech. Longer videos would need that step split up.
- **Audio quality.** The dubbed voice is 16 kHz, the highest rate Polly offers for the raw audio needed to place each line exactly.
- **One voice.** Every speaker in the video is dubbed with the same voice, and the original soundtrack is not mixed under the dub.
- **Access.** The access code is one shared secret, not user accounts, and the list of videos is public to anyone with the address.
- **File types.** MP4 and WebM only, because those are what Amazon Transcribe reads.

## Tests

```bash
pip install pytest boto3
python -m pytest
```

The tests cover the logic that does not need AWS (job preparation, segment grouping, translation fallback, fitting speech to time slots, building the audio track, the web API and review checks), using stand-ins for the AWS services.

## What is in the repository

| Path | Contents |
|------|----------|
| [template.yaml](template.yaml) | The application: buckets, CloudFront, API, state machine, functions, alerts. |
| [statemachine/](statemachine/) | The Step Functions workflow definition. |
| [functions/](functions/) | The Lambda functions, one folder each. |
| [web/](web/) | The web pages. |
| [tests/](tests/) | Unit tests and the transcript they use. |
| [pipeline.yaml](pipeline.yaml), [buildspec.yml](buildspec.yml), [buildspec-publish.yml](buildspec-publish.yml) | The CI/CD pipeline and its build steps. |
| [samconfig.toml](samconfig.toml) | Default settings for `sam deploy`. |
| [samples/](samples/) | A short video to try. |
| [c4-diagrams.md](c4-diagrams.md) | Context, container and component diagrams. |
