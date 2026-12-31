<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Locally served frontend dependency inventory

Assets are served locally without a Node build or runtime CDN. The
[frontend inventory](frontend-inventory.json) owns the exact file paths
and SHA-256 digests. Verify them from a prepared development checkout with
`.venv/bin/python -m tools.frontend_audit`. This checks local files without
contacting an advisory service.

| Dependency / asset | Version | Source | License |
| --- | --- | --- | --- |
| Bootstrap CSS | 5.3.3 | [npm distribution](https://registry.npmjs.org/bootstrap/5.3.3), `dist/css/bootstrap.min.css` | MIT |
| Bootstrap bundle JS | 5.3.3 | same distribution, `dist/js/bootstrap.bundle.min.js` | MIT |
| Alpine JS | 3.14.3 | [npm distribution](https://registry.npmjs.org/alpinejs/3.14.3), `dist/cdn.min.js` | MIT |
| Alpine CSP JS | 3.17.6 | [npm distribution](https://registry.npmjs.org/@alpinejs/csp/-/csp-3.17.6.tgz), `dist/cdn.min.js` | MIT |
| HTMX JS | 2.0.6 | [npm distribution](https://registry.npmjs.org/htmx.org/2.0.6), `dist/htmx.min.js` | 0BSD |

Bootstrap bundles Popper 2.11.8 (MIT); Alpine bundles Vue reactivity/shared 3.1.5
(MIT). Versions are supported by their upstream versioned
[Bootstrap lock](https://github.com/twbs/bootstrap/blob/v5.3.3/package-lock.json)
and [Alpine lock](https://github.com/alpinejs/alpine/blob/v3.14.3/package-lock.json).
Their bytes are covered by the enclosing file hashes.

## Member declaration assets

The [official CSP build](https://alpinejs.dev/advanced/csp) is served only
on the authenticated declaration form. Version 3.14.3 of the CSP evaluator
only resolves property paths. Version 3.17.6 supports the required declarative
expressions. Verify npm SHA-512 archive integrity and byte-compare the shipped
asset. Its license banner identifies Vue shared and reactivity 3.5.41.
See `static/vendor/alpine/CSP-LICENSE.txt` and the `member_declaration`
entry in the machine-readable inventory. Include all three in release-time review
and update the CSP and SRI hash together. The administrative runtime stays
at its existing version.

## Advisory review

Review embedded JavaScript independently of Python packages. Use the
[review register](dependency-advisory-reviews.json) for dispositions and
expiry. Check [OSV](https://google.github.io/osv.dev/api/) and upstream advisory pages for
[Bootstrap](https://github.com/twbs/bootstrap/security/advisories),
[Alpine](https://github.com/alpinejs/alpine/security/advisories),
[HTMX](https://github.com/bigskysoftware/htmx/security/advisories).
Repeat version-specific advisory review at release time. Absence of reported
advisories is not proof of complete dependency security.

## Maintained inventory

The [JSON inventory](frontend-inventory.json) drives daily npm version queries.
The package names in each vendor list identify the parent first, then its
embedded components. Bootstrap CSS and JS share one query. Popper belongs
to the JS bundle. Keep both Alpine builds and both Vue version sets distinct.
Historical review fields are evidence only and never suppress a query.

Django staticfiles also collects installed package resources. DRF 3.18.3
ships browser assets even though application APIs do not render HTML.
Production excludes the DRF and legacy documentation namespaces during
collection and [activation](deployment.md#static-asset-activation).
DRF's base template references jQuery 3.7.1 and Bootstrap JS/CSS 3.4.1.
The shipped banners establish these versions. Monitor them independently
from the portal's Bootstrap. Prettify JS/CSS are hashed, but their exact
version is unresolved and excluded from npm queries pending reliable evidence.
DRF's own scripts and styles follow its Python distribution. Unreferenced
theme and Font Awesome files and Django admin vendor resources remain
available in development. Production retains Django admin and GIS resources.
The inventory classifies nine vendor pairs as `production-delivered` and
DRF Bootstrap and jQuery as `production-installed-excluded`. The latter
policy also covers unversioned Prettify. Reassess delivery when routing,
templates, renderer defaults or collection changes. Installed
package metadata outside static directories and browser-test fixtures are
outside the runtime inventory. Collection alone does not establish page use.

For a reviewed asset update, verify upstream distribution, license, build
lock and archive integrity. Compare shipped bytes and update SHA-256 values,
package identities, parent associations, provenance and any required CSP/SRI
values together.
`components_sha256` hashes Python's default JSON serialization of
the sorted list of all distinct queried (name, version) pairs encoded as UTF-8. Review additions
and removals before replacing the digest. Update explicit runtime file
classifications in `tools/frontend_audit.py` and the inventory regressions.
Run `.venv/bin/python -m tools.frontend_audit` after installing the reviewed
dependencies. This offline CI check verifies committed bytes, the installed
DRF version and selected DRF assets. Scheduled monitoring
validates repository bytes, metadata and lock consistency without installing
Django. [Dependency security](dependency-security.md) describes review and failure handling.
