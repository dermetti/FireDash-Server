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

Vehicle Station references resolve in the importing Department by Short Code first, then by exact full Station name if there is no active Short Code match. Multiple matches require an explicit review choice. A missing Station is staged for reviewer confirmation and is only created with the dependent Vehicle during final Apply. A Station row in the same CSV can satisfy a later Vehicle reference.

When a reference matches a retired Station and an active Station, explicitly
select the active Station during review. A reference with only retired matches
invalidates the preview. If you skip a Station row in review, the import also
skips the Vehicle rows that reference it. Apply checks the selected Station is
still active before creating any dependent Vehicles.

Final Apply is atomic for the accepted batch: an unresolved reference, invalid
review decision, stale preview, or apply failure leaves canonical Stations and
Vehicles unchanged. The importer never guesses an ambiguous station.

Blank or absent Vehicle rows never retire, transfer, unprovision, or otherwise change existing Vehicles or Tablets.

```csv
row_type,station_short_code,station_name,street,house_number,postal_code,city,vehicle_name,vehicle_call_sign,vehicle_asset_identifier
station,F25,Station 25,Musterstraße,12,22041,Hamburg,,,
vehicle,F25,,,,,,HLF 1,Florian 25/46-1,HH-F25-01
```
