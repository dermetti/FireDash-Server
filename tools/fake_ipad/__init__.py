# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""FireDash fake iPad external acceptance client.

This package is intentionally an *external* API client:

* no Django imports;
* no database access;
* no server-side service/model imports.

It exercises the same HTTPS + cryptographic contract the physical iPad uses,
so it can drive live adoption/check-in/manifest/dataset testing
against a real FireDash deployment.

Run with either::

    python tools/fake_ipad.py adopt --server https://firedash.example.org --token '...'
    python -m tools.fake_ipad adopt --server https://firedash.example.org --token '...'
"""

__version__ = "2.0.0"
