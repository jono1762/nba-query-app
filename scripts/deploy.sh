#!/usr/bin/env bash
# Deploy the site to AWS: build the Lambda package, create or update everything in
# template.yaml (sam deploy), upload the webpage to its S3 bucket, clear
# CloudFront's cached copy so visitors get the new one, and check the live API
# answers. GitHub Actions runs it after every merge to main, signed in as the deploy
# role; to run it by hand, `aws login` first.
#
# CLOUDFORMATION_ROLE_ARN, if set, is the role CloudFormation makes the changes as
# (deploy/github-deploy-roles.yaml); GitHub sets it. By hand it can be left out:
# CloudFormation keeps using the role the stack was last updated with.
#
#   scripts/deploy.sh            # deploy
#   scripts/deploy.sh --preview  # only show what would change
set -euo pipefail
cd "$(dirname "$0")/.."
export SAM_CLI_TELEMETRY=0

scripts/build_lambda.sh
if [[ "${1:-}" == "--preview" ]]; then
  exec sam deploy --no-execute-changeset ${CLOUDFORMATION_ROLE_ARN:+--role-arn "$CLOUDFORMATION_ROLE_ARN"}
fi
sam deploy ${CLOUDFORMATION_ROLE_ARN:+--role-arn "$CLOUDFORMATION_ROLE_ARN"}

output() {
  aws cloudformation describe-stacks --stack-name nba-query-app --region ap-southeast-2 \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
bucket=$(output WebBucketName)
distribution=$(output DistributionId)

aws s3 sync web/ "s3://$bucket/" --delete --region ap-southeast-2
aws cloudfront create-invalidation --distribution-id "$distribution" --paths "/*" \
  --query "Invalidation.Id" --output text >/dev/null
site=$(output SiteUrl)
# A quick check that the live API answers (it reads the database, so this proves
# the Lambda starts, finds its secrets and reaches Neon).
curl --fail --silent --show-error --max-time 30 "$site/api/info" >/dev/null
echo "Deployed: $site (API answering)"
