from django.db import migrations, models

DEFAULT_URL = 'https://whop.com/kode-universe/dc-fence-monthly-technical-support/'


def set_default_payment_url(apps, schema_editor):
    BugSubmissionLock = apps.get_model('customer', 'BugSubmissionLock')
    BugSubmissionLock.objects.filter(payment_url='').update(payment_url=DEFAULT_URL)
    if not BugSubmissionLock.objects.filter(pk=1).exists():
        BugSubmissionLock.objects.create(pk=1, payment_url=DEFAULT_URL)


class Migration(migrations.Migration):

    dependencies = [
        ('customer', '0078_bugsubmissionlock_payment_url'),
    ]

    operations = [
        migrations.AlterField(
            model_name='bugsubmissionlock',
            name='payment_url',
            field=models.URLField(
                blank=True,
                default=DEFAULT_URL,
                max_length=500,
            ),
        ),
        migrations.RunPython(set_default_payment_url, migrations.RunPython.noop),
    ]
