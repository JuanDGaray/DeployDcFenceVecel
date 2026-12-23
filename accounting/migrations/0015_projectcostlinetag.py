from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('accounting', '0014_alter_invoiceitem_invoice_delete_invoice'),
        ('customer', '0076_project_allow_post_close_real_costs'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ProjectCostLineTag',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('item', models.CharField(max_length=500)),
                ('concept', models.CharField(blank=True, default='', max_length=800)),
                ('description', models.CharField(blank=True, default='', max_length=800)),
                ('name', models.CharField(max_length=80)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='cost_line_tags', to=settings.AUTH_USER_MODEL)),
                ('project', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='cost_line_tags', to='customer.project')),
            ],
        ),
        migrations.AddConstraint(
            model_name='projectcostlinetag',
            constraint=models.UniqueConstraint(fields=('project', 'item', 'concept', 'description', 'name'), name='unique_project_cost_line_tag'),
        ),
    ]
