from pathlib import Path

from aws_cdk import ArnFormat, CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigateway as apigateway
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as event_sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_sqs as sqs
from constructs import Construct


class DocLensStack(Stack):
    """The single stack for DocLens infrastructure."""

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.upload_bucket = s3.Bucket(
            self,
            "UploadBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )

        self.results_bucket = s3.Bucket(
            self,
            "ResultsBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )

        self.jobs_table = dynamodb.Table(
            self,
            "JobsTable",
            table_name="doclens-jobs",
            partition_key=dynamodb.Attribute(
                name="job_id",
                type=dynamodb.AttributeType.STRING,
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )

        max_receive_count = 3
        jobs_dlq = sqs.Queue(
            self,
            "JobsDeadLetterQueue",
            encryption=sqs.QueueEncryption.KMS_MANAGED,
            retention_period=Duration.days(14),
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.jobs_queue = sqs.Queue(
            self,
            "JobsQueue",
            encryption=sqs.QueueEncryption.KMS_MANAGED,
            visibility_timeout=Duration.minutes(15),
            dead_letter_queue=sqs.DeadLetterQueue(
                queue=jobs_dlq,
                max_receive_count=max_receive_count,
            ),
            removal_policy=RemovalPolicy.DESTROY,
        )

        submit_logs = logs.LogGroup(
            self,
            "SubmitLogs",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        submit = lambda_.Function(
            self,
            "SubmitFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.lambda_handler",
            code=lambda_.Code.from_asset(
                str(Path(__file__).resolve().parents[1] / "lambdas" / "submit"),
                exclude=["__pycache__", "*.pyc"],
            ),
            log_group=submit_logs,
            environment={
                "JOBS_TABLE": self.jobs_table.table_name,
                "JOBS_QUEUE_URL": self.jobs_queue.queue_url,
            },
        )
        submit.apply_removal_policy(RemovalPolicy.DESTROY)
        self.jobs_table.grant(submit, "dynamodb:PutItem")
        self.jobs_queue.grant_send_messages(submit)

        self.api = apigateway.RestApi(self, "DocLensApi", cloud_watch_role=False)
        self.api.apply_removal_policy(RemovalPolicy.DESTROY)
        self.jobs_resource = self.api.root.add_resource("jobs")
        self.jobs_resource.add_method(
            "POST",
            apigateway.LambdaIntegration(submit),
            authorization_type=apigateway.AuthorizationType.NONE,
            api_key_required=True,
        )

        worker_logs = logs.LogGroup(
            self,
            "WorkerLogs",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        model_id = "us.anthropic.claude-sonnet-4-6"
        worker = lambda_.Function(
            self,
            "WorkerFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.lambda_handler",
            code=lambda_.Code.from_asset(
                str(Path(__file__).resolve().parents[1] / "lambdas" / "worker"),
                exclude=["__pycache__", "*.pyc"],
            ),
            log_group=worker_logs,
            timeout=Duration.seconds(150),
            environment={
                "JOBS_TABLE": self.jobs_table.table_name,
                "UPLOAD_BUCKET": self.upload_bucket.bucket_name,
                "RESULTS_BUCKET": self.results_bucket.bucket_name,
                "BEDROCK_MODEL_ID": model_id,
                "JOBS_MAX_RECEIVE_COUNT": str(max_receive_count),
            },
        )
        worker.apply_removal_policy(RemovalPolicy.DESTROY)
        self.jobs_table.grant(worker, "dynamodb:UpdateItem")
        self.upload_bucket.grant_read(worker, "uploads/*")
        self.results_bucket.grant_put(worker, "summaries/*")
        iam.Grant.add_to_principal(
            grantee=worker,
            actions=["bedrock:InvokeModel"],
            resource_arns=[
                self.format_arn(
                    service="bedrock",
                    resource="inference-profile",
                    resource_name=model_id,
                    arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                ),
                self.format_arn(
                    service="bedrock",
                    region="*",
                    account="",
                    resource="foundation-model",
                    resource_name=model_id.removeprefix("us."),
                    arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                ),
            ],
        )
        worker.add_event_source(
            event_sources.SqsEventSource(
                self.jobs_queue,
                batch_size=1,
                report_batch_item_failures=True,
            )
        )

        status_logs = logs.LogGroup(
            self,
            "StatusLogs",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        status = lambda_.Function(
            self,
            "StatusFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.lambda_handler",
            code=lambda_.Code.from_asset(
                str(Path(__file__).resolve().parents[1] / "lambdas" / "status"),
                exclude=["__pycache__", "*.pyc"],
            ),
            log_group=status_logs,
            environment={
                "JOBS_TABLE": self.jobs_table.table_name,
                "RESULTS_BUCKET": self.results_bucket.bucket_name,
            },
        )
        status.apply_removal_policy(RemovalPolicy.DESTROY)
        self.jobs_table.grant(status, "dynamodb:GetItem")
        self.results_bucket.grant_read(status, "summaries/*")
        self.jobs_resource.add_resource("{job_id}").add_method(
            "GET",
            apigateway.LambdaIntegration(status),
            authorization_type=apigateway.AuthorizationType.NONE,
            api_key_required=True,
        )

        api_key = self.api.add_api_key("JobsApiKey", description="DocLens client key")
        api_key.apply_removal_policy(RemovalPolicy.DESTROY)
        usage_plan = self.api.add_usage_plan("JobsUsagePlan")
        usage_plan.apply_removal_policy(RemovalPolicy.DESTROY)
        usage_plan.add_api_stage(stage=self.api.deployment_stage)
        usage_plan.add_api_key(api_key)
        CfnOutput(self, "UploadBucketName", value=self.upload_bucket.bucket_name)
        CfnOutput(self, "JobsApiKeyId", value=api_key.key_id)
