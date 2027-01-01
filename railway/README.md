# XTRA TRADE PRO — Railway cloud service

This commit adds a deployable health-checked service scaffold only. It is NOT an automated trading bot and cannot place orders.

## Railway service settings
- Source: this repository
- Branch: xtra-trade-pro
- Root Directory: /
- Dockerfile: railway/Dockerfile
- Healthcheck path: /health
- Restart policy: ON FAILURE

## Required before any trading implementation
1. Confirm the official MEXC Futures API host, signing rules and account mode.
2. Implement a server-side scanner and strategy independently of the APK.
3. Persist idempotency keys and order/position state in durable storage.
4. Reconcile fills and open positions with MEXC.
5. Attach position-level TP/SL after fill and verify it via the TP/SL open-orders endpoint. If protection cannot be verified, close or freeze the position according to a tested policy.
6. Add strict limits, kill switch, rate limiting, audit logs and paper-trading tests.
7. Keep XTRA_LIVE_TRADING=0 until all checks pass.

## Secrets
Only add MEXC_ACCESS_KEY and MEXC_SECRET_KEY as Railway service variables after the engine is independently audited. Never commit them or place them in the Android APK. Do not set XTRA_LIVE_TRADING=1 for this scaffold.
