# Bank transfer – setup & go-live checklist

## Render environment variables
Required: `PAYSTACK_SECRET_KEY` (sk_test_… for testing, sk_live_… for real money), `DATABASE_URL`, `JWT_SECRET_KEY`, `SECRET_KEY`.
Optional: `BANK_TRANSFER_ENABLED` (false = kill switch), `BANK_TRANSFER_MIN/MAX/DAILY_LIMIT`,
`BANK_TRANSFER_FEE_TIER1/2/3` (what users pay: 30/50/80), `PAYSTACK_TRANSFER_FEE_TIER1/2/3` (what Paystack charges you: 10/25/50 – verify against Paystack's current pricing),
`BANK_TRANSFER_REVIEW_MINUTES` (30), `BANK_TRANSFER_SKIP_VERIFY_CODES`.
The secret key lives only on the server; the Android app never sees it.

## Paystack dashboard
1. Business must be a registered (not "Starter") business, with Transfers available.
2. Developers → Transfer approvals → untick "Confirm transfers before sending" (OTP). Otherwise every transfer is refunded and flagged.
3. Developers → API Keys & Webhooks → Webhook URL: `https://<your-render-url>/api/payment/webhook` (test and live separately).
4. Fund your Paystack balance (transfers + fees are paid from it).
5. If IP whitelisting is on, Render's outbound IPs must be allowed (or leave it off).
