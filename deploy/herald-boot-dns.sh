#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# herald-boot-dns — publish this EC2 instance's ephemeral public IPv4 as the
# low-TTL Route 53 A record for the Herald origin hostname (DEC-006). Runs once
# at boot via herald-boot-dns.service so CloudFront can reach the origin
# without paying for an idle Elastic IP.
#
# Configuration is read from /etc/default/herald-boot-dns (or the environment):
#   HERALD_ROUTE53_ZONE_ID      hosted zone ID, e.g. Z0123456789ABCDEFGHIJ
#   HERALD_ORIGIN_HOSTNAME      record to UPSERT, e.g. origin-herald.example.org
set -euo pipefail

if [ -r /etc/default/herald-boot-dns ]; then
    # shellcheck disable=SC1091
    . /etc/default/herald-boot-dns
fi

: "${HERALD_ROUTE53_ZONE_ID:?set HERALD_ROUTE53_ZONE_ID in /etc/default/herald-boot-dns}"
: "${HERALD_ORIGIN_HOSTNAME:?set HERALD_ORIGIN_HOSTNAME in /etc/default/herald-boot-dns}"

# IMDSv2: token first, then the instance's current public IPv4.
TOKEN="$(curl -fsS -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 300' \
    http://169.254.169.254/latest/api/token)"
PUBLIC_IPV4="$(curl -fsS -H "X-aws-ec2-metadata-token: ${TOKEN}" \
    http://169.254.169.254/latest/meta-data/public-ipv4)"

case "$PUBLIC_IPV4" in
    ''|*[!0-9.]*)
        echo "herald-boot-dns: refusing invalid IPv4 from IMDS" >&2
        exit 1
        ;;
esac

# Route 53 FQDNs end with a dot; normalize so the IAM normalized-record-name
# condition matches either form of the configured hostname.
RECORD_NAME="${HERALD_ORIGIN_HOSTNAME%.}."

CHANGE_BATCH="$(cat <<EOF
{
  "Changes": [
    {
      "Action": "UPSERT",
      "ResourceRecordSet": {
        "Name": "${RECORD_NAME}",
        "Type": "A",
        "TTL": 60,
        "ResourceRecords": [{"Value": "${PUBLIC_IPV4}"}]
      }
    }
  ]
}
EOF
)"

aws route53 change-resource-record-sets \
    --hosted-zone-id "$HERALD_ROUTE53_ZONE_ID" \
    --change-batch "$CHANGE_BATCH" >/dev/null

echo "herald-boot-dns: ${RECORD_NAME} -> ${PUBLIC_IPV4} (TTL 60)"
