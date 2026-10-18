"""
Data migration: every NFC tag that exists today is the Seritag stock bought
for Cleanpulse (encoded taprate.app/claim/<uid>, forwarded to cleanpulse.app).
Mark them all as Cleanpulse stock. Tags claimed straight to (TapRate test)
locations are released first — decided 2026-10-04/18; there are no real
customers. Future imports choose their product with `import_nfc_tags --product`.

Not reversible in a meaningful way (releases aren't recorded), so the reverse
step is a no-op.
"""
from django.db import migrations


def forwards(apps, schema_editor):
    NfcTag = apps.get_model('survey', 'NfcTag')
    NfcTag.objects.filter(location__isnull=False).update(
        organization=None, location=None, claimed_at=None,
    )
    NfcTag.objects.update(product='cleanpulse')


class Migration(migrations.Migration):

    dependencies = [
        ('survey', '0021_placards'),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
