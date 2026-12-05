#!/usr/bin/env bash
# Deploy the site to AWS: build the Lambda package, create or update everything in
# template.yaml (sam deploy), upload the webpage to its S3 bucket, and clear
# CloudFront's cached copy so visitors get the new one. Needs `aws login` first.
#
#   scripts/deploy.sh            # deploy
#   scripts/deploy.sh --preview  # only show what would change
set -euo pipefail
cd "$(dirname "$0")/.."
export SAM_CLI_TELEMETRY=0

scripts/build_lambda.sh
if [[ "${1:-}" == "--preview" ]]; then
  exec sam deploy --no-execute-changeset
fi
sam deploy

output() {
  aws cloudformation describe-stacks --stack-name nba-query-app --region ap-southeast-2 \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
bucket=$(output WebBucketName)
distribution=$(output DistributionId)

aws s3 sync web/ "s3://$bucket/" --delete --region ap-southeast-2
aws cloudfront create-invalidation --distribution-id "$distribution" --paths "/*" \
  --query "Invalidation.Id" --output text >/dev/null
echo "Deployed: $(output SiteUrl)"
