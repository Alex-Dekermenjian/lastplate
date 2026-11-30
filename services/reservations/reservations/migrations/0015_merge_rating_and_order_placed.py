from django.db import migrations


class Migration(migrations.Migration):
    """Joins two migrations that were written on different branches: LP-81's
    rating table (0014_rating) and LP-98's order-placed notification
    (0014_order_placed_notification). They change different tables, so there is
    nothing to run; this only gives Django a single latest migration again."""

    dependencies = [
        ("reservations", "0014_order_placed_notification"),
        ("reservations", "0014_rating"),
    ]

    operations = []
