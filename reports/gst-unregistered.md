# GST wording follows `GST_REGISTERED` (billing)

## What changed
- `GET /billing/v1/plans` returns `gst_registered` (from `GST_REGISTERED`) and `gst_inclusive` with the same value; both are part of the ETag.
- A bill of supply, and a credit note against one, prints no GSTIN of the supplier or the recipient, even if one is stored or configured.
- `runbooks/razorpay-test-mode.md` and `.env.example`: what an unregistered seller sets.
- The default is unchanged (`GST_REGISTERED=true`), so development behaves as before.

## Tests
`tests/unit`, `tests/property`, `tests/test_health.py`: 523 passed, 6 skipped. ruff, mypy and import-linter clean.
Not run: `tests/integration` (they need containers, which are stopped).

## For the chartered accountant or lawyer to confirm
Wording printed with `GST_REGISTERED=false` (none of it was changed or decided here):

PDF, bill of supply:
1. Title: "Bill of supply"
2. Number series `BS/<financial year>/000001` (simulation: `SB/…`)
3. Field labels: "Number", "Date", "Service period", "Supplier", "Recipient", "State: …", "Place of supply: …"
4. Table headings: "#", "Description", "SAC" (value 998319), "Qty", "Taxable value (INR)"
5. Totals rows: "Taxable value", "Total (INR)", "Amount in words: …" (no tax rows)
6. "Bill of supply: no tax is charged on this document."
7. "Computer-generated document; no signature required."
8. Line text: "GranthanAI <Plan> · monthly|yearly · <from> – <to>" or "GranthanAI credits top-up"

PDF, credit note against a bill of supply:

9. Title "Credit note", series `CN/<financial year>/000001` (simulation: `SC/…`; the same series a registered seller uses)
10. "Against invoice BS/… dated …" (the word "invoice" for a bill of supply)
11. It also prints "Bill of supply: no tax is charged on this document.", and the line "Credit note against BS/… · <reason>"

Simulation only:

12. Watermark "SIMULATED - NOT A TAX INVOICE"

Emails:

13. Subject "Bill of supply BS/… from GranthanAI"; body "The bill of supply is attached as a PDF (…)." and "Manage your plan and invoices"
14. If the PDF is missing on the last attempt: "Your receipt will be available in Settings → Billing"
15. Refund email: "Credit note: CN/… (attached as a PDF)."

Error messages a customer or organisation admin could see in unusual cases (they still say GST):

16. "is not a GST state code", "unknown GST state code", "a valid GST state code is required", "org-service has no valid GST state code for the organisation", "the organisation has no GST state code on record"

Questions, not wording:

17. The gateway's GST on its own fee is still posted to `asset:gst_input`. An unregistered seller cannot normally claim input credit: should it be booked as an expense instead?
18. Are "Taxable value", "SAC", "Place of supply" and the separate `CN` series right on an unregistered seller's documents?
19. Is the supplier name and address right? Set `SUPPLIER_LEGAL_NAME` and `SUPPLIER_ADDRESS`; the default name is "GranthanAI" and the address is empty.

PDFs already stored are not re-rendered when the setting changes.
