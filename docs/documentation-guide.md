<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Maintaining the documentation

Document the supported system for administrators, operators, integration
developers, contributors and reviewers. Keep Markdown alongside the code,
readable on GitHub and from a checkout without a build step.

## Choose a home

Use the [index](README.md) to find the authoritative guide. Update it in the
same work package as the functional change. Replace superseded instructions
and link to the owner of a default, policy or contract. Repeat short safety
warnings where readers need them. Add a document only for a durable,
independently useful subject and list it in the index.

Use a short tutorial for a first successful task, a procedure for an operator
goal, reference tables for precise values and explanation for design choices.
These can be sections of one guide. Write technical prose in English. Preserve
exact UI labels, messages, legal wording and interface identifiers. Use
lowercase-kebab-case filenames except conventional names such as README.md.
Keep applicable license notices.

## Describe current behavior

Check code, configuration, tests and deployment artifacts. Distinguish observed
behavior from binding requirements. Flag conflicts explicitly. Never claim
unverified implementation, device compatibility or release approval. Preserve
supported formats, migration evidence, upgrade paths and recovery constraints.
Use Git history for superseded material. Keep plans and proposals in the
backlog or an approved design process. Avoid work-package files, implementation
reports and historical CI results in maintained guides.

Name the environment and required privileges. Give ordered steps, expected
results and failure handling. Warn before destructive actions. Use fenced,
language-labelled examples, reserved domains and synthetic data. Use
placeholders for secrets. Exclude real credentials, personal information,
private endpoints and sensitive diagnostics, including in screenshots.

## Review the change

- Use relative links and stable descriptive headings. Check incoming links,
  fragments and references in code, tests, workflows and scripts before
  moving a page. Preserve paths and bytes consumed by software.
- Verify syntax and defaults against source or safe help output. Avoid
  executing state-changing operations to check an example.
- Keep generated API details in the schema. Document signing inputs, ordering,
  compatibility, failure and retry rules in the active contract. Verify
  versions and examples against serializers, validators and test vectors.
- Review the full diff including new files, check links and run
  `git diff --check`. Follow [development](development.md) for focused checks
  when consumers are affected. Avoid tests for ordinary wording. Report
  verification limits and unresolved discrepancies separately.
