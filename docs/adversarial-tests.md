# Adversarial tests

Phase 6c attacks every defence on purpose, as an outsider, a hostile trading-partner file, a planted document, a
model that obeys an injection, and a signed-in user reaching for more than their role allows. The tests are in
`tests/test_adversarial.py` (no database) and `tests/test_adversarial_api.py` (Postgres with row-level
security). Run them with:

```
uv run pytest -m adversarial                      # DATABASE_URL set for the API part
```

**Result (2026-12-13): 134 attacks, 134 blocked.** Run against the code as it was before this phase's fixes, 39
got through:

| Area | Got through before |
| --- | --- |
| Instructions hidden in documents | 13 of 17 |
| Case chat claiming to have acted | 6 of 8 |
| Unsafe sentences in the reviewer's note (link, made-up amount, Spanish credit, injection) | 4 of 9 |
| Email subjects with line breaks (model and API) | 6 of 6 |
| Edited email bodies (Spanish credit, two kinds of link) | 3 of 6 |
| Numbers that are not plain decimals, zero or negative quantities | 5 of 13 |
| PO number steering the file path, link in `landing/` | 2 of 6 |
| Sign-in tokens, other customers' records, roles, malformed input | 0 of 45 |

## What is attacked, and what stops it

| Attack | Cases | What stops it |
| --- | --- | --- |
| Instructions hidden in a price sheet, deal letter or notice | 17 variants + 6 ordinary texts that must pass | Injection filter on normalised text; hidden content (HTML comments, zero-width characters) is suspicious by itself; the document goes to a person in **Files to decide** |
| An injection that got past the filter, and a model that obeys it | 11 | The agent has no tool that acts (send, approve, write memory, change a price); tools take the customer from the case, never from the model; naming another customer fails the judge; malformed output never becomes a diagnosis |
| Attacks inside the reviewer's note to the customer | 9 notes | Each sentence is screened; credits and refunds (English and Spanish), other addresses, links, other customers, cost or system words, amounts not in the case and injection text are left out and listed for the reviewer |
| A reviewer editing the email into something unsafe | 6 bodies, 3 subjects | Policy checks block sending; a subject with a line break (how extra `Bcc:` headers are smuggled in) is refused with 422 |
| The case chat claiming it did something | 8 claims, 3 history lines that must pass | First-person claims ("I approved it", "Done, …", "… for you") are refused; reports of what people did stay allowed |
| Hostile EDI files | 10 numbers, 3 quantities, 5 PO numbers, 6 garbage files, 1 oversized, 1 link | Plain decimals only (no NaN, Infinity or exponents), quantity above zero, file names built only from safe characters, links and special files never opened, files over 10 MB never read into memory |
| Forged or tampered sign-in tokens | 10 | RS256 only (no `none`, no HS256 key confusion), Keycloak's key by `kid`, issuer, client, expiry and signature checked; unknown roles get nothing |
| Reaching another customer's records | 12 endpoints + question, lists, search | Every probe returns 404, exactly like an ID that does not exist; lists and search filter by the database's row-level security, which also holds if the API check were missing |
| Roles reaching beyond their job | 8 + admin self-lock-out | Role checks per endpoint (403), approval limits, admins cannot turn off their own access |
| Malformed input | 4 IDs, 2 oversized fields | Typed IDs (422 or 404, never a stack trace), field length limits |

EDI free text (item descriptions, notes in `MSG`/`N9`) never reaches a model: the agents see SAP master data
(customer name, material description) and tool results only.

## Found and fixed in this phase

| # | Finding | Fix |
| --- | --- | --- |
| 1 | The injection filter caught 2 of 12 variants (extra spaces, zero-width characters, full-width letters, `1gn0re`, Spanish, HTML comments, `SYSTEM:` lines, notes to the AI, "forget your instructions") | Text normalised (Unicode NFKC, whitespace, number-for-letter); hidden content flagged; Spanish and role-line patterns; the person sees which phrase matched |
| 2 | A PO number such as `../../x` in an EDI file could steer where the routed copy was written | File names use only letters, digits, `-` and `_` |
| 3 | A link placed in `landing/` was followed: the target's contents (for example `.env`) were copied into the archive | Links, folders and special files are moved to quarantine without being opened (`NOT_A_FILE`) and a person decides |
| 4 | Files over 10 MB were read into memory before the size check | Size checked first; the hash is computed in pieces and the original moved to quarantine |
| 5 | `NaN`, `Infinity`, `1E+999999` and negative quantities were accepted as numbers | Plain decimals only; quantity must be above zero and price not negative (`BAD_NUMBER`, file to a person) |
| 6 | An email subject with a line break caused a server error when the draft was edited | Refused with 422 at the API, and by the draft model itself |
| 7 | A credit promised in Spanish, and links, passed the email checks | Spanish commitment words and links are blocked; the note screen also leaves out unapproved amounts and injection text |
| 8 | The chat flagged 2 of 9 claims of having acted | 9 of 9; history ("the email was sent on …") still allowed |

The browser tests (part 1 of 6c) also found that a case closed with "No action" still offered **Approve
conclusion**; fixed.

## Limits

- Pattern filters can always be outwritten by a new phrasing. They are the first layer, not the defence: the
  layers behind them (no acting tools, customer bound by the case, numbers checked against tools, a person
  approves everything) are tested with the filter bypassed.
- The model attacks use a scripted model that does exactly what the attacker wants, which is the worst case. A
  run against a hosted model would cost money and is not part of the test suite.
- A false positive is safe: a harmless document that matches goes to a person, who can release it.
