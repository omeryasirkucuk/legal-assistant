# Deploying legal.folonto.com

The Oracle ARM VM also hosts the Defter stack. Legal Assistant uses its own Compose project,
Postgres volume, Cloudflare Tunnel and S3 bucket. The only Legal port mapped on the VM is
`127.0.0.1:3100`. Cloudflare forwards `legal.folonto.com` to that port over the tunnel.
The proxy redirects HTTP to HTTPS. Postgres and the API are reachable within the Compose network.

## Configure and release

Place the checkout at `/opt/legal-folonto` with Docker, Docker Compose and the Buildx plugin installed.
On the Ubuntu VM, install the plugin with `sudo apt-get install docker-buildx`. Copy
`deploy/.env.example` to `deploy/.env` with mode 600. Set a random hex Postgres password,
an independent random session secret, and an independent 32-byte URL-safe base64 document
encryption key. Save a recovery copy of the encryption key separately. For a fresh database,
use a strong private `INVITE_CODE` to register the first administrator, then remove the
bootstrap code from the environment. Create single-use, email-bound codes for additional
users in **Yönetim paneli → Yeni kullanıcı daveti**.

Enable S3 Block Public Access for the bucket. Give the API identity permission to get, put
and delete only objects under the bucket's `sealed/` prefix. Keep the bucket, associated
object keys and document key consistent with the database backups. S3 is the production
document store. Keep the production configuration and bucket out of local development.

Install the tunnel configuration below before the first release. Run the release script
from the repository root on the VM:

```sh
sudo bash deploy/release.sh
```

The script locks the release, saves the currently healthy API and web images,
builds the new images, migrates the database and starts the stack. It indexes
the core statutes if readiness requires it. After the local health and public health,
readiness and sign-in checks pass, it keeps the previous serving pair as `:rollback`,
removes unused older Folonto API and web images
and expires unused cache from the VM's default Docker builder, targeting 1 GB of total cache.
It protects images attached to containers, the new images and the previous serving pair.
The PostgreSQL and model volumes stay in place.

To run the same verified cleanup against an existing release on the Oracle VM:

```sh
sudo bash deploy/release.sh --cleanup-only
```

For a rollback where the database schema still supports the previous release, tag the
saved `legal-folonto-api:rollback` and `legal-folonto-web:rollback` images as `:latest`,
run Compose with `up -d --no-build api web` using the production env file and Compose file,
and verify the endpoints below. For a schema rollback, follow the matching database recovery plan.

The first corpus run downloads the embedding model. Later runs use its separate cache volume.
The release indexes the core statutes (laws and regulations) only if readiness requires it;
readiness gates on the core laws alone, so extending or refreshing just the regulations is a
separate background run, safe to repeat and skipping regulations it cannot split:

```sh
sudo docker compose --env-file deploy/.env -f deploy/compose.yml run -d --name regulation-sync \
    api python -m legal_api.corpus.statutes --regulations
```

With the current OpenRouter connection,
inference can send request and document excerpts to the model provider. See
[Client data protection](PRIVACY.md) to configure a protected deployment.

## Legislation title directory

The release runs the title sync after the database migration and before switching to the
new API image. The existing service keeps serving throughout the initial crawl. Bedesten
lists roughly 21,000 titles across 12 categories at no more than 20 per page. Allow the
release time for the sequential requests, their two-second interval and any cooldowns.
The Official Gazette archive fills the recent publication gap and supplies daily updates.

A page or issue and its checkpoint commit together. Re-running the release after a source
failure resumes from the last committed checkpoint. In development, the same command can
be run from `services/api` using the local database.

```sh
uv run --locked python -m legal_api.corpus.instrument_registry
```

Use `--type KANUN` or `--type KKY` to validate one Bedesten category locally. The release
runs the full directory sync. The API checks for daily updates in its existing process and
shares the live source gateway. Public-source sync is disabled in protected mode.

`instrument_registry` stores titles, identifiers, publication details and source links.
Only the normalized title expression is indexed with trigrams. Text is fetched when
requested. Official Gazette fallback citations identify the first publication and preserve
its issue link. See [the source and regression measurements](QUALITY-BASELINE.md#paket-2-sonrası).

## Decision archive

The local decision archive is loaded once per environment, separately from the release,
and the API stays live throughout. Copy the parquet shards of the public Court of
Cassation dataset (Hugging Face `mrfg/turkish-court-decisions`, CC0) to
`/opt/legal-folonto/var/corpus/raw/yargitay/`, then run the ingest as a one-off Compose
task with the shards mounted read-only (the Compose file mounts no host paths itself):

```sh
sudo docker compose --env-file deploy/.env -f deploy/compose.yml run -d --name caselaw-ingest \
    -v /opt/legal-folonto/var/corpus:/corpus:ro \
    api python -m legal_api.corpus.ingest /corpus/raw/yargitay/train-00015-of-00017.parquet \
        /corpus/raw/yargitay/train-00016-of-00017.parquet \
        --chamber "1. Hukuk Dairesi=2800,...,Hukuk Genel Kurulu=1274" \
        --chamber "1. Ceza Dairesi=1400,...,Ceza Genel Kurulu=705" \
        --topic "kira,tahliye,icra,iflas,işe iade,kıdem,ibra,tüketici,ayıp,nafaka,velayet,boşanma,mal rejimi,inşaat,geçici kabul,ruhsat,tazminat,trafik,taşeron,sözleşme,tapu,mülkiyet,kat mukabili,arsa,faiz,hırsızlık,yaralama,dolandırıc,uyuşturuc,gücü kötüye,tehdit,hakaret,tck"
```

Then embed the new chunks (fills only chunks whose embedding is NULL):

```sh
sudo docker compose --env-file deploy/.env -f deploy/compose.yml run -d --name caselaw-embed \
    api python -m legal_api.corpus.embed
```

Both print per-batch progress (`docker logs -f caselaw-ingest` / `caselaw-embed`), are safe
to stop, and resume by re-running the same command: decisions already present are skipped
and only missing embeddings are computed. Remove the finished one-off containers
(`docker rm caselaw-ingest caselaw-embed`) afterwards. Keep the database below 10 GB and
re-check a vector search's latency with `EXPLAIN ANALYZE` whenever the archive grows
steeply.

## Route and verify

Install `deploy/cloudflared.yml` at `/etc/cloudflared/legal-folonto.yml`, the existing tunnel's
credentials at `/etc/cloudflared/legal-folonto.json` (root-only mode 600), and
`deploy/legal-folonto-tunnel.service` under `/etc/systemd/system`. Set the config's tunnel field
to the tunnel UUID if the connector only has its JSON credentials. Enable the service and link
the proxied Cloudflare DNS record for `legal.folonto.com` to the tunnel UUID.

```sh
curl -fsS -H 'Host: legal.folonto.com' http://127.0.0.1:3100/api/health
curl -fsS https://legal.folonto.com/api/health
curl -fsS https://legal.folonto.com/api/ready
```

Verify an authenticated upload, byte-for-byte download, and deletion with a synthetic file.
Check the browser uses `/api` for same-origin requests. Confirm readiness after indexing.
