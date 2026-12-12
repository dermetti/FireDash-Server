# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import models


class DataScope(models.TextChoices):
    PERSONNEL = "PERSONNEL", "Personnel"
    PHONEBOOK = "PHONEBOOK", "Phonebook"
    REPORT_RECIPIENT = "REPORT_RECIPIENT", "Report recipients"


class ConsentState(models.TextChoices):
    UNDECIDED = "UNDECIDED"
    GRANTED = "GRANTED"
    DECLINED = "DECLINED"


class ConsentEventKind(models.TextChoices):
    CONSENT_GRANTED = "CONSENT_GRANTED"
    CONSENT_DECLINED = "CONSENT_DECLINED"
    CONSENT_WITHDRAWN = "CONSENT_WITHDRAWN"


class ConsentVersionChange(models.TextChoices):
    EDITORIAL = "EDITORIAL"
    SEMANTIC = "SEMANTIC"


class DeclarationKind(models.TextChoices):
    SUBMISSION = "SUBMISSION", "Full submission"
    WITHDRAWAL = "WITHDRAWAL", "Withdrawal"


class ConsentAuthenticationMethod(models.TextChoices):
    MAGIC_LINK = "MAGIC_LINK", "Magic link"
