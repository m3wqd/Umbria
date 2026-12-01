from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("inventory", "0003_add_home_cell_and_drying_fields")]
    operations = [
        migrations.AddField(
            model_name="dryerstatus", name="stop_request_id",
            field=models.PositiveIntegerField(default=0, verbose_name="Запрос остановки"),
        ),
        migrations.AddField(
            model_name="dryerstatus", name="stop_ack_id",
            field=models.PositiveIntegerField(default=0, verbose_name="Подтверждённая остановка"),
        ),
    ]
