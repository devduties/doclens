# DocLens

[![CI](https://github.com/devduties/doclens/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/devduties/doclens/actions/workflows/ci.yml)

DocLens turns a UTF-8 text file in S3 into a short summary. Submit the file's key and a tone, then poll the job while a Lambda worker calls Amazon Bedrock. A completed job returns a temporary download link.

| Tone | What you get |
| --- | --- |
| `executive` | Two or three formal sentences, conclusion first |
| `bullet_points` | Five to eight bullets, one idea per line |
| `eli5` | Short sentences in everyday language |

## How a job moves through AWS

```mermaid
flowchart TD
    Client -->|Upload text| Uploads[(S3 uploads)]
    Client -->|POST /jobs| API[API Gateway]
    API --> Submit[Submit Lambda]
    Submit -->|PENDING| Table[(DynamoDB jobs)]
    Submit --> Queue[SQS jobs]
    Queue --> Worker[Worker Lambda]
    Queue -->|After 3 unsuccessful receives| DLQ[SQS dead-letter queue]
    Uploads -->|Source text| Worker
    Worker <-->|Converse| Model[Amazon Bedrock]
    Worker -->|Summary| Results[(S3 results)]
    Worker -->|PROCESSING, DONE or FAILED| Table
    Client -->|Poll job ID| API
    API --> Status[Status Lambda]
    Table -->|Job state| Status
    Status -->|State and signed link when ready| Client
    Results -->|Download via signed link| Client
```

The [CDK stack](doclens/doclens_stack.py) provisions both private buckets, the API, queues, table and functions. The worker uses `us.anthropic.claude-sonnet-4-6`.

When the [worker](lambdas/worker/handler.py) saves a summary, the first attempt uses `summaries/{job_id}.txt`. The first retry uses `summaries/{job_id}-retry-1.txt`, and the second uses `summaries/{job_id}-retry-2.txt`. A conditional DynamoDB update determines which object the download link points to.

## Run the checks locally

Use Python 3.12, Node.js 22 with npm, and a terminal in the repository root. These examples use PowerShell 7 on Windows.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
python -m pytest -q
npx --yes aws-cdk@2.1148.0 synth --strict --no-lookups --quiet
```

On Linux or macOS, create the environment with `python3.12 -m venv .venv` and activate it with `source .venv/bin/activate`. Run the same last three commands.

The [CI workflow](.github/workflows/ci.yml) checks pull requests and pushes to `main`. Tests use Moto for S3, SQS and DynamoDB, and mock Bedrock. The [integration test](tests/test_submit.py) exercises submission through result retrieval for each tone. Synthesis writes `cdk.out/DocLensStack.template.json`. Neither step needs AWS credentials.

## Deploy a demo

Use a sandbox AWS account with AWS CLI v2 and a configured profile. Deployment and inference can incur charges. Check [Bedrock model access](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html) and Anthropic first-use requirements. The model uses US cross-region inference. Use non-sensitive sample text and make sure the table name `doclens-jobs` is available.

**Access boundary** — Both routes require an API key for [usage tracking](https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-api-usage-plans.html). Anyone with the key and a job ID can request its result. There is no per-user authorization. Keep keys and signed links private, and limit the demo to trusted callers.

Replace `my-sandbox` with your profile. Verify the account and region before continuing. Run the [bootstrap step](https://docs.aws.amazon.com/cdk/v2/guide/bootstrapping.html) once per account and region if needed.

```powershell
$env:AWS_PROFILE = "my-sandbox"
$env:AWS_REGION = "us-east-1"
$env:AWS_DEFAULT_REGION = $env:AWS_REGION
$account = aws sts get-caller-identity --query Account --output text
if ($LASTEXITCODE -ne 0) { throw "Check your AWS login." }
"Target account $account in $env:AWS_REGION"
```

```powershell
npx --yes aws-cdk@2.1148.0 bootstrap "aws://$account/$env:AWS_REGION"
npx --yes aws-cdk@2.1148.0 diff DocLensStack
```

Review the proposed changes before deploying. Keep the same terminal open for the demo.

```powershell
npx --yes aws-cdk@2.1148.0 deploy DocLensStack --outputs-file cdk.out/outputs.json
if ($LASTEXITCODE -ne 0) { throw "Deploy failed." }
```

## Summarize a sample document

The stack outputs the upload bucket, a generated API endpoint and the **key ID**. The following commands retrieve the key value into memory. The demo caller needs permission to read the API key and upload objects under `uploads/`.

```powershell
$outputs = (Get-Content -Raw cdk.out/outputs.json | ConvertFrom-Json).DocLensStack
$api = ($outputs.PSObject.Properties | Where-Object Name -Like 'DocLensApiEndpoint*').Value
$key = aws apigateway get-api-key --api-key $outputs.JobsApiKeyId --include-value --query value --output text
if ($LASTEXITCODE -ne 0 -or !$key -or !$api) { throw "Check stack outputs and key access." }
$headers = @{ "x-api-key" = $key }
$object = "uploads/$([guid]::NewGuid()).txt"
"Returns fell from 12% to 7% after we updated sizing guides. We will test the change in two more stores." |
    Set-Content -Encoding utf8 cdk.out/sample.txt
aws s3 cp cdk.out/sample.txt "s3://$($outputs.UploadBucketName)/$object"
if ($LASTEXITCODE -ne 0) { throw "Upload failed." }

$body = @{ s3_key = $object; tone = "executive" } | ConvertTo-Json
$job = Invoke-RestMethod -Method Post -Uri "${api}jobs" -Headers $headers -ContentType "application/json" -Body $body
$job.job_id
```

Poll for up to two minutes. If the job is still running, repeat this block with the same job ID. Each new submission creates a separate job.

```powershell
for ($i = 0; $i -lt 40; $i++) {
    $state = Invoke-RestMethod -Uri "${api}jobs/$($job.job_id)" -Headers $headers
    if ($state.status -eq "DONE") {
        Invoke-RestMethod -Uri $state.result_url
        break
    }
    if ($state.status -eq "FAILED") { throw "Job failed. Inspect worker logs." }
    Start-Sleep -Seconds 3
}
if ($state.status -in "PENDING", "PROCESSING") { "Still waiting for $($job.job_id)" }
```

## API and failure handling

| Request | Successful response | Common errors |
| --- | --- | --- |
| `POST /jobs` | `202` with a UUID v4 `job_id` and `PENDING` | `400` invalid JSON, extra fields, invalid key or tone |
| `GET /jobs/{job_id}` | `200` with job ID, state, tone, creation and update times | `400` invalid UUID v4, `404` unknown job |

- Send only `s3_key` (starts with `uploads/`, up to 1,024 characters) and `tone`. Upload the file first. The worker reads the object asynchronously.
- A completed job includes `result_url` signed for up to one hour. Poll again for a fresh link. The API omits source keys and internal failure details.
- For `403`, check the API key and usage plan. A `503` indicates a service failure. If queue submission fails after the database write, a pending row can remain.
- Transient model errors and unexpected worker failures retry through SQS. The visibility timeout is 15 minutes. After three unsuccessful receives, inspect the dead-letter queue and worker logs. Permanent model errors such as denied access mark the job failed immediately.

## Clean up

**Back up any data you need first.** Destroying this stack deletes the jobs table, queues and both buckets, including uploaded documents and results. Check the target account again before confirming deletion.

```powershell
aws sts get-caller-identity
npx --yes aws-cdk@2.1148.0 destroy DocLensStack
```
