from django.utils import timezone
from django.db import models
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.fields import GenericRelation
from cloudinary.models import CloudinaryField

# Create your models here.



#parent class

class Workout(models.Model):
    date = models.DateTimeField(default=timezone.now)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    score = models.IntegerField(default=0)
    image = CloudinaryField('image', null=True, blank=True, format='jpg')

    #not a model field but a generic relation
    comments = GenericRelation('Comment')
    likes = GenericRelation('Like')
    
      # owner, CASCADE means workouts are deleted if user is deleted

    class Meta: # Makes Workout an Abstract Base Class
        abstract = True
    
    @property
    def comment_count(self):
        # Listing views annotate _comment_count so the whole page costs one query
        # instead of a COUNT per workout. Single-object callers fall through.
        if hasattr(self, '_comment_count'):
            return self._comment_count
        return self.comments.count()
    verified = models.BooleanField(default = False)

#cardio class, contains date, type, and duration members
class Cardio(Workout):
    activity = models.CharField(max_length = 75)
    duration = models.FloatField(default = 60)
    external_id = models.CharField(max_length=100, null=True, blank=True)
    
    @property
    def model_name(self):
        return self.__class__.__name__
    @property
    def workout_type(self):
        return 'cardio'


#gym class, contains date and type members
class Gym(Workout):
    activity = models.CharField(max_length = 75)
    exercises = models.JSONField(default=list)
    # When the Gym tab started this workout. A retried save sends the same value, so the
    # workout is only logged once.
    started_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'started_at'], name='uniq_gym_start')]


    @property #properties turn a method into an attribute, computed on access
    def model_name(self):
        return self.__class__.__name__
    @property
    def workout_type(self):
        return 'gym'


# A lift the Gym tab can log, such as "Bench Press".
class Exercise(models.Model):
    name = models.CharField(max_length=75)
    user = models.ForeignKey(User, null=True, blank=True, on_delete=models.CASCADE)  # null = built-in


# One set of a gym workout. Sets belong to Gym because Workout is abstract and has no table.
class GymSet(models.Model):
    # Migration 0020 makes Postgres cascade too, for workouts deleted straight from the database.
    gym = models.ForeignKey(Gym, related_name="sets", on_delete=models.CASCADE)
    exercise = models.ForeignKey(Exercise, on_delete=models.RESTRICT)
    exercise_order = models.PositiveSmallIntegerField()  # the exercise's place in the workout
    set_number = models.PositiveSmallIntegerField()      # 1, 2, 3...
    reps = models.PositiveSmallIntegerField()
    weight = models.DecimalField(max_digits=6, decimal_places=2)  # pounds

    class Meta:
        ordering = ["exercise_order", "set_number"]


class Comment(models.Model):
    user = models.ForeignKey('auth.User', on_delete=models.CASCADE)
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    workout = GenericForeignKey('content_type', 'object_id')

class Like(models.Model):
    user = models.ForeignKey('auth.User', on_delete=models.CASCADE)
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE) #Using content_type/object_id because Workout is abstract
    object_id = models.PositiveIntegerField()
    workout = GenericForeignKey('content_type', 'object_id')

    class Meta:
        # One like per user per workout, so a double-click can't count twice
        constraints = [models.UniqueConstraint(fields=['user', 'content_type', 'object_id'], name='uniq_like')]


class Sport(Workout):
    sport = models.CharField(max_length=75)
    duration = models.IntegerField(default=1)

    CHOICES = [("recreational", "Recreational"),("competitive", "Competitive")]

    level = models.CharField(max_length = 75, blank=True, choices = CHOICES, default="recreational")
    external_id = models.CharField(max_length=100, null=True, blank=True)

    @property
    def workout_type(self):
        return 'sport'

class Booze(Workout):
    number_of_drinks = models.IntegerField(default=1)
    drinks = models.JSONField(default=list)