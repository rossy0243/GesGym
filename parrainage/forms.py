from django import forms

from subscriptions.models import SubscriptionPlan

from .models import CodePromo, Partenaire


def _habiller(form):
    for champ in form.fields.values():
        widget = champ.widget
        if isinstance(widget, forms.CheckboxSelectMultiple):
            continue
        if isinstance(widget, forms.CheckboxInput):
            widget.attrs["class"] = "form-check-input"
        elif isinstance(widget, forms.Select):
            widget.attrs["class"] = "form-select"
        else:
            widget.attrs["class"] = "form-control"


class PartenaireForm(forms.ModelForm):
    class Meta:
        model = Partenaire
        fields = ["nom", "telephone", "note"]

    def __init__(self, *args, gym, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.gym = gym
        _habiller(self)


class CodePromoForm(forms.ModelForm):
    class Meta:
        model = CodePromo
        fields = [
            "code", "libelle", "partenaire", "type_reduction", "valeur", "debut", "fin",
            "public", "moment", "jours_avant_fin", "formules", "limite_utilisations",
            "une_fois_par_membre",
        ]
        widgets = {
            "code": forms.TextInput(attrs={"placeholder": "MARIE10", "autocomplete": "off",
                                           "style": "text-transform:uppercase"}),
            "libelle": forms.TextInput(attrs={"placeholder": "Mois de la femme"}),
            "debut": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "fin": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "formules": forms.CheckboxSelectMultiple,
        }

    def __init__(self, *args, gym, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.gym = gym
        self.fields["partenaire"].queryset = Partenaire.objects.filter(gym=gym)
        self.fields["partenaire"].empty_label = "La salle (sans coach)"
        self.fields["formules"].queryset = SubscriptionPlan.objects.filter(gym=gym, is_active=True)
        if self.instance.pk:
            # Une formule retiree de la vente reste cochee : sinon, enregistrer
            # la derniere restriction disparue ouvrirait le code a tout.
            self.fields["formules"].queryset = (
                self.fields["formules"].queryset | SubscriptionPlan.objects.filter(
                    gym=gym, codes_promo=self.instance)
            ).distinct()
        self.fields["formules"].label_from_instance = lambda plan: plan.name
        _habiller(self)
