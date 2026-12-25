# XTRA TRADE PRO — Termux MEXC read-only bridge

This component is deliberately read-only. It does not contain order-create, cancel, leverage-change, transfer, or withdrawal calls. Live trading remains disabled.

## Requirements
- Termux with Python 3
- A MEXC Futures API key with the minimum read permissions required by the account-assets and open-positions endpoints.
- Do not enable withdrawal permission. Do not paste API credentials into ChatGPT, the dashboard, GitHub, or screenshots.

## Install and run
From Termux:

```sh
pkg update -y
pkg install python -y
git clone -b xtra-trade-pro https://github.com/baykan34-jpg/Mexckontrol2.git
cd Mexckontrol2
```

Enter credentials only into the local Termux shell (input is hidden):

```sh
read -s -p "MEXC Access Key: " MEXC_ACCESS_KEY; echo
export MEXC_ACCESS_KEY
read -s -p "MEXC Secret Key: " MEXC_SECRET_KEY; echo
export MEXC_SECRET_KEY
export XTRA_LOCAL_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
python termux/mexc_readonly.py
```

Keep the Termux session open while using the bridge. The service binds only to 127.0.0.1 and requires the generated bearer token for account/position data. The token is held in the current shell; restarting Termux requires setting it again.

## Local endpoints
- `GET http://127.0.0.1:8765/health` — health status, no credentials.
- `GET /account` — Futures account assets (Bearer token required).
- `GET /positions` — open positions (Bearer token required).
- `GET /snapshot` — account plus positions (Bearer token required).

Example authenticated check from the same Termux session:

```sh
curl -H "Authorization: Bearer $XTRA_LOCAL_TOKEN" http://127.0.0.1:8765/snapshot
```

## Safety notes
- API base URL is `https://api.mexc.com`.
- Signed GET requests use sorted query parameters and HMAC-SHA256 over access key + millisecond timestamp + query string.
- This is an initial connectivity/read-only milestone, not an automated trading bot and not a profit guarantee.
- Do not enable real orders until permissions, contract sizing, one-way/hedge position mode, isolated margin, order reconciliation, and exchange-side stop-loss/take-profit behavior have been independently tested.
