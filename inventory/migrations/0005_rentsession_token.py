import uuid
from django.db import migrations, models


def populate_tokens(apps, schema_editor):
    Session = apps.get_model("inventory", "RentSession")
    for pk in Session.objects.using(schema_editor.connection.alias).filter(token__isnull=True).values_list("pk", flat=True):
        Session.objects.using(schema_editor.connection.alias).filter(pk=pk).update(token=uuid.uuid4())


class Migration(migrations.Migration):
    dependencies = [("inventory", "0004_dryer_stop_request")]
    operations = [
        migrations.AddField(
            model_name="rentsession", name="token",
            field=models.UUIDField(null=True, unique=True, editable=False),
        ),
        migrations.RunPython(populate_tokens, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="rentsession", name="token",
            field=models.UUIDField(default=uuid.uuid4, unique=True, editable=False),
        ),
    ]
