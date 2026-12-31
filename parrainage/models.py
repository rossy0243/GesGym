"""
Parrainage et codes promo.

Un module a part, fait uniquement de nouvelles tables : les formules, les
abonnements et les paiements existants ne sont pas modifies.

Trois questions, trois tables :

- avec quels coachs ou influenceurs la salle travaille (``Partenaire``) ;
- quels codes existent, et a quelles conditions (``CodePromo``) ;
- quelle vente a utilise quel code (``UtilisationCode``).

Un code sans partenaire est un code de la salle.
"""

import re
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

from members.models import Member
from organizations.models import Gym

CENTIME = Decimal("0.01")
FORMAT_CODE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,29}$")


def normaliser_code(valeur):
    """« marie 10 » et « MARIE10 » sont le meme code."""
    return "".join((valeur or "").split()).upper()


def calculer_reduction(type_reduction, valeur, prix):
    """La reduction en dollars, jamais superieure au prix."""
    prix = Decimal(prix)
    if type_reduction == CodePromo.POURCENTAGE:
        reduction = prix * Decimal(valeur) / 100
    else:
        reduction = Decimal(valeur)
    return min(reduction, prix).quantize(CENTIME, rounding=ROUND_HALF_UP)


class Partenaire(models.Model):
    """Un coach ou un influenceur qui amene des clients a la salle."""

    gym = models.ForeignKey(Gym, on_delete=models.CASCADE, related_name="partenaires")
    nom = models.CharField(max_length=150, verbose_name="Nom")
    telephone = models.CharField(
        max_length=30, blank=True, default="", verbose_name="Téléphone"
    )
    note = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name="Note",
        help_text="Par exemple son compte Instagram ou ce qui a été convenu.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Partenaire"
        verbose_name_plural = "Partenaires"
        ordering = ["nom"]
        constraints = [
            models.UniqueConstraint(
                fields=["gym", "nom"], name="unique_partenaire_nom_par_salle"
            ),
        ]

    def clean(self):
        super().clean()
        self.nom = (self.nom or "").strip()
        if not self.nom:
            raise ValidationError({"nom": "Le nom est obligatoire."})
        if (
            Partenaire.objects.filter(gym_id=self.gym_id, nom__iexact=self.nom)
            .exclude(pk=self.pk)
            .exists()
        ):
            raise ValidationError({"nom": "Ce coach ou influenceur existe déjà."})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.nom


class CodePromo(models.Model):
    """
    Un code et ses conditions.

    Un code ne se supprime pas : on le desactive. Ses ventes passees restent
    ainsi lisibles.
    """

    POURCENTAGE = "pourcentage"
    MONTANT = "montant"
    TYPES = (
        (POURCENTAGE, "Pourcentage (%)"),
        (MONTANT, "Montant fixe (USD)"),
    )

    PUBLIC_TOUS = "tous"
    PUBLIC_FEMMES = "F"
    PUBLIC_HOMMES = "M"
    PUBLICS = (
        (PUBLIC_TOUS, "Tout le monde"),
        (PUBLIC_FEMMES, "Femmes uniquement"),
        (PUBLIC_HOMMES, "Hommes uniquement"),
    )

    MOMENT_TOUS = "tous"
    MOMENT_NOUVEAU = "nouveau"
    MOMENT_REABONNEMENT = "reabonnement"
    MOMENTS = (
        (MOMENT_TOUS, "Tous les abonnements"),
        (MOMENT_NOUVEAU, "Premier abonnement seulement"),
        (MOMENT_REABONNEMENT, "Réabonnement avant la fin de l'abonnement en cours"),
    )

    gym = models.ForeignKey(Gym, on_delete=models.CASCADE, related_name="codes_promo")
    partenaire = models.ForeignKey(
        Partenaire,
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="codes",
        verbose_name="Coach ou influenceur",
    )
    code = models.CharField(max_length=30, verbose_name="Code")
    libelle = models.CharField(
        max_length=120, blank=True, default="", verbose_name="Description"
    )
    type_reduction = models.CharField(
        max_length=20, choices=TYPES, default=POURCENTAGE, verbose_name="Type de réduction"
    )
    valeur = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        validators=[MinValueValidator(CENTIME)],
        verbose_name="Réduction",
    )
    debut = models.DateField(default=timezone.localdate, verbose_name="Valable du")
    fin = models.DateField(null=True, blank=True, verbose_name="Valable jusqu'au")
    public = models.CharField(
        max_length=10, choices=PUBLICS, default=PUBLIC_TOUS, verbose_name="Pour qui"
    )
    moment = models.CharField(
        max_length=20, choices=MOMENTS, default=MOMENT_TOUS, verbose_name="Pour quelle vente"
    )
    jours_avant_fin = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        verbose_name="Dans les derniers jours seulement",
        help_text=(
            "Réabonnement : nombre maximal de jours restants. Vide : valable "
            "pendant tout l'abonnement en cours."
        ),
    )
    # Vide : toutes les formules.
    formules = models.ManyToManyField(
        "subscriptions.SubscriptionPlan",
        blank=True,
        related_name="codes_promo",
        verbose_name="Formules concernées",
    )
    limite_utilisations = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        verbose_name="Nombre maximal d'utilisations",
    )
    une_fois_par_membre = models.BooleanField(
        default=True, verbose_name="Une seule fois par membre"
    )
    est_actif = models.BooleanField(default=True, verbose_name="Actif")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Code promo"
        verbose_name_plural = "Codes promo"
        ordering = ["-est_actif", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["gym", "code"], name="unique_code_promo_par_salle"
            ),
        ]

    def clean(self):
        super().clean()
        self.code = normaliser_code(self.code)
        erreurs = {}
        if not FORMAT_CODE.match(self.code):
            erreurs["code"] = (
                "3 à 30 caractères : lettres sans accent, chiffres, tiret."
            )
        elif (
            CodePromo.objects.filter(gym_id=self.gym_id, code=self.code)
            .exclude(pk=self.pk)
            .exists()
        ):
            erreurs["code"] = "Ce code existe déjà."
        # A 100 %, il n'y a plus de vente : c'est un abonnement offert, qui a
        # son propre circuit, reserve au proprietaire.
        if (
            self.type_reduction == self.POURCENTAGE
            and self.valeur is not None
            and self.valeur >= 100
        ):
            erreurs["valeur"] = "Le pourcentage doit être inférieur à 100."
        if self.debut and self.fin and self.fin < self.debut:
            erreurs["fin"] = "La fin ne peut pas précéder le début."
        if self.partenaire_id and self.partenaire.gym_id != self.gym_id:
            erreurs["partenaire"] = "Ce partenaire appartient à une autre salle."
        if self.moment != self.MOMENT_REABONNEMENT:
            self.jours_avant_fin = None
        if erreurs:
            raise ValidationError(erreurs)

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    @property
    def reduction_affichee(self):
        nombre = f"{self.valeur:.2f}".rstrip("0").rstrip(".").replace(".", ",")
        return f"-{nombre} %" if self.type_reduction == self.POURCENTAGE else f"-{nombre} USD"

    def __str__(self):
        return self.code


class UtilisationCode(models.Model):
    """
    Une vente faite avec un code.

    La reduction est recopiee ici : modifier le code plus tard ne reecrit pas
    les ventes deja faites.
    """

    gym = models.ForeignKey(
        Gym, on_delete=models.CASCADE, related_name="utilisations_code"
    )
    code = models.ForeignKey(
        CodePromo, on_delete=models.RESTRICT, related_name="utilisations"
    )
    member = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="utilisations_code"
    )
    subscription = models.OneToOneField(
        "subscriptions.MemberSubscription",
        on_delete=models.CASCADE,
        related_name="utilisation_code",
    )
    payment = models.OneToOneField(
        "pos.Payment",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="utilisation_code",
    )
    type_reduction = models.CharField(max_length=20, choices=CodePromo.TYPES)
    valeur = models.DecimalField(max_digits=8, decimal_places=2)
    prix_normal_usd = models.DecimalField(max_digits=10, decimal_places=2)
    reduction_usd = models.DecimalField(max_digits=10, decimal_places=2)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Utilisation d'un code"
        verbose_name_plural = "Utilisations des codes"
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["gym", "created_at"])]

    def __str__(self):
        return f"{self.code} - {self.member}"
