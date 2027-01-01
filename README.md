# XTRA TRADE PRO

Android WebView dashboard for exchange market data and trading signals.

## Safety defaults
- Real order execution is disabled by default.
- Signals are informational; manual confirmation is required before any exchange action.
- The cloud worker validates directional stop-loss and take-profit values before creating a trade intent.
- Default leverage display: 10x.

## Build
The Android debug APK is built by the GitHub Actions workflow `.github/workflows/build-apk.yml` and published as the `XTRA-TRADE-PRO-APK` workflow artifact.
