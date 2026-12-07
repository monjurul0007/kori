# Deploying Kori

Every merge to `main` deploys to production through [`deploy.yml`](../.github/workflows/deploy.yml).
Hosting is Google Cloud Run (Singapore) with Neon Postgres (Singapore), see
[ADR-0005](adr/0005-hosting.md). This page is the runbook.

## What a deploy does

1. **Gate.** The merged PR must have a green `ci-passed` check of the `ci` workflow (lint, then api-ci and web-ci, then e2e, then build-image).
2. **Build once** and push `ghcr.io/monjurul0007/kori:<sha>` and `:main`, plus the same image to
   Artifact Registry (Cloud Run can't pull from GHCR directly).
3. **Migrate** with the one-off Cloud Run job `kori-migrate` (`alembic upgrade head`).
   If it fails, the deploy stops and the previous revision keeps serving.
4. **Deploy** the new revision (`min-instances=0`, 512 MiB, `WEB_CONCURRENCY=1`).
5. **Smoke test** `/api/v1/healthz` and `/`.

Only one deploy runs at a time (`concurrency: deploy-production`).

**Migrations stay backward-compatible for one release (expand, then contract).** The old revision
keeps running against the migrated schema during a deploy and after a rollback, so add columns and
tables first, and drop or rename them in a later release.

## First-time setup

1. **Neon.** Create a project (Singapore, Postgres 16). Run `CREATE EXTENSION vector;`. Copy the
   **direct (non-pooled)** connection string, because migrations and `pg_dump` don't work reliably
   through a pooler. Convert it to the SQLAlchemy form:
   `postgresql+psycopg://USER:PASS@HOST/DB?sslmode=require`.
2. **Google Cloud.**
   - Create a project, enable Cloud Run, Artifact Registry and IAM Credentials. Set a budget alert
     of a few dollars.
   - Create a Docker Artifact Registry repository named `kori` in `asia-southeast1`. Add a cleanup
     policy that keeps the 10 most recent versions.
   - Create a deploy service account with `roles/run.admin`, `roles/artifactregistry.writer` and
     `roles/iam.serviceAccountUser` (on itself and on the Cloud Run runtime account), and
     `roles/storage.objectCreator` **and** `roles/storage.objectViewer` on the backup bucket.
     `gcloud storage cp` needs `storage.objects.get` on the destination, which `objectCreator`
     lacks, so the upload fails with a 403 without the viewer role. Don't use `objectUser` or
     `objectAdmin`: they can delete, and a leaked deploy credential could then wipe the backups.
   - Create a Workload Identity Pool and GitHub provider whose attribute condition allows only
     `assertion.repository == 'monjurul0007/kori'` and `assertion.ref == 'refs/heads/main'`.
     Let that principal impersonate the deploy service account.
3. **Backup bucket.** Create a private bucket (uniform access, public access prevented) with a
   lifecycle rule that deletes objects after 30 days. Generate an age key pair with
   `age-keygen -o kori-backup.key` and keep the private key **outside** the repo (password manager).
4. **GitHub `production` environment** (Settings → Environments). Optionally add yourself as a
   required reviewer to approve each deploy.

   | Kind | Name | Value |
   |---|---|---|
   | Secret | `KORI_DATABASE_URL` | the string from step 1 |
   | Variable | `KORI_APP_ORIGIN` | `https://kori-<project-number>.asia-southeast1.run.app` |
   | Variable | `GCP_PROJECT_ID`, `GCP_REGION` (`asia-southeast1`) | |
   | Variable | `GCP_WORKLOAD_IDENTITY_PROVIDER`, `GCP_SERVICE_ACCOUNT` | from step 2 |
   | Variable | `BACKUP_BUCKET`, `BACKUP_AGE_RECIPIENT` | bucket name; the age **public** key |
   | Variable (optional) | `CLOUD_RUN_SERVICE` | defaults to `kori` |

   `KORI_APP_ORIGIN` must be set before the first deploy because the app refuses to start in
   production without it. The Cloud Run URL is predictable: service name, project **number**, region.
5. **Make the GHCR package private or public** as you like. CI pushes with the workflow token.
6. Merge a change to `main`, or run the `deploy` workflow manually.
7. **Create the production user** (see below).

## Create the production user

`kori create-user` prompts for the password, so it needs a terminal. From your machine, with the
direct connection string exported as `KORI_DATABASE_URL` and `KORI_ENV=production`:

```bash
docker run --rm -it -e KORI_ENV=production -e KORI_APP_ORIGIN -e KORI_DATABASE_URL \
  --entrypoint kori ghcr.io/monjurul0007/kori:main create-user --email you@example.com --name "Your Name"
```

Don't run `kori seed` against production; it refuses unless `--i-know-this-is-prod` is passed.

## Roll back

Fastest, no build: shift traffic to the previous revision.

```bash
gcloud run revisions list --service kori --region asia-southeast1
gcloud run services update-traffic kori --region asia-southeast1 --to-revisions=<previous-revision>=100
```

Or redeploy an older commit: run the `deploy` workflow manually with `ref` set to its SHA. It
rebuilds and re-runs the gate, migrations (a no-op for an older schema-compatible build) and smoke test.
Never roll back across a migration that dropped something; that is why migrations are expand-then-contract.

## Backups and restore

`backup.yml` runs nightly and uploads an age-encrypted `pg_dump` to the private bucket. Neon's own
point-in-time restore is a second line of defence only. To restore into a scratch database:

```bash
gcloud storage cp gs://<bucket>/kori-<timestamp>.dump.age .
age -d -i kori-backup.key kori-<timestamp>.dump.age > kori.dump
createdb kori_restore   # a scratch database, never production
pg_restore --no-owner -d kori_restore kori.dump
psql kori_restore -c 'SELECT count(*) FROM transactions;'
```

## Scheduled jobs (recurring rules)

[`jobs-tick.yml`](../.github/workflows/jobs-tick.yml) calls `POST /internal/jobs/tick` every day at
00:10 in Dhaka (18:10 UTC) and on demand (Actions → `jobs-tick` → Run workflow). The tick creates
the transactions of every recurring rule that is due, once each: a second call, a retry or an
overlapping run creates nothing new ([ADR-0006](adr/0006-background-jobs.md)). If a cron is late or
missed, the next time you open the app catches up. A deleted occurrence is skipped, never recreated.
If `KORI_JOB_TOKEN` or `KORI_APP_ORIGIN` is missing, the workflow fails at once with an error that
names it; a 401 or 404 from the endpoint is not retried.

**Set up once.** Create the token, then store it as the environment **secret** `KORI_JOB_TOKEN` in
the `production` GitHub environment (the same value reaches Cloud Run on the next deploy):

```bash
openssl rand -base64 32   # at least 32 characters; never commit it or paste it into a chat
```

Like `KORI_DATABASE_URL`, the token reaches Cloud Run as a plain environment variable written by
`deploy.yml`, not as a Secret Manager reference. ADR-0006 says "Cloud Run secret"; this is the same
mechanism the app already uses for its other secret, and moving both to Secret Manager would be its
own card.

Without it the endpoint answers 404 and the workflow fails, so recurring rules only catch up when
you open the app. Run the workflow once by hand after the deploy and check the JSON it prints
(`created`, `failed`, `previous_run_at`). Run it a second time: `created` must be `0`.

**Rotate.** Generate a new value, update the `KORI_JOB_TOKEN` environment secret, run the `deploy`
workflow, then run `jobs-tick` once to confirm a 200. Between the deploy and the secret update a tick
gets a 401, which is harmless.

## Rotate secrets

- **Database password:** reset it in Neon, update the `KORI_DATABASE_URL` environment secret, then
  run the `deploy` workflow (the new value reaches Cloud Run only on deploy).
- **Job token:** see [Scheduled jobs](#scheduled-jobs-recurring-rules).
- **Backup key:** generate a new age pair, update `BACKUP_AGE_RECIPIENT`. Keep the old private key
  until the old dumps have expired.
- There is no stored Google key to rotate: CI uses OIDC.

## Measurements (to fill in by the owner)

Not measured yet. Record the first request after idle on a phone over 4G from Dhaka, a warm
request, and the date. ADR-0005 says to fall back to the Oracle VM if the cold path is over about 5 s.

| Date | Network | Cold (first open after idle) | Warm |
|---|---|---|---|
| | | | |
