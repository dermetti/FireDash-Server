# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from dataclasses import dataclass
from types import MappingProxyType


class FeatureRegistryError(ValueError):
    pass


@dataclass(frozen=True)
class FeatureDefinition:
    code: str
    display_name: str
    description: str


FEATURE_REGISTRY = MappingProxyType(
    {
        "publications": FeatureDefinition(
            code="publications",
            display_name="Dataset publications",
            description="Build and review department dataset publications.",
        ),
        "klgv_plans": FeatureDefinition(
            code="klgv_plans",
            display_name="KLGV plan publications",
            description="KLGV PDF document bundles.",
        ),
    }
)


def get_feature_definition(code: str) -> FeatureDefinition:
    try:
        return FEATURE_REGISTRY[code]
    except KeyError as error:
        raise FeatureRegistryError("Unknown feature code.") from error
