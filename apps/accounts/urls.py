# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.urls import path

from apps.accounts import views

urlpatterns = [
    path("login/", views.account_login, name="accounts-login"),
    path("mfa/enroll/", views.mfa_enroll, name="accounts-mfa-enroll"),
    path("mfa/verify/", views.mfa_verify, name="accounts-mfa-verify"),
    path("setup/<str:token>/", views.account_setup, name="accounts-setup"),
    path("logout/", views.account_logout, name="accounts-logout"),
    path("reauthenticate/", views.reauthenticate, name="accounts-reauthenticate"),
]
