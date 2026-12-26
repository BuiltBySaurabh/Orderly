# Deployment assessment

**Release target** — Local Docker Compose at ₹0. This repository includes a
working simulator, local invoice storage, Mailpit, and local monitoring.
Account-specific AWS eligibility is pending. The design below is a reference
for a future temporary hosted demo.

## Reference topology and required work

| Local component | AWS candidate | Before a hosted demo |
| --- | --- | --- |
| API, dispatcher, payment processor and worker | ECS Fargate with ECR and one HTTPS Application Load Balancer for the API | Verify each service is available on the selected account plan. Run Alembic once in the rollout. Keep worker services private. |
| PostgreSQL | RDS PostgreSQL in private subnets | Restrict access to the tasks that need it. Verify storage, backup, and snapshot eligibility as well as instance usage. |
| Redis broker and catalog cache | Separate ElastiCache endpoints | Confirm Celery compatibility, memory configuration, network access, and eligibility for both instances. |
| Invoice files and local email | Private S3 bucket and test email through SES | Add storage and mail adapters. Authorize every invoice download and validate the endpoint with synthetic accounts. |
| Demo assets | CloudFront with a private S3 origin | Use Origin Access Control. Keep customer invoices in the private invoice store. |
| Monitoring and configuration | CloudWatch and Secrets Manager | Set retention and check logging, alarms, and secret storage eligibility. Keep metrics on private endpoints. |

Use separate ECS task and execution roles. Scope application permissions to the
specific bucket, key prefix, or service actions needed by that task. Use GitHub
OIDC for an eligible deployment and scope the IAM trust policy to the repo and
deployment environment. This avoids storing long-lived AWS credentials in CI.
[AWS ECS IAM roles](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/ecs-iam-role-overview.html) ·
[GitHub Actions OIDC for AWS](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws) ·
[Amazon RDS network configuration](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_VPC.WorkingWithRDSInstanceinaVPC.html)

## ₹0 decision

Before a temporary AWS demo, verify the account is on the **AWS Free account
plan** and confirm every proposed service and resource type is eligible in the
chosen region. Check remaining credits and expiry in the billing console.
Include networking, attached storage, snapshots, image storage, logs, and data
transfer in the review. Keep Orderly local if any requirement needs a Paid
plan or eligibility is uncertain. AWS Budgets can report charges after they
are incurred.
[AWS account plans](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html) ·
[AWS Budgets](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-managing-costs.html)

For any future verified demo, tag the resources before creation and record
what to remove. At the end of the session, stop automatic deployments and
remove the demo stack, then verify that load balancers, public addresses,
networking, retained backups, buckets and versions, registry images, logs,
and secrets are accounted for. Review billing and Free Tier usage again after
the billing data refreshes.
[AWS guidance on unexpected charges](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/avoid-charges-after-free-tier.html)
