#!/usr/bin/env bash
# Smoke-test the API against a running dev server with seeded data (demo/demo login).
# Usage: scripts/api_smoke.sh [base_url]   (default http://127.0.0.1:8000)
set -euo pipefail
B="${1:-http://127.0.0.1:8000}/api"
RUN="$(date +%s)"
c() { curl -s -u demo:demo -H 'Content-Type: application/json' "$@"; }
code() { c -o /dev/null -w '%{http_code}' "$@"; }

ENTRY='{"entry_date":"2025-12-15","memo":"Buy shop stools","reference":"R-77",
  "lines":[{"account":"6800","debit":"249.99"},{"account":"1000","credit":"249.99"}]}'
OTHER='{"entry_date":"2025-12-15","memo":"Buy shop stools","reference":"R-77",
  "lines":[{"account":"6800","debit":"250.00"},{"account":"1000","credit":"250.00"}]}'

echo "create:            $(code -H "Idempotency-Key: stools-$RUN" -d "$ENTRY" "$B/entries/") (want 201)"
echo "replay same key:   $(c -H "Idempotency-Key: stools-$RUN" -d "$ENTRY" -D - -o /dev/null "$B/entries/" \
  | tr -d '\r' | grep -iE '^HTTP|^idempotent' | tr '\n' ' ') (want 200 + replayed)"
echo "same key, new body: $(c -H "Idempotency-Key: stools-$RUN" -d "$OTHER" "$B/entries/")"
echo "no key:            $(c -d "$ENTRY" "$B/entries/")"
echo "unbalanced:        $(c -H "Idempotency-Key: bad1-$RUN" -d '{"entry_date":"2025-12-15","memo":"x",
  "lines":[{"account":"6800","debit":"10.00"},{"account":"1000","credit":"9.99"}]}' "$B/entries/")"
echo "sub-cent amount:   $(c -H "Idempotency-Key: bad2-$RUN" -d '{"entry_date":"2025-12-15","memo":"x",
  "lines":[{"account":"6800","debit":"10.005"},{"account":"1000","credit":"10.005"}]}' "$B/entries/")"
echo "closed period:     $(c -H "Idempotency-Key: bad3-$RUN" -d '{"entry_date":"2025-11-15","memo":"late",
  "lines":[{"account":"6800","debit":"1.00"},{"account":"1000","credit":"1.00"}]}' "$B/entries/")"

ID=$(c -H "Idempotency-Key: stools-$RUN" -d "$ENTRY" "$B/entries/" | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
echo "reverse #$ID:       $(code -d '{"entry_date":"2025-12-16"}' "$B/entries/$ID/reverse/") (want 201)"
echo "reverse again:     $(c -H "Idempotency-Key: rev2-$RUN" -d '{"entry_date":"2025-12-17"}' "$B/entries/$ID/reverse/")"

c "$B/reports/trial-balance/?as_of=2025-12-31" | python3 -c 'import sys,json;d=json.load(sys.stdin);print("trial balance:    ",d["total_debits"],"=",d["total_credits"],"balanced:",d["balanced"])'
c "$B/reports/balance-sheet/?as_of=2025-12-31" | python3 -c 'import sys,json;d=json.load(sys.stdin);print("balance sheet:    ",d["assets"]["total"],"=",d["total_liabilities_and_equity"],"balanced:",d["balanced"])'
c "$B/reports/income-statement/?start=2025-01-01&end=2025-12-31" | python3 -c 'import sys,json;d=json.load(sys.stdin);print("P&L 2025:         income",d["income"]["total"],"expenses",d["expenses"]["total"],"net",d["net_income"])'
ACCT=$(c "$B/accounts/" | python3 -c 'import sys,json;print([a["id"] for a in json.load(sys.stdin) if a["code"]=="1000"][0])')
c "$B/accounts/$ACCT/ledger/?start=2025-12-01&end=2025-12-31" | python3 -c 'import sys,json;d=json.load(sys.stdin);print("cash, Dec 2025:    opening",d["opening_balance"],"closing",d["closing_balance"],"postings",len(d["postings"]))'
echo "unauthenticated:   $(curl -s -o /dev/null -w '%{http_code}' "$B/accounts/") (want 401)"
