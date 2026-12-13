# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import migrations, models
from django.db.models.deletion import ProtectedError
from django.utils import timezone


def remove_departed(apps, schema_editor):
    alias = schema_editor.connection.alias
    people = apps.get_model("personnel", "Person").objects.using(alias)
    assignments = apps.get_model("assignments", "PersonnelStationAssignment").objects.using(alias)
    matches = apps.get_model("privacy", "IdentityReconciliation").objects.using(alias)
    for person in people.exclude(lifecycle_status="ACTIVE").order_by("pk").iterator():
        assignments.filter(person_id=person.pk).delete()
        matches.filter(person_id=person.pk).delete()
        try:
            person.delete(using=alias)
        except ProtectedError:
            people.filter(pk=person.pk).update(
                lifecycle_status="REMOVED",
                active=False,
                privacy_subject_id=None,
                personnel_number=None,
                first_name=None,
                last_name=None,
                display_name="",
                email=None,
                incident_commander_eligible=False,
                updated_at=timezone.now(),
            )


class Migration(migrations.Migration):
    dependencies = [
        ("organizations", "0014_consent_domain"),
        ("personnel", "0005_person_official_email"),
        ("privacy", "0012_operational_cleanup"),
        ("report_transfer", "0004_report_deletion_lifecycle"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="personnelretentionpolicy",
            name="department",
        ),
        migrations.RemoveField(
            model_name="personnelretentionpolicy",
            name="updated_by",
        ),
        migrations.RemoveConstraint(
            model_name="person",
            name="person_lifecycle_state_consistency",
        ),
        migrations.RunPython(remove_departed),
        migrations.RunSQL("SET CONSTRAINTS ALL IMMEDIATE"),
        migrations.RemoveField(
            model_name="person",
            name="anonymized_at",
        ),
        migrations.RemoveField(
            model_name="person",
            name="anonymized_by",
        ),
        migrations.RemoveField(
            model_name="person",
            name="departed_at",
        ),
        migrations.RemoveField(
            model_name="person",
            name="retention_until",
        ),
        migrations.AlterField(
            model_name="person",
            name="lifecycle_status",
            field=models.CharField(
                choices=[("ACTIVE", "Active"), ("REMOVED", "Removed")],
                default="ACTIVE",
                max_length=16,
            ),
        ),
        migrations.AddConstraint(
            model_name="person",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("active", True), ("lifecycle_status", "ACTIVE")),
                    models.Q(
                        ("active", False),
                        ("display_name", ""),
                        ("email__isnull", True),
                        ("first_name__isnull", True),
                        ("incident_commander_eligible", False),
                        ("last_name__isnull", True),
                        ("lifecycle_status", "REMOVED"),
                        ("personnel_number__isnull", True),
                        ("privacy_subject__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="person_lifecycle_state_consistency",
            ),
        ),
        migrations.RunSQL(r"""
            CREATE FUNCTION public.personnel_prevent_reactivation()
            RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
            BEGIN
                IF OLD.lifecycle_status = 'REMOVED' AND (
                    NEW.lifecycle_status IS DISTINCT FROM OLD.lifecycle_status OR NEW.id IS DISTINCT FROM OLD.id
                ) THEN
                    RAISE EXCEPTION 'Removed personnel cannot be reactivated or assigned a new identity'
                        USING ERRCODE = 'check_violation';
                END IF;
                RETURN NEW;
            END;
            $$;
            CREATE TRIGGER personnel_removed_irreversible
                BEFORE UPDATE ON public.personnel_person
                FOR EACH ROW EXECUTE FUNCTION public.personnel_prevent_reactivation();
        """),
        migrations.DeleteModel(
            name="PersonnelRetentionPolicy",
        ),
    ]
