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
