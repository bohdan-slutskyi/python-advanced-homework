# AWS EC2 R25 — deployment

The project uses an existing Ubuntu 24.04 EC2 instance, m7i-flex.large
in eu-north-1, encrypted 30 GB gp3 EBS, IMDSv2 and termination protection.
Terraform defines the EC2, dedicated security group and imported existing
SSH public key. Terraform state and credentials remain outside Git.
The existing infrastructure does not need to be recreated.

## Local release — 9 December 2026

Local source release ad78273 adds WhiteNoise 6.12.0 and build-time collectstatic. HTTP Admin and static checks passed under runserver and Gunicorn; 177/177 MySQL tests and an independent 12-request demonstration (25/25 assertions) passed locally. The same source release is now deployed on the existing AWS EC2 isolated demo. MySQL regression 177/177 (43.353 s), HTTP scenarios 77/77 and 79/79, public HTTP 10/10, and private Admin login page/CSS/JS 3/3 passed. The original demonstration volume and its records were preserved. EC2 was running on 9 December for assessment availability. External authenticated Newman and cloud superuser login remain unverified. Earlier deployment evidence is retained below. Public read-only documentation address when the instance is running: http://13.48.205.144/api/docs/. Authentication uses the protected SSH forward, not public HTTP.

## Verified demonstration release — 8 December 2026

Source release `e979c70c22470987e50dc39074d4ad5674b92e1c`;
Git archive SHA-256 `e94de6eb1b7f68a8ad870523c18cac5bb0b0c41008d8a8aa8aaf5aac9046ca81`.
The same archive was verified on the Mac and EC2. AMD64 Docker image built
on the existing instance; this does not imply identical image hashes across
ARM64 and AMD64.

- Compose project: `lms271-aws-demo-0812`.
- Separate Docker volume: `lms271-aws-demo-0812_mysql_data`; database:
  `housing_rental_aws_demo_0812`. Original MySQL volume remains separate;
  its data were not copied, migrated, replaced or deleted.
- MySQL 8.4.13: 56 migrations; **177/177 tests PASS (43.056 s)**.
  Isolated test database was removed by the test runner.
  HTTP scenarios within the suite: 77/77 and 79/79.
- Django checks, migration checks, OpenAPI validation and Nginx syntax: PASS.
  Public HTTP 6/6; protected SSH-forward and 30 allowed anonymous card
  requests followed by 429 with Retry-After: PASS.
- Local Docker: 177/177, full Newman 46 requests / 106 assertions.
  A separate live authenticated AWS/Newman run is not yet verified.
- Seed 27120804: 6 synthetic users, 4 listings, 12 bookings, 4 reviews,
  16 search and 16 view events. Seed accounts are not provisioned for
  interactive password login. Use the prepared local demo for authenticated
  Postman examples until a fresh cloud fixture is explicitly prepared.
- Final state: EC2 stopped; original encrypted 30 GiB EBS retained.
  No new AWS resources. EBS storage can still incur charges.

## Restart the existing demonstration (no rebuild)

Only after approval of the cloud session and budget, verify the original
instance, CLI identity, SSH /32, new public IP and previously trusted SSH host
key. Do not start the old web/proxy services. Check that the demonstration
directory and existing image/volume are present. Update only
`DJANGO_ALLOWED_HOSTS` in the **demonstration** private environment to contain
localhost, 127.0.0.1 and the current public IPv4; preserve the other values.
Never print the environment file.

On the existing EC2:
```bash
cd /home/ubuntu/lms271-demo-e979c70-0812
docker compose -p lms271-aws-demo-0812 --env-file .env.aws \
  -f infra/aws-ec2-r25/compose.aws.yml \
  -f infra/aws-ec2-r25/compose.demo.override.yml config --quiet
docker compose -p lms271-aws-demo-0812 --env-file .env.aws \
  -f infra/aws-ec2-r25/compose.aws.yml \
  -f infra/aws-ec2-r25/compose.demo.override.yml up -d --no-build --wait
docker compose -p lms271-aws-demo-0812 --env-file .env.aws \
  -f infra/aws-ec2-r25/compose.aws.yml \
  -f infra/aws-ec2-r25/compose.demo.override.yml ps
```

The runtime override is retained on EC2, separate from the source archive.
Its configuration is documented below. Restart policy for the new services
is "no": EC2 Start alone does not start the demo. Public HTTP allows only
GET/HEAD schema and catalog; private API uses a verified SSH forward
127.0.0.1:28767 → EC2 127.0.0.1:18767. Never transmit passwords/JWT over
public HTTP. After checking, close the forward, Stop the same EC2 and
verify stopped, no public IP, original EBS attached.

### Demonstration runtime override

This is the non-secret runtime configuration applied over
[compose.aws.yml](compose.aws.yml). It is not a replacement for the
source Compose file. Reuse the retained private environment on EC2.
Do not start against a different or historical volume.

```yaml
services:
  db:
    restart: "no"
  web:
    restart: "no"
    ports: !override
      - "127.0.0.1:18767:8000"
  proxy:
    restart: "no"
  tests:
    profiles: ["test"]
    image: lms271-aws-demo-0812-web
    environment:
      DJANGO_SECRET_KEY: ${DJANGO_SECRET_KEY:?Required}
      DJANGO_DEBUG: "false"
      DJANGO_ALLOWED_HOSTS: localhost,127.0.0.1
      MYSQL_DATABASE: ${MYSQL_DATABASE:?Required}
      MYSQL_USER: root
      MYSQL_PASSWORD: ${MYSQL_ROOT_PASSWORD:?Required}
      MYSQL_HOST: db
      MYSQL_PORT: "3306"
      MYSQL_TEST_DATABASE: ${MYSQL_TEST_DATABASE:?Required}
    command: ["python","manage.py","test","tests","--noinput"]
    volumes:
      - ../../postman:/app/postman:ro
    networks:
      - backend
```

For a new isolated demonstration, use a unique project, volume, database
and loopback port, independent private environment, verified archive and
synthetic fixtures; check the rendered Compose configuration without
printing secrets. Enable the test profile when validating its configuration.
A verified backup and restore remain mandatory before migration of any
existing database; isolated demonstration is a different deployment scope,
not a migration of historical data.

## Historical results — 19–24 November 2026

19 November 2026: deployment, migrations and healthchecks passed;
public HTTP 16/16, authenticated HTTP/JWT via SSH forwarding 68/68.
21 November 2026: release f318e89 and migrations listings.0004 and
bookings.0004 deployed; existing data preserved, public HTTP 22/22,
isolated MySQL test suite 91/91. Full authenticated regression for this
updated release remains incomplete.

24 November 2026: local application regression passed on two MySQL
environments (123/123 in normal and reverse order), HTTP 62/62,
Postman 41 requests / 87 assertions. These are local results; the
code had not yet been deployed to EC2 at that date.
