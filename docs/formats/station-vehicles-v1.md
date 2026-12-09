<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Station and Vehicle import CSV v1

Use **Import Stations and Vehicles** to stage a Department-scoped CSV for review. Uploading and review decisions do not change canonical records; **Apply accepted changes** is the only canonical mutation step.

## Columns

`row_type` is required and is either `station` or `vehicle`.

| Column | Station row | Vehicle row |
| --- | --- | --- |
| `station_short_code` | required | preferred Station reference |
| `station_name` | required | optional full Station-name reference |
| `street`, `house_number`, `postal_code`, `city` | optional canonical address fields | leave blank |
| `vehicle_name` | leave blank | required |
| `vehicle_call_sign`, `vehicle_asset_identifier` | leave blank | optional |

Station references match active Stations in the importing Department by Short
Code first, then by exact full Station name, ignoring case and normalizing
whitespace. A unique active match resolves automatically, even if a retired
Station shares its Short Code or name. If several active Stations match, a
Vehicle row requires an explicit review choice and an ambiguous Station row
invalidates the preview.

If no active Station matches but a retired Station matches either identifier,
the preview is invalid and no replacement Station is staged. A genuinely
unknown Vehicle Station reference is staged for reviewer confirmation and the
Station is only created with the dependent Vehicle during final Apply. A
Station row in the same CSV can satisfy a later Vehicle reference. If you skip
a Station row in review, the import also skips the Vehicle rows that reference
it. Apply checks the selected Station is still active before creating any
dependent Vehicles.

Final Apply is atomic for the accepted batch: an unresolved reference, invalid
review decision, stale preview, or apply failure leaves canonical Stations and
Vehicles unchanged. The importer never guesses an ambiguous station.

Blank or absent Vehicle rows never retire, transfer, unprovision, or otherwise change existing Vehicles or Tablets.

```csv
row_type,station_short_code,station_name,street,house_number,postal_code,city,vehicle_name,vehicle_call_sign,vehicle_asset_identifier
station,F25,Station 25,Musterstraße,12,22041,Hamburg,,,
vehicle,F25,,,,,,HLF 1,Florian 25/46-1,HH-F25-01
```
