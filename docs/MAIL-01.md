# MAIL-01 · Transactional mail

The product owner approved D1 C, D2 A and D3 A. Independent review, hosted
CI, live delivery checks and Alpha acceptance for MAIL-01 remain open.

## D1 C · Sender

Each message uses the verified provider resolved for its department. Managed
mail shares the configured system Brevo or SMTP sender across categories.
Department SMTP keeps its own sender and eligibility rules. No configuration
is migrated. Follow the [sender change procedure](administrator-guide.md#alpha-brevo-sender)
and [tracking checks](operations.md#brevo-privacy-checks-for-member-mail).

## D2 A · Subjects

| Purpose | Standard subject |
| --- | --- |
| Privacy access | FireDash – Datenschutzportal – Persönlicher Anmeldelink |
| Report access | FireDash – Einsatzberichte – Persönlicher Anmeldelink |
| Feedback | FireDash – Feedback – Neue Rückmeldung |
| Invitation | FireDash – Datenschutzportal – Einladung |
| Confirmation | FireDash – Datenschutzportal – Bestätigung deiner Entscheidungen |

The last two rows illustrate recommended wording. The builder retains blank
initial fields and stores authored text. The 255-character limit applies to
that text. The final header may be longer by the category prefix, without
truncation. A leading FireDash prefix with a separator or the full category
prefix is normalized once. Interior FireDash mentions remain. Header controls
are rejected. Keep sensitive information out of authored subjects.

The invitation review and its digest use the effective subject and complete
plain body along with the existing sender, configuration, publication and
recipient plan. Review again after changes. Published versions and historical
evidence retain their original wording.

## D3 A · Alternatives

One send carries complete plain text and escaped German HTML. Only an explicit
canonical HTTPS destination gets an anchor. Both versions use the same URL.
Access links require confirmation and remain single-use for 60 minutes.
Invitation and confirmation use the public department portal. Confirmation
retains the evidence-derived UTF-8 text/plain attachment
`Datenschutzinformationen.txt`. Feedback contains only administrative guidance.

Brevo receives textContent and htmlContent together. SMTP nests
multipart/alternative inside multipart/mixed when attachments are present.
Rendering uses in-memory values with no additional queries, grants, stored
bodies, provider calls or retries. Use the [controlled acceptance checklist](acceptance.md#mail-01).
