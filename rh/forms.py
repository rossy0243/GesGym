from decimal import Decimal

from django import forms
from django.db import models

from .models import (
    Attendance,
    Employee,
    LeaveRequest,
    OvertimeEntry,
    PayConfiguration,
    PaymentRecord,
    PayrollAdjustment,
    PayrollContributionRule,
)


class EmployeeForm(forms.ModelForm):
    class Meta:
        model = Employee
        fields = [
            "name",
            "role",
            "phone",
            "email",
            "pay_configuration",
            "compensation_type",
            "daily_salary",
            "monthly_salary",
            "is_active",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control", "placeholder": "Nom complet"}),
            "role": forms.Select(attrs={"class": "form-select"}),
            "phone": forms.TextInput(attrs={"class": "form-control", "placeholder": "Numero de telephone"}),
            "email": forms.EmailInput(attrs={"class": "form-control", "placeholder": "Email"}),
            "pay_configuration": forms.Select(attrs={"class": "form-select"}),
            "compensation_type": forms.Select(attrs={"class": "form-select"}),
            "daily_salary": forms.NumberInput(
                attrs={"class": "form-control", "step": "0.01", "placeholder": "Salaire journalier"}
            ),
            "monthly_salary": forms.NumberInput(
                attrs={"class": "form-control", "step": "0.01", "placeholder": "Salaire mensuel fixe"}
            ),
            "is_active": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }
        labels = {
            "name": "Nom",
            "role": "Role",
            "phone": "Telephone",
            "email": "Email",
            "pay_configuration": "Configuration de paie",
            "compensation_type": "Mode de remuneration",
            "daily_salary": "Salaire journalier (CDF)",
            "monthly_salary": "Salaire mensuel fixe (CDF)",
            "is_active": "Actif",
        }

    SALARY_FIELDS = ("compensation_type", "daily_salary", "monthly_salary")

    def __init__(self, *args, gym=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Seules les configurations actives de la salle sont proposees. Celle
        # que l'employe porte deja reste dans la liste meme desactivee, sans
        # quoi la simple modification de son telephone deviendrait impossible.
        gym = gym or (self.instance.gym if self.instance.gym_id else None)
        configurations = PayConfiguration.objects.none()
        if gym is not None:
            filtre = models.Q(is_active=True)
            if self.instance.pay_configuration_id:
                filtre |= models.Q(pk=self.instance.pay_configuration_id)
            configurations = PayConfiguration.objects.filter(filtre, gym=gym)
        field = self.fields["pay_configuration"]
        field.queryset = configurations
        field.required = False
        field.empty_label = "Aucune - saisir le salaire a la main"
        field.help_text = "Le mode et le montant viennent alors de la configuration."
        for name in self.SALARY_FIELDS:
            self.fields[name].required = False

    def clean(self):
        cleaned_data = super().clean()
        configuration = cleaned_data.get("pay_configuration")
        if configuration is not None:
            # La configuration fait foi : ce qui a ete tape dans les champs de
            # salaire est ignore, pour que la fiche et la configuration ne se
            # contredisent jamais.
            cleaned_data["compensation_type"] = configuration.compensation_type
            if configuration.compensation_type == Employee.COMPENSATION_MONTHLY:
                cleaned_data["monthly_salary"] = configuration.amount
                cleaned_data["daily_salary"] = Decimal("0")
            else:
                cleaned_data["daily_salary"] = configuration.amount
                cleaned_data["monthly_salary"] = Decimal("0")
            for name in self.SALARY_FIELDS:
                self.errors.pop(name, None)
        else:
            if not cleaned_data.get("compensation_type"):
                cleaned_data["compensation_type"] = Employee.COMPENSATION_DAILY
            for name in ("daily_salary", "monthly_salary"):
                if cleaned_data.get(name) is None:
                    cleaned_data[name] = Decimal("0")
        return cleaned_data

    # Les regles de salaire ne sont pas repetees ici. Elles vivent dans
    # ``Employee.clean``, que ce formulaire declenche deja, et une copie a
    # oublie l'exception du proprietaire : le modele l'acceptait sans salaire,
    # l'ecran la refusait encore.


class AttendanceForm(forms.ModelForm):
    class Meta:
        model = Attendance
        fields = ["employee", "date", "status"]
        widgets = {
            "employee": forms.Select(attrs={"class": "form-select"}),
            "date": forms.DateInput(attrs={"class": "form-control", "type": "date"}),
            "status": forms.Select(attrs={"class": "form-select"}),
        }

    def __init__(self, *args, **kwargs):
        self.gym = kwargs.pop("gym", None)
        super().__init__(*args, **kwargs)
        if self.gym:
            self.fields["employee"].queryset = Employee.objects.filter(gym=self.gym, is_active=True)

    def validate_unique(self):
        """
        Une presence deja enregistree ce jour-la n'est pas une erreur.

        Depuis que le lecteur pointe tout seul, la saisie sert surtout a
        corriger : badge oublie, employe envoye ailleurs. La vue met donc a
        jour la ligne du jour au lieu d'en refuser une seconde.
        """
        return


class BulkAttendanceForm(forms.Form):
    date = forms.DateField(widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}))

    def __init__(self, *args, **kwargs):
        self.gym = kwargs.pop("gym", None)
        super().__init__(*args, **kwargs)
        if self.gym:
            employees = Employee.objects.filter(gym=self.gym, is_active=True)
            for employee in employees:
                self.fields[f"attendance_{employee.id}"] = forms.ChoiceField(
                    choices=[("present", "Present"), ("absent", "Absent")],
                    label=employee.name,
                    initial="present",
                    widget=forms.Select(attrs={"class": "form-select"}),
                )


class PaymentForm(forms.ModelForm):
    class Meta:
        model = PaymentRecord
        fields = ["payment_method", "reference", "notes"]
        widgets = {
            "payment_method": forms.Select(attrs={"class": "form-select"}),
            "reference": forms.TextInput(attrs={"class": "form-control", "placeholder": "Numero de recu/virement"}),
            "notes": forms.Textarea(
                attrs={"class": "form-control", "rows": 3, "placeholder": "Notes supplementaires"}
            ),
        }
        labels = {
            "payment_method": "Mode de paiement",
            "reference": "Reference",
            "notes": "Notes",
        }


class PayrollAdjustmentForm(forms.ModelForm):
    class Meta:
        model = PayrollAdjustment
        fields = ["adjustment_type", "label", "amount", "notes"]
        widgets = {
            "adjustment_type": forms.Select(attrs={"class": "form-select"}),
            "label": forms.TextInput(attrs={"class": "form-control", "placeholder": "Ex: Prime performance"}),
            "amount": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "notes": forms.Textarea(attrs={"class": "form-control", "rows": 2}),
        }
        labels = {
            "adjustment_type": "Type",
            "label": "Libelle",
            "amount": "Montant (CDF)",
            "notes": "Notes",
        }


class LeaveRequestForm(forms.ModelForm):
    class Meta:
        model = LeaveRequest
        fields = ["leave_type", "start_date", "end_date", "reason", "status"]
        widgets = {
            "leave_type": forms.Select(attrs={"class": "form-select"}),
            "start_date": forms.DateInput(attrs={"class": "form-control", "type": "date"}),
            "end_date": forms.DateInput(attrs={"class": "form-control", "type": "date"}),
            "reason": forms.TextInput(attrs={"class": "form-control", "placeholder": "Motif"}),
            "status": forms.Select(attrs={"class": "form-select"}),
        }
        labels = {
            "leave_type": "Type de conge",
            "start_date": "Debut",
            "end_date": "Fin",
            "reason": "Motif",
            "status": "Statut",
        }


class OvertimeEntryForm(forms.ModelForm):
    class Meta:
        model = OvertimeEntry
        fields = ["work_date", "hours", "rate_multiplier", "reason", "status"]
        widgets = {
            "work_date": forms.DateInput(attrs={"class": "form-control", "type": "date"}),
            "hours": forms.NumberInput(attrs={"class": "form-control", "step": "0.25"}),
            "rate_multiplier": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "reason": forms.TextInput(attrs={"class": "form-control", "placeholder": "Motif"}),
            "status": forms.Select(attrs={"class": "form-select"}),
        }
        labels = {
            "work_date": "Date",
            "hours": "Heures",
            "rate_multiplier": "Coefficient",
            "reason": "Motif",
            "status": "Statut",
        }


class PayrollContributionRuleForm(forms.ModelForm):
    class Meta:
        model = PayrollContributionRule
        fields = ["name", "party", "calculation_type", "rate_percent", "fixed_amount", "display_order", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control", "placeholder": "Ex: INSS, IPR, CNSS..."}),
            "party": forms.Select(attrs={"class": "form-select"}),
            "calculation_type": forms.Select(attrs={"class": "form-select"}),
            "rate_percent": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "fixed_amount": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "display_order": forms.NumberInput(attrs={"class": "form-control", "step": "1", "min": "0"}),
            "is_active": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }
        labels = {
            "name": "Libelle",
            "party": "Portee",
            "calculation_type": "Mode de calcul",
            "rate_percent": "Pourcentage",
            "fixed_amount": "Montant fixe (CDF)",
            "display_order": "Ordre",
            "is_active": "Actif",
        }


class PayConfigurationForm(forms.ModelForm):
    class Meta:
        model = PayConfiguration
        fields = ["name", "role", "compensation_type", "amount", "notes", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control", "placeholder": "Ex: Coach temps plein"}),
            "role": forms.Select(attrs={"class": "form-select"}),
            "compensation_type": forms.Select(attrs={"class": "form-select"}),
            "amount": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0"}),
            "notes": forms.TextInput(attrs={"class": "form-control", "placeholder": "Facultatif"}),
            "is_active": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }
        labels = {
            "name": "Nom de la configuration",
            "role": "Poste concerne",
            "compensation_type": "Mode de remuneration",
            "amount": "Montant (CDF)",
            "notes": "Remarque",
            "is_active": "Proposee aux nouvelles affectations",
        }
        help_texts = {
            "amount": "Par jour pour un salaire journalier, par mois pour un salaire mensuel fixe.",
        }

    def __init__(self, *args, gym=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.gym = gym
        self.fields["role"].choices = [("", "Tous les postes")] + list(Employee.ROLE_CHOICES)

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        gym = self.gym or (self.instance.gym if self.instance.gym_id else None)
        if gym is not None:
            doublon = PayConfiguration.objects.filter(gym=gym, name__iexact=name).exclude(pk=self.instance.pk)
            if doublon.exists():
                raise forms.ValidationError("Une configuration porte deja ce nom dans la salle.")
        return name

    def _post_clean(self):
        # La salle n'est pas un champ du formulaire : on la pose avant la
        # validation du modele pour que la contrainte d'unicite s'applique.
        if self.gym is not None and not self.instance.gym_id:
            self.instance.gym = self.gym
        super()._post_clean()
