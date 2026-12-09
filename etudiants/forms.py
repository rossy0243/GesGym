from django import forms

from .models import Universite


class UniversiteForm(forms.ModelForm):
    class Meta:
        model = Universite
        fields = ["nom", "sigle"]
        widgets = {
            "nom": forms.TextInput(attrs={"class": "form-control", "placeholder": "Universite de Kinshasa"}),
            "sigle": forms.TextInput(attrs={"class": "form-control", "placeholder": "UNIKIN"}),
        }

    def __init__(self, *args, gym=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.gym = gym
        if gym is not None:
            self.instance.gym = gym


class PeriodeForm(forms.Form):
    PRESETS = (
        ("mois", "Ce mois-ci"),
        ("mois_precedent", "Le mois dernier"),
        ("trimestre", "Les 3 derniers mois"),
        ("annee", "Cette annee"),
        ("perso", "Dates choisies"),
    )
    periode = forms.ChoiceField(choices=PRESETS, required=False)
    debut = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}))
    fin = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}))
