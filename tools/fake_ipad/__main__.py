# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Allow ``python -m tools.fake_ipad`` to behave like the script entry point."""

from tools.fake_ipad.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
