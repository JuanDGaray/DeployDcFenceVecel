from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('customer', '0077_bugsubmissionlock'),
    ]

    operations = [
        migrations.AddField(
            model_name='bugsubmissionlock',
            name='payment_url',
            field=models.URLField(blank=True, max_length=500),
        ),
    ]
