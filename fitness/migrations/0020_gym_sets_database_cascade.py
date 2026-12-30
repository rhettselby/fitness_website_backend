"""Let Postgres delete a gym workout's sets when the workout is deleted.

Django runs on_delete=CASCADE itself and leaves the database's own rule as "refuse", so deleting a
workout straight from the database (the Supabase table editor) failed while it still had sets.

A later migration that alters GymSet.gym would rebuild the foreign key without this rule.
"""

from django.db import migrations

# The name Django gave the foreign key from fitness_gymset.gym_id to fitness_gym.
FOREIGN_KEY = "fitness_gymset_gym_id_c0ea9387_fk_fitness_gym_id"


def rebuild_foreign_key(schema_editor, rule):
    # SQLite, used locally and in tests, can't change a foreign key. Only Django deletes there.
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(
        f"ALTER TABLE fitness_gymset "
        f"DROP CONSTRAINT {FOREIGN_KEY}, "
        f"ADD CONSTRAINT {FOREIGN_KEY} FOREIGN KEY (gym_id) REFERENCES fitness_gym (id) "
        f"ON DELETE {rule} DEFERRABLE INITIALLY DEFERRED"
    )


def cascade(apps, schema_editor):
    rebuild_foreign_key(schema_editor, "CASCADE")


def refuse(apps, schema_editor):
    rebuild_foreign_key(schema_editor, "NO ACTION")  # how Django made it


class Migration(migrations.Migration):

    dependencies = [
        ('fitness', '0019_starter_exercises'),
    ]

    operations = [
        migrations.RunPython(cascade, refuse),
    ]
