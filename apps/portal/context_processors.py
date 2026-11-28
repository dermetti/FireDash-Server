# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


def navigation(request):
    if not request.user.is_authenticated:
        return {}
    from apps.portal.views import _nav_context

    return _nav_context(request)
