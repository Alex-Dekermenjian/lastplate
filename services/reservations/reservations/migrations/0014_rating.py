import uuid

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('reservations', '0013_online_payment'),
    ]

    operations = [
        migrations.CreateModel(
            name='Rating',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('ref', models.UUIDField(default=uuid.uuid4, editable=False, unique=True)),
                ('customer_user_id', models.PositiveBigIntegerField(db_index=True)),
                ('shop_id', models.PositiveBigIntegerField(db_index=True)),
                ('stars', models.PositiveSmallIntegerField()),
                ('comment', models.CharField(blank=True, max_length=300)),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ('comment_hidden_at', models.DateTimeField(blank=True, null=True)),
                ('comment_hidden_by_user_id', models.PositiveBigIntegerField(blank=True, null=True)),
                ('order', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name='rating', to='reservations.order')),
            ],
            options={
                'ordering': ['-created_at', '-id'],
                'constraints': [
                    models.CheckConstraint(condition=models.Q(('stars__gte', 1), ('stars__lte', 5)), name='rating_stars_one_to_five'),
                    models.CheckConstraint(condition=models.Q(models.Q(('comment_hidden_at__isnull', True), ('comment_hidden_by_user_id__isnull', True)), models.Q(('comment_hidden_at__isnull', False), ('comment_hidden_by_user_id__isnull', False)), _connector='OR'), name='rating_hidden_by_matches_hidden_at'),
                ],
            },
        ),
    ]
