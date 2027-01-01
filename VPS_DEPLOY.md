# XTRA TRADE PRO — VPS deployment

Railway is not required. The worker can run as a Docker Compose service on an always-on Linux VPS.

## Why a VPS

The worker continuously scans Binance and MEXC and stores its SQLite database under `XTRA_DATA_DIR`. Use a host with persistent disk and no automatic sleep. Do not use a free web host that sleeps or discards local storage.

## Suggested minimum

- Ubuntu 24.04 LTS (or another supported Ubuntu LTS)
- 2 vCPU, 4 GB RAM, 40 GB SSD/NVMe
- Persistent disk and provider snapshots/backups
- Public IPv4 and a domain/subdomain for HTTPS

## Deploy

1. Create the VPS and point an `A` DNS record (for example `api.example.com`) to its public IPv4.
2. Install Docker Engine and the Docker Compose plugin using Docker's official Ubuntu instructions.
3. Clone this repository and check out branch `xtra-auto-execution-safety`.
4. Copy `.env.vps.example` to `.env`; set `XTRA_DOMAIN` and generate a unique `XTRA_APP_TOKEN`. Never commit `.env`.
5. Keep `XTRA_LIVE_TRADING=0` and `XTRA_MANUAL_TPSL_ENABLED=0`.
6. Start with `docker compose -f docker-compose.vps.yml up -d --build`.
7. Check `docker compose -f docker-compose.vps.yml ps` and `docker compose -f docker-compose.vps.yml logs --tail=100 worker`.
8. Verify `https://YOUR_DOMAIN/health`, then verify authenticated app endpoints from the Android app.
9. In XTRA TRADE PRO open **Ayarlar → Bulut sunucu adresi**, enter `https://YOUR_DOMAIN`, and save it. The app stores this endpoint on the device and sends market-data requests directly to the configured HTTPS worker; the worker's CORS policy allows the app's required headers.

The Compose file keeps SQLite in the named `xtra_data` volume and restarts the worker after host/container restarts. Caddy obtains and renews HTTPS certificates automatically after DNS and firewall setup.

## Firewall and secrets

- Allow inbound TCP 22 only from trusted admin IPs where possible.
- Allow inbound TCP 80 and 443 for certificate issuance and HTTPS.
- Do not expose worker port 8080 directly to the internet.
- Use a unique high-entropy `XTRA_APP_TOKEN`; keep it out of Git and logs.
- If MEXC credentials are configured, use the narrowest permissions needed, enable the exchange IP whitelist for the VPS address, and never place secrets in the APK or repository.
- Keep live order switches disabled. A deployment does not authorize real orders; any future order must remain behind the app's explicit confirmation flow.

## Backups and rollback

Back up the `xtra_data` Docker volume regularly to storage outside this VPS. Test restoring a backup before relying on it. Keep the previous image/release available for rollback. Do not delete the Railway database until the VPS database has been copied and verified.

## Important limitation

The Android dashboard now has a configurable cloud endpoint under Settings, so after VPS deployment the app can be pointed to the new HTTPS host without hard-coding Railway into the dashboard. The endpoint is stored locally on that device.

This repository change prepares the deployment path only. It does not create a VPS, configure DNS, migrate Railway's existing database, or transfer MEXC credentials. Those steps require access to the provider account and explicit handling of secrets.
