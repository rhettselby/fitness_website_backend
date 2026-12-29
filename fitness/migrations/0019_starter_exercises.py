from django.db import migrations

# The built-in exercises everyone can pick in the Gym tab, named the way voice.py names them.
STARTER_EXERCISES = [
    # Chest
    "Bench Press", "Incline Bench Press", "Dumbbell Bench Press", "Incline Dumbbell Press",
    "Chest Press", "Cable Fly", "Pec Deck", "Push-Up", "Dips",
    # Back
    "Deadlift", "Pull-Up", "Chin-Up", "Lat Pulldown", "Bent-Over Row", "Dumbbell Row",
    "Seated Cable Row", "T-Bar Row", "Face Pull", "Shrug", "Back Extension",
    # Shoulders
    "Overhead Press", "Dumbbell Shoulder Press", "Arnold Press", "Lateral Raise", "Front Raise",
    "Rear Delt Fly", "Upright Row",
    # Arms
    "Barbell Curl", "Dumbbell Curl", "Hammer Curl", "Preacher Curl", "Cable Curl",
    "Tricep Pushdown", "Skull Crusher", "Overhead Tricep Extension", "Close-Grip Bench Press",
    # Legs
    "Squat", "Front Squat", "Goblet Squat", "Hack Squat", "Bulgarian Split Squat", "Leg Press",
    "Lunges", "Romanian Deadlift", "Sumo Deadlift", "Hip Thrust", "Glute Bridge", "Leg Extension",
    "Leg Curl", "Calf Raise", "Step-Up",
    # Core and whole body
    "Crunch", "Sit-Up", "Hanging Leg Raise", "Russian Twist", "Cable Crunch", "Ab Wheel Rollout",
    "Kettlebell Swing", "Farmer's Carry", "Power Clean",
]


def add_starter_exercises(apps, schema_editor):
    Exercise = apps.get_model("fitness", "Exercise")
    Exercise.objects.bulk_create(Exercise(name=name) for name in STARTER_EXERCISES)


class Migration(migrations.Migration):

    dependencies = [
        ('fitness', '0018_gym_sets'),
    ]

    operations = [
        migrations.RunPython(add_starter_exercises, migrations.RunPython.noop),
    ]
