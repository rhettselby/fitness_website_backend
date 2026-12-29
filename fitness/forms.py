from django import forms
from django.utils import timezone
from . import models


class WorkoutForm(forms.ModelForm):
    # Optional ISO datetime for when the workout happened. Without it the workout is saved as now.
    date = forms.DateTimeField(required=False)

    def clean_date(self):
        return self.cleaned_data["date"] or timezone.now()


class GymForm(WorkoutForm):
    class Meta:
        model = models.Gym
        fields = ['activity', 'date', 'started_at']


class CardioForm(WorkoutForm):
    class Meta:
        model = models.Cardio
        fields = ['activity', 'duration', 'date']


class SportForm(WorkoutForm):
    class Meta:
        model = models.Sport
        fields = ['sport', 'duration', 'level', 'date']


class BoozeForm(WorkoutForm):
    class Meta:
        model = models.Booze
        fields = ['number_of_drinks', 'drinks', 'date']


class CommentForm(forms.ModelForm):
    class Meta:
        model = models.Comment
        fields = ['text']
